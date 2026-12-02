"""Real-time runner: paces each match's timeline against the wall clock and
hands requests to the sink.

Per match there is one producer (the engine timeline) and one sender. The
sender keeps up to ``concurrency_per_match`` events in flight, but treats
``create_match`` and ``finish_match`` as barriers: everything before a barrier
is acknowledged before it is sent, and the barrier is acknowledged before
anything after it. So the origin always has the match before its events, and
the match is finished only after all of its events landed.
"""

from __future__ import annotations

import asyncio
import heapq
import itertools
import logging
import time
from collections.abc import Iterator
from datetime import UTC, datetime

from . import metrics
from .config import MatchGroup, SimConfig
from .engines import create_engine, timeline
from .models import Op
from .sinks import DUPLICATE, FAILED, OK, OriginSink, Sink, build_sink, register_match_mode

log = logging.getLogger("gamesim.runner")

BARRIERS = {"create_match", "finish_match"}
DROPPED = "dropped"  # still queued when shutdown was requested
FIXED_EPOCH = datetime(2026, 1, 1, tzinfo=UTC)


class Stats:
    def __init__(self) -> None:
        self.sent = {OK: 0, DUPLICATE: 0, FAILED: 0, DROPPED: 0}
        self.generated = 0


class MatchSender:
    def __init__(
        self,
        match_id: int,
        mode: str,
        sink: Sink,
        concurrency: int,
        queue_size: int,
        stats: Stats,
        stop: asyncio.Event | None = None,
    ):
        self.match_id, self.mode, self.sink = match_id, mode, sink
        self.concurrency = concurrency
        self.queue: asyncio.Queue[Op | None] = asyncio.Queue(maxsize=queue_size)
        self.stats = stats
        self.stop = stop or asyncio.Event()
        self.acked = -1
        self._mid = str(match_id)

    async def put(self, op: Op) -> None:
        await self.queue.put(op)  # blocks when full -> backpressure on the producer
        metrics.QUEUE_DEPTH.labels(self._mid).set(self.queue.qsize())

    async def close(self) -> None:
        await self.queue.put(None)

    async def _send(self, op: Op, must_deliver: bool = False) -> None:
        outcome = await self.sink.send(op, must_deliver=must_deliver)
        self.stats.sent[outcome] += 1
        metrics.EVENTS_SENT.labels(self.mode, op.type, outcome).inc()
        if outcome != FAILED and op.seq > self.acked:
            self.acked = op.seq
            metrics.ACKED_SEQ.labels(self._mid, self.mode).set(op.seq)

    async def run(self) -> None:
        inflight: set[asyncio.Task] = set()
        while True:
            op = await self.queue.get()
            metrics.QUEUE_DEPTH.labels(self._mid).set(self.queue.qsize())
            if op is None:
                break
            if self.stop.is_set():
                # shutting down: don't hammer the origin with a stale backlog
                self.stats.sent[DROPPED] += 1
                metrics.EVENTS_SENT.labels(self.mode, op.type, DROPPED).inc()
                continue
            if op.kind in BARRIERS:
                if inflight:
                    await asyncio.gather(*inflight)
                    inflight.clear()
                await self._send(op, must_deliver=True)
                continue
            while len(inflight) >= self.concurrency:
                done, _ = await asyncio.wait(inflight, return_when=asyncio.FIRST_COMPLETED)
                inflight -= done
            inflight.add(asyncio.create_task(self._send(op)))
        if inflight:
            await asyncio.gather(*inflight)


class IdAllocator:
    """Hands out fresh match ids for ``on_end: restart``."""

    def __init__(self, start: int):
        self._it = itertools.count(start)

    def next(self) -> int:
        return next(self._it)


async def _sleep_or_stop(stop: asyncio.Event, delay: float) -> bool:
    """Sleep ``delay`` seconds; return True if stop was requested."""
    if delay <= 0:
        return stop.is_set()
    try:
        await asyncio.wait_for(stop.wait(), timeout=delay)
        return True
    except TimeoutError:
        return False


async def run_slot(
    group: MatchGroup, match_id: int, cfg: SimConfig, sink: Sink, ids: IdAllocator, stop: asyncio.Event, stats: Stats
) -> None:
    mode = group.mode.value
    loop = asyncio.get_running_loop()
    if await _sleep_or_stop(stop, group.start_offset_s / cfg.speed):
        return
    while not stop.is_set():
        register_match_mode(match_id, mode)
        engine = create_engine(match_id, group, cfg.seed, epoch=datetime.now(UTC))
        sender = MatchSender(match_id, mode, sink, cfg.http.concurrency_per_match, cfg.http.queue_size, stats, stop)
        sender_task = asyncio.create_task(sender.run())
        metrics.ACTIVE_MATCHES.labels(mode).inc()
        log.info(
            "match %d started (%s, %d players, %.1f actions/s, %ss)",
            match_id,
            mode,
            group.player_count,
            group.actions_per_second,
            group.duration_s,
        )
        start = loop.time()
        mid = str(match_id)
        end_reason = None
        try:
            for t, ops in timeline(engine):
                if stop.is_set():
                    break
                lag = loop.time() - (start + t / cfg.speed)
                metrics.SCHEDULE_LAG.labels(mid).set(max(0.0, lag))
                if lag < 0 and await _sleep_or_stop(stop, -lag):
                    break
                for op in ops:
                    stats.generated += 1
                    metrics.EVENTS_GENERATED.labels(mode, op.type).inc()
                    metrics.LATEST_SEQ.labels(mid, mode).set(op.seq)
                    if op.kind == "finish_match":
                        end_reason = op.reason
                    await sender.put(op)
        finally:
            await sender.close()
            await sender_task
            metrics.ACTIVE_MATCHES.labels(mode).dec()
        if end_reason:
            metrics.MATCHES_FINISHED.labels(mode, end_reason).inc()
            log.info("match %d finished (%s): %s", match_id, end_reason, engine.result())
        if group.on_end != "restart" or stop.is_set():
            return
        metrics.forget_match(match_id, mode)
        match_id = ids.next()


def _summary(stats: Stats) -> tuple:
    s = stats.sent
    return s[OK], s[DUPLICATE], s[FAILED], s[DROPPED], stats.generated


async def _report(stop: asyncio.Event, stats: Stats, every: float = 10.0) -> None:
    last, last_t = 0, time.monotonic()
    while not await _sleep_or_stop(stop, every):
        now = time.monotonic()
        total = stats.sent[OK] + stats.sent[DUPLICATE] + stats.sent[FAILED]
        log.info(
            "sent %.1f req/s | ok=%d dup=%d failed=%d dropped=%d | generated=%d",
            (total - last) / (now - last_t),
            *_summary(stats),
        )
        last, last_t = total, now


async def run(
    cfg: SimConfig, stop: asyncio.Event | None = None, sink: Sink | None = None, max_wall_s: float | None = None
) -> Stats:
    """Run every configured match concurrently until they finish or ``stop`` is set."""
    stop = stop or asyncio.Event()
    sink = sink or build_sink(cfg, stop=stop)
    stats = Stats()
    await sink.start()
    try:
        if isinstance(sink, OriginSink):
            await sink.wait_for_origin()
        ids = IdAllocator(max(cfg.match_ids()) + 1)
        slots = [
            asyncio.create_task(run_slot(g, g.match_id_start + i, cfg, sink, ids, stop, stats))
            for g in cfg.matches
            for i in range(g.count)
        ]
        reporter = asyncio.create_task(_report(stop, stats))
        if max_wall_s:
            asyncio.get_running_loop().call_later(max_wall_s, stop.set)
        await asyncio.gather(*slots)
        stop.set()
        await reporter
    finally:
        await sink.close()
    log.info("done: ok=%d dup=%d failed=%d dropped=%d generated=%d", *_summary(stats))
    return stats


def generate(cfg: SimConfig, max_game_s: float | None = None, epoch: datetime = FIXED_EPOCH) -> Iterator[Op]:
    """Offline mode: every match's requests merged by game time, no sleeping, fixed epoch
    (fully deterministic). ``on_end: restart`` is ignored here."""
    streams = []
    for g in cfg.matches:
        for i in range(g.count):
            engine = create_engine(g.match_id_start + i, g, cfg.seed, epoch=epoch)

            def stream(engine=engine):
                for t, ops in timeline(engine):
                    if max_game_s is not None and t > max_game_s:
                        return
                    yield from ops

            streams.append(stream())
    yield from heapq.merge(*streams, key=lambda o: (o.game_time_s, o.match_id, o.seq))

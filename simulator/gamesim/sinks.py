"""Where requests go: the origin API over HTTP, or stdout / a file / nowhere for dev."""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import time
from abc import ABC, abstractmethod
from typing import IO

import httpx

from . import metrics
from .config import HttpConfig, SimConfig
from .models import Op

log = logging.getLogger("gamesim.sink")

OK, DUPLICATE, FAILED = "ok", "duplicate", "failed"
RETRYABLE_STATUS = {408, 425, 429, 500, 502, 503, 504}

_MODE_BY_MATCH: dict[int, str] = {}


def register_match_mode(match_id: int, mode: str) -> None:
    _MODE_BY_MATCH[match_id] = mode


def mode_of(op: Op) -> str:
    return _MODE_BY_MATCH.get(op.match_id, "unknown")


class Sink(ABC):
    async def start(self) -> None:
        pass

    @abstractmethod
    async def send(self, op: Op, *, must_deliver: bool = False) -> str:
        """Deliver one request. Returns OK / DUPLICATE / FAILED."""

    async def close(self) -> None:
        pass


class NullSink(Sink):
    async def send(self, op, *, must_deliver=False):
        return OK


class StreamSink(Sink):
    """JSON lines ({method, path, body}) to stdout or a file."""

    def __init__(self, stream: IO[str], owns: bool = False):
        self.stream, self.owns = stream, owns

    async def send(self, op, *, must_deliver=False):
        self.stream.write(json.dumps(op.to_json_dict(), separators=(",", ":")) + "\n")
        return OK

    async def close(self):
        self.stream.flush()
        if self.owns:
            self.stream.close()


class OriginSink(Sink):
    """Talks to the origin API.

    * ``POST /matches`` first. If the match id already exists with the same
      roster (same scenario re-run, or a restarted simulator pod) we carry on:
      the replayed events come back as duplicates. If it exists with different
      players, that match is skipped with an error telling you to wipe the DB
      or change ``match_id_offset``.
    * ``POST /matches/{id}/events``: 201 = stored, 200 + ``duplicate: true`` =
      already stored (retries are safe because event ids are deterministic).
    * ``PATCH /matches/{id}/finish`` at full time.
    * 429 / 5xx / timeouts are retried with exponential backoff; other 4xx are
      logged once per distinct error and not retried.
    """

    def __init__(
        self, cfg: HttpConfig, transport: httpx.AsyncBaseTransport | None = None, stop: asyncio.Event | None = None
    ):
        self.cfg = cfg
        self.stop = stop or asyncio.Event()
        self._transport = transport
        self.client: httpx.AsyncClient | None = None
        self._logged: set[object] = set()
        self.blocked: set[int] = set()  # matches we couldn't create; their requests are skipped

    async def start(self) -> None:
        self.client = httpx.AsyncClient(
            base_url=self.cfg.origin_url.rstrip("/"),
            timeout=self.cfg.timeout_s,
            limits=httpx.Limits(max_connections=256, max_keepalive_connections=128),
            transport=self._transport,
            headers={"User-Agent": "gamesim/2.0"},
        )

    async def close(self) -> None:
        if self.client is not None:
            await self.client.aclose()

    async def wait_for_origin(self) -> None:
        if self.cfg.wait_for_origin_s <= 0:
            return
        deadline = time.monotonic() + self.cfg.wait_for_origin_s
        attempt = 0
        while True:
            try:
                r = await self.client.get(self.cfg.health_path)
                if r.status_code < 300:
                    log.info("origin ready at %s", self.cfg.origin_url)
                    return
                reason = f"HTTP {r.status_code}"
            except httpx.HTTPError as e:
                reason = type(e).__name__
            attempt += 1
            if time.monotonic() >= deadline:
                raise RuntimeError(
                    f"origin {self.cfg.origin_url}{self.cfg.health_path} not ready after "
                    f"{self.cfg.wait_for_origin_s:.0f}s ({reason})"
                )
            if attempt == 1 or attempt % 10 == 0:
                log.info("waiting for origin %s (%s)", self.cfg.origin_url, reason)
            await asyncio.sleep(min(2.0, 0.25 * attempt))

    def _backoff(self, attempt: int) -> float:
        return min(self.cfg.backoff_max_s, self.cfg.backoff_base_s * (2**attempt))

    async def call(
        self, method: str, path: str, body: dict | None, *, label: str, mode: str, must_deliver: bool = False
    ) -> httpx.Response | None:
        """One logical request with retries. Returns the final response, or None if it gave up."""
        assert self.client is not None, "call start() first"
        attempt = 0
        while True:
            t0 = time.perf_counter()
            try:
                r = await self.client.request(method, path, json=body)
                metrics.SEND_LATENCY.labels(mode).observe(time.perf_counter() - t0)
                metrics.HTTP_RESPONSES.labels(str(r.status_code)).inc()
                if r.status_code not in RETRYABLE_STATUS:
                    return r
                reason = str(r.status_code)
            except httpx.HTTPError as e:
                reason = type(e).__name__
            attempt += 1
            if (not must_deliver and attempt > self.cfg.max_retries) or self.stop.is_set():
                return None
            metrics.SEND_RETRIES.labels(mode, reason).inc()
            if must_deliver and attempt % 10 == 0:
                log.warning("still retrying %s (%s, attempt %d)", label, reason, attempt)
            await asyncio.sleep(self._backoff(attempt))

    async def send(self, op: Op, *, must_deliver: bool = False) -> str:
        if op.match_id in self.blocked:
            return FAILED
        mode = mode_of(op)
        r = await self.call(op.method, op.path, op.json_body(), label=op.label, mode=mode, must_deliver=must_deliver)
        if r is None:
            return FAILED
        if op.kind == "create_match":
            return await self._after_create(op, r, mode)
        if r.status_code < 300:
            return DUPLICATE if _json(r).get("duplicate") is True else OK
        detail = _detail(r)
        key = (r.status_code, detail)
        if key not in self._logged:
            self._logged.add(key)
            log.error("origin rejected %s with %s: %s", op.label, r.status_code, detail)
        return FAILED

    async def _after_create(self, op: Op, r: httpx.Response, mode: str) -> str:
        ours = {p.player_id: p.username for t in op.body.teams for p in t.players}
        if r.status_code < 300:
            return OK
        detail = _detail(r)
        if r.status_code == 409 and "already exists" in detail.lower():
            s = await self.call("GET", f"/matches/{op.match_id}/state", None, label=f"state {op.match_id}", mode=mode)
            try:
                theirs = {p["playerID"]: p["userName"] for p in _json(s)["players"]} if s is not None else None
            except (KeyError, TypeError):
                theirs = None
            if theirs == ours:
                log.info(
                    "match %d already exists with the same roster; resuming (replays will be duplicates)", op.match_id
                )
                return DUPLICATE
            detail += (
                ". The origin has this match id from a different run: wipe the origin database "
                "or set GAMESIM_MATCH_ID_OFFSET to unused ids"
            )
        self.blocked.add(op.match_id)
        log.error("could not create match %d (%s: %s). Skipping it.", op.match_id, r.status_code, detail)
        return FAILED


def _json(r: httpx.Response | None) -> dict:
    if r is None:
        return {}
    try:
        d = r.json()
    except ValueError:
        return {}
    return d if isinstance(d, dict) else {}


def _detail(r: httpx.Response) -> str:
    d = _json(r).get("detail")
    if d is None:
        return r.text[:200]
    return d if isinstance(d, str) else json.dumps(d)[:300]


def build_sink(
    cfg: SimConfig, stop: asyncio.Event | None = None, transport: httpx.AsyncBaseTransport | None = None
) -> Sink:
    if cfg.sink == "http":
        return OriginSink(cfg.http, transport=transport, stop=stop)
    if cfg.sink == "stdout":
        return StreamSink(sys.stdout)
    if cfg.sink == "file":
        return StreamSink(open(cfg.output_path, "a", encoding="utf-8"), owns=True)
    return NullSink()

"""Run the real-time pipeline against the in-process fake origin."""

import asyncio

import httpx
import pytest

from gamesim.config import HttpConfig, MatchGroup, SimConfig
from gamesim.engines import create_engine, timeline
from gamesim.runner import run
from gamesim.sinks import OriginSink
from tests.fake_origin import FakeOrigin


def make_cfg(seed=7, offset=0, **http):
    return SimConfig(
        seed=seed,
        match_id_offset=offset,
        metrics_port=0,
        speed=50.0,  # 50x real time so the test is quick
        http=HttpConfig(origin_url="http://origin", backoff_base_s=0.001, backoff_max_s=0.01, **http),
        matches=[
            MatchGroup(mode="arena", count=2, actions_per_second=5, duration_s=20),
            MatchGroup(mode="rocket", count=1, actions_per_second=1, duration_s=20),
        ],
    )


async def _run(cfg, origin, **kw):
    stop = asyncio.Event()
    sink = OriginSink(cfg.http, transport=httpx.MockTransport(origin.handler), stop=stop)
    return await asyncio.wait_for(run(cfg, stop=stop, sink=sink, **kw), timeout=30)


def expected_stats(cfg):
    out = {}
    for g in cfg.matches:
        for i in range(g.count):
            e = create_engine(g.match_id_start + i, g, cfg.seed)
            for _ in timeline(e):
                pass
            out[e.match_id] = e.expected
    return out


async def test_end_to_end_ordering_and_exact_stats():
    origin = FakeOrigin(latency=0.002)
    cfg = make_cfg(concurrency_per_match=8)
    stats = await _run(cfg, origin)
    assert stats.sent["failed"] == 0 and stats.sent["duplicate"] == 0
    assert set(origin.matches) == {101, 102, 103}
    exp = expected_stats(cfg)
    for mid, m in origin.matches.items():
        order = origin.order[mid]
        assert order[0] == "create_match" and order[-1] == "finish_match"
        assert m["status"] == "finished"
        assert origin.player_stats(mid) == exp[mid]


async def test_retries_are_exactly_once():
    origin = FakeOrigin(fail_rate=0.3, seed=3)
    cfg = make_cfg(max_retries=20)
    stats = await _run(cfg, origin)
    assert stats.sent["failed"] == 0
    assert origin.requests > stats.generated  # retries happened
    exp = expected_stats(cfg)
    for mid in origin.matches:
        assert origin.player_stats(mid) == exp[mid]


async def test_rerun_same_scenario_resumes_as_duplicates():
    origin = FakeOrigin()
    cfg = make_cfg()
    await _run(cfg, origin)
    before = {mid: origin.player_stats(mid) for mid in origin.matches}
    stats = await _run(make_cfg(), origin)
    assert stats.sent["failed"] == 0
    assert stats.sent["duplicate"] >= stats.generated - 2 * len(before)  # creates + events dup, finish ok
    assert {mid: origin.player_stats(mid) for mid in origin.matches} == before


async def test_rerun_with_other_seed_is_blocked_unless_offset(caplog):
    origin = FakeOrigin()
    await _run(make_cfg(seed=1), origin)
    before = {mid: origin.player_stats(mid) for mid in origin.matches}
    stats = await _run(make_cfg(seed=2), origin)
    assert stats.sent["ok"] == 0 and stats.sent["failed"] == stats.generated
    assert "GAMESIM_MATCH_ID_OFFSET" in caplog.text
    assert {mid: origin.player_stats(mid) for mid in before} == before  # nothing corrupted
    cfg = make_cfg(seed=2, offset=1000)
    stats = await _run(cfg, origin)
    assert stats.sent["failed"] == 0
    assert {1101, 1102, 1103} <= set(origin.matches)


async def test_restart_allocates_new_match_ids():
    origin = FakeOrigin()
    cfg = SimConfig(
        metrics_port=0,
        speed=100.0,
        http=HttpConfig(origin_url="http://origin"),
        matches=[MatchGroup(mode="arena", count=1, actions_per_second=5, duration_s=5, on_end="restart")],
    )
    await _run(cfg, origin, max_wall_s=0.35)  # ~35s of game time -> several 5s matches
    ids = sorted(origin.matches)
    assert ids[0] == 101 and len(ids) >= 3
    assert ids == list(range(101, 101 + len(ids)))


async def test_waits_for_origin_ready():
    calls = {"n": 0}

    async def handler(request):
        calls["n"] += 1
        assert request.url.path == "/ready"
        return httpx.Response(503 if calls["n"] < 3 else 200)

    sink = OriginSink(HttpConfig(origin_url="http://o", wait_for_origin_s=5), transport=httpx.MockTransport(handler))
    await sink.start()
    await sink.wait_for_origin()
    await sink.close()
    assert calls["n"] == 3

    sink = OriginSink(
        HttpConfig(origin_url="http://o", wait_for_origin_s=0.3),
        transport=httpx.MockTransport(lambda r: httpx.Response(500)),
    )
    await sink.start()
    with pytest.raises(RuntimeError):
        await sink.wait_for_origin()
    await sink.close()


async def test_client_errors_are_not_retried():
    seen = []

    def handler(request):
        seen.append(1)
        return httpx.Response(422, json={"detail": "bad"})

    sink = OriginSink(HttpConfig(origin_url="http://o", max_retries=5), transport=httpx.MockTransport(handler))
    await sink.start()
    eng = create_engine(101, MatchGroup(mode="arena"), 1)
    eng.create()
    op = eng.on_action()[0]
    assert await sink.send(op) == "failed"
    assert len(seen) == 1
    await sink.close()

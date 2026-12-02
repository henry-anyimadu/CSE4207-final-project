from collections import Counter
from datetime import UTC, datetime

import pytest

from gamesim.config import MatchGroup, SimConfig, load_config
from gamesim.engines import create_engine, timeline
from gamesim.models import EventCreate, MatchCreate
from gamesim.runner import generate

EPOCH = datetime(2026, 11, 8, 22, 0, tzinfo=UTC)


def play(spec: MatchGroup, match_id=101, seed=4207):
    eng = create_engine(match_id, spec, seed, epoch=EPOCH)
    ops = [op for _, batch in timeline(eng) for op in batch]
    return ops, eng


def events(ops):
    return [o.body for o in ops if o.kind == "event"]


def test_same_seed_same_requests():
    spec = MatchGroup(mode="rocket", actions_per_second=1, duration_s=60)
    a, _ = play(spec)
    b, _ = play(spec)
    assert [o.to_json_dict() for o in a] == [o.to_json_dict() for o in b]
    c, _ = play(spec, seed=1)
    assert [o.to_json_dict() for o in a] != [o.to_json_dict() for o in c]


@pytest.mark.parametrize("mode", ["arena", "rocket"])
def test_lifecycle(mode):
    ops, eng = play(MatchGroup(mode=mode, duration_s=30))
    assert ops[0].kind == "create_match" and ops[0].method == "POST" and ops[0].path == "/matches"
    assert ops[-1].kind == "finish_match" and ops[-1].method == "PATCH" and ops[-1].path == "/matches/101/finish"
    assert ops[-1].game_time_s == 30.0 and ops[-1].reason == "time_expired"
    assert all(o.kind == "event" and o.path == "/matches/101/events" for o in ops[1:-1])
    assert [o.seq for o in ops] == list(range(len(ops)))
    assert all(o.game_time_s < 30.0 for o in ops[:-1])  # nothing after the origin's clock runs out
    ids = [e.event_id for e in events(ops)]
    assert len(set(ids)) == len(ids)


@pytest.mark.parametrize("mode", ["arena", "rocket"])
def test_bodies_pass_origin_validation(mode):
    ops, _ = play(MatchGroup(mode=mode, duration_s=60, actions_per_second=4))
    MatchCreate.model_validate(ops[0].json_body())
    for o in ops[1:-1]:
        EventCreate.model_validate(o.json_body())  # same rules as origin/app/schemas.py
        assert o.json_body()["timestamp"].endswith("Z")


def test_match_create_shape():
    ops, eng = play(MatchGroup(mode="arena", players=7, duration_s=45))
    body = ops[0].json_body()
    assert body["match_id"] == 101 and body["duration_seconds"] == 45
    assert [t["team_id"] for t in body["teams"]] == [1, 2]
    assert [len(t["players"]) for t in body["teams"]] == [4, 3]
    assert [p["player_id"] for t in body["teams"] for p in t["players"]] == list(range(101001, 101008))


def test_arena_rules():
    ops, eng = play(MatchGroup(mode="arena", players=12, duration_s=120))
    evs = events(ops)
    kinds = Counter(e.type for e in evs)
    assert set(kinds) <= {"kill", "death", "assist", "score"} and kinds["kill"] > 0
    for e in evs:
        if e.type == "kill":
            assert eng.team_of[e.player_id] != eng.team_of[e.target_player_id]
            assert e.points == 100
    # assists credited to the killer's teammates, right after the kill
    for i, e in enumerate(evs):
        if e.type == "assist":
            j = i - 1
            while evs[j].type != "kill":
                j -= 1
            assert eng.team_of[e.player_id] == eng.team_of[evs[j].player_id] and e.player_id != evs[j].player_id
    exp = eng.expected.values()
    assert sum(x["kills"] for x in exp) == kinds["kill"]
    assert sum(x["deaths"] for x in exp) == kinds["kill"] + kinds["death"]


def test_arena_feature_selection():
    ops, _ = play(MatchGroup(mode="arena", features=["kills"], duration_s=30))
    assert {e.type for e in events(ops)} == {"kill"}
    ops, _ = play(MatchGroup(mode="arena", features=["kills", "falls"], duration_s=120))
    assert {e.type for e in events(ops)} == {"kill", "death"}


def test_rocket_rules():
    ops, eng = play(MatchGroup(mode="rocket", actions_per_second=1, duration_s=300))
    evs = events(ops)
    assert {e.type for e in evs} <= {"score", "assist", "boost"}
    assert {e.points for e in evs if e.type == "score"} <= {20, 100, 50, 25}
    # every goal (100) directly follows the same player's shot (20)
    for i, e in enumerate(evs):
        if e.type == "score" and e.points == 100:
            assert evs[i - 1].type == "score" and evs[i - 1].points == 20 and evs[i - 1].player_id == e.player_id
    goals = sum(1 for e in evs if e.type == "score" and e.points == 100)
    assert goals == sum(eng.goals.values())
    boosts = [e for e in evs if e.type == "boost"]
    assert boosts and all(0 <= e.boost <= 100 for e in boosts)


def test_rocket_boost_throttling():
    spec = MatchGroup(mode="rocket", actions_per_second=0.5, tick_hz=10, boost_interval_s=1.0, duration_s=60)
    ops, eng = play(spec)
    last: dict[int, float] = {}
    for o in ops:
        if o.kind == "event" and o.body.type == "boost":
            pid = o.body.player_id
            assert pid not in last or o.game_time_s - last[pid] >= 1.0 - 1e-9
            last[pid] = o.game_time_s
    n_throttled = sum(1 for o in ops if o.kind == "event" and o.body.type == "boost")
    ops0, _ = play(spec.model_copy(update={"boost_interval_s": 0}))
    assert n_throttled < sum(1 for o in ops0 if o.kind == "event" and o.body.type == "boost")
    ops_off, _ = play(MatchGroup(mode="rocket", features=["goals", "shots"], duration_s=60))
    assert not any(o.kind == "event" and o.body.type == "boost" for o in ops_off)


def test_expected_scores_follow_origin_rules():
    ops, eng = play(MatchGroup(mode="arena", duration_s=60))
    score = Counter()
    for e in events(ops):
        if e.type in ("kill", "assist", "score"):
            score[e.player_id] += e.points
    assert {p: eng.expected[p]["score"] for p in eng.player_ids} == {p: score[p] for p in eng.player_ids}
    assert sum(eng.team_scores().values()) == sum(score.values())


def test_player_ids_unique_across_matches():
    cfg = SimConfig(matches=[MatchGroup(mode="arena", count=3, duration_s=5)])
    creates = [o for o in generate(cfg) if o.kind == "create_match"]
    ids = [p.player_id for c in creates for t in c.body.teams for p in t.players]
    assert len(ids) == len(set(ids)) == 36


def test_generate_merges_matches_by_time():
    cfg = SimConfig(
        matches=[MatchGroup(mode="arena", count=2, duration_s=20), MatchGroup(mode="rocket", count=1, duration_s=20)]
    )
    ops = list(generate(cfg))
    assert {o.match_id for o in ops} == {101, 102, 103}
    assert [o.game_time_s for o in ops] == sorted(o.game_time_s for o in ops)


def test_config_validation_and_overrides(tmp_path):
    with pytest.raises(ValueError):
        MatchGroup(mode="arena", features=["kills", "goals"])
    with pytest.raises(ValueError):
        MatchGroup(mode="rocket", features=["goals"])  # shots required
    with pytest.raises(ValueError):
        MatchGroup(mode="arena", duration_s=0)  # origin needs a fixed length
    with pytest.raises(ValueError):
        SimConfig(
            matches=[MatchGroup(mode="arena", match_id_start=1, count=3), MatchGroup(mode="arena", match_id_start=2)]
        )
    with pytest.raises(ValueError):
        SimConfig(speed=0.5)
    f = tmp_path / "c.yaml"
    f.write_text("matches:\n  - mode: rocket\n    count: 2\n  - mode: arena\n")
    cfg = load_config(
        f, env={"ORIGIN_URL": "http://x:1", "GAMESIM_ACTIONS_PER_SECOND": "9", "GAMESIM_MATCH_ID_OFFSET": "1000"}
    )
    assert cfg.match_ids() == [1101, 1102, 1103]
    assert cfg.http.origin_url == "http://x:1"
    assert all(g.actions_per_second == 9 for g in cfg.matches)
    assert load_config(None, env={}).http.origin_url == "http://game-origin:8000"


def test_shipped_scenarios_load():
    from pathlib import Path

    for f in (Path(__file__).parent.parent / "scenarios").glob("*.yaml"):
        cfg = load_config(f, env={})
        assert cfg.match_ids()

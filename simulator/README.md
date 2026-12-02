# Gameplay simulator (`gamesim`)

Plays simulated matches and writes them **straight to the origin API**
(`origin/`). Viewers and k6 read through the caching proxy; the simulator
never goes through the proxy, so cached reads never touch game writes.

```
gamesim ──POST /matches, POST /matches/{id}/events, PATCH /matches/{id}/finish──▶ game-origin:8000 ──▶ PostgreSQL
   └── :9100/metrics (Prometheus)
```

It speaks the origin's API exactly as defined in `origin/app/schemas.py`. The
same validation rules are copied into `gamesim/models.py`, so a mismatch shows
up as a failing test rather than a wall of 422s.

## What a match looks like on the wire

1. `POST /matches` creates the match: id, `duration_seconds`, and two teams
   (`team_id` 1 and 2) with integer player ids and usernames.
2. `POST /matches/{id}/events`, a steady stream:

   | Game | Action | Event sent | Points |
   |---|---|---|---|
   | arena | kill | `kill` with `target_player_id` (origin adds the target's death) | 100 |
   | arena | assist | `assist` (teammates of the killer) | 50 |
   | arena | headshot | `score` | 25 |
   | arena | fall / environmental death | `death` | 0 |
   | rocket | shot | `score` | 20 |
   | rocket | goal | `score`, right after that player's shot | 100 |
   | rocket | assist on a goal | `assist` | 50 |
   | rocket | save | `score` | 50 |
   | rocket | demo | `score` | 25 |
   | rocket | boost level changed | `boost` (0–100), at most every `boost_interval_s` per car | – |

3. `PATCH /matches/{id}/finish` at full time. Nothing is sent at or after
   `duration_s`, because the origin rejects events once its own clock runs out.

IDs:
- **Players** are `match_id * 1000 + n`, so match 101 has players 101001, 101002, and so on. They're unique across matches, which the origin's global `players` table needs.
- **Events** are `match{match_id}-event{seq}`. They're deterministic, so a retry or a re-run is recognised by the origin as a duplicate and returns `200 {"duplicate": true}`. Nothing is ever double counted.

Run `gamesim describe -c <scenario>` to print every match id, team and player
id and username. That's the k6 target list
(`/matches/{id}/leaderboard`, `/matches/{id}/players/{player_id}`, ...).

## Quick start

```bash
cd simulator
pip install -e '.[dev]'

gamesim run -c scenarios/benchmark.yaml --origin-url http://localhost:8000
gamesim run -c scenarios/rocket.yaml --sink stdout --no-wait     # print requests, no origin needed
gamesim describe -c scenarios/benchmark.yaml                     # ids for k6
gamesim generate -c scenarios/arena.yaml -o requests.jsonl       # whole match instantly, deterministic
pytest
```

Against Minikube without deploying the simulator:

```bash
kubectl port-forward svc/game-origin 8000:8000
gamesim run -c scenarios/benchmark.yaml --origin-url http://localhost:8000
```

Docker (inside the cluster the default `http://game-origin:8000` already matches `k8s/04-origin.yaml`):

```bash
docker build -t gamesim simulator/
docker run --rm -e ORIGIN_URL=http://host.docker.internal:8000 \
  -e GAMESIM_CONFIG=/app/scenarios/rocket.yaml -p 9100:9100 gamesim
```

Run **one** simulator per scenario: a second copy would send the same requests.

## Re-running (important for benchmarks)

The origin refuses to create a match id that already exists. What happens on a re-run:

- **Same scenario and seed** (for example, a restarted simulator): it recognises
  its own match (same roster), carries on, and everything replays as a
  duplicate. **No new writes reach the origin.**
- **Different seed or roster:** that match is skipped with an error.

So for every benchmark run, either wipe the database:

```bash
kubectl exec game-postgres-0 -- psql -U game -d gameplay \
  -c "TRUNCATE game_events, match_player_stats, teams, players, matches CASCADE"
```

or shift to unused match ids, which keeps the exact same game:

```bash
GAMESIM_MATCH_ID_OFFSET=1000 gamesim run -c scenarios/benchmark.yaml   # match 101 -> 1101
```

## Scenarios (`scenarios/`)

| File | What | Match ids | Write load |
|---|---|---|---|
| `benchmark.yaml` | k6 baseline: one 12-player arena, 5 actions/s, 1 hour | 101 | ~9 req/s |
| `arena.yaml` | 16 players, all arena features, restarts every 5 min | 101 → 102 → … | ~9 req/s |
| `multi-match.yaml` | six arenas at once (10 and 20 players) | 101–106 | ~45 req/s |
| `rocket.yaml` | two 3v3 car-soccer matches with boost | 101–102 | ~13 req/s |
| `stress.yaml` | 20 rocket (every boost change) + 10 big arenas | 101–130 | ~670 req/s |

An *action* is one gameplay moment and may send several events: a kill plus
its assists and a headshot bonus.

### Config reference

```yaml
seed: 4207                # same seed + config => identical requests
match_id_offset: 0        # added to every match id (env GAMESIM_MATCH_ID_OFFSET)
sink: http                # http | stdout | file | null
output_path: null         # for sink: file (JSON lines)
metrics_port: 9100        # 0 disables
speed: 1.0                # fast-forward (>= 1); the origin's clock is wall time
http:
  origin_url: http://game-origin:8000
  health_path: /ready     # waited on at startup; /ready also checks PostgreSQL
  timeout_s: 2
  max_retries: 5          # 429 / 5xx / timeouts; exponential backoff
  concurrency_per_match: 4
  queue_size: 5000        # per match; the producer blocks when full
  wait_for_origin_s: 120
matches:
  - mode: arena           # arena | rocket
    count: 1              # concurrent matches in this group
    match_id_start: 101   # default: continues after the previous group
    actions_per_second: 5
    duration_s: 300       # 1-86400 (origin limit)
    on_end: stop          # stop | restart (next unused id)
    start_offset_s: 0
    features: [kills, assists, headshots, falls]   # arena; kills required
    players: 12           # arena; split across the two teams
    # rocket:
    team_size: 3
    tick_hz: 10           # boost simulation rate
    boost_interval_s: 1.0 # 0 = send every boost change
    # rocket features: [goals, shots, assists, saves, demos, boost]  (goals + shots required)
```

Environment overrides: `GAMESIM_CONFIG`, `ORIGIN_URL`, `GAMESIM_SEED`,
`GAMESIM_MATCH_ID_OFFSET`, `GAMESIM_SINK`, `GAMESIM_OUTPUT_PATH`,
`GAMESIM_METRICS_PORT`, `GAMESIM_SPEED`, `GAMESIM_WAIT_FOR_ORIGIN_S`, and,
applied to every match group, `GAMESIM_ACTIONS_PER_SECOND`,
`GAMESIM_DURATION_S`, `GAMESIM_ON_END`.

## Checking the origin got it right

Each engine tracks what the origin should end up with, using the origin's own
rules, in `engine.expected` (per player: kills, deaths, assists, score, boost)
and `engine.team_scores()`. `tests/fake_origin.py` re-implements the origin's
validation and stat rules for the unit tests. Against the real origin code
(SQLite), every player's numbers and both team scores matched exactly for
arena and rocket matches.

For freshness, the origin's responses carry `as_of`: the time of the last
applied event. There's no version counter.

## Metrics (`:9100/metrics`)

| Metric | Labels | Meaning |
|---|---|---|
| `gamesim_events_generated_total` | mode, type | requests produced (`type` = create_match, kill, death, assist, score, boost, finish_match) |
| `gamesim_events_sent_total` | mode, type, outcome (`ok`/`duplicate`/`failed`/`dropped`) | delivery results |
| `gamesim_send_latency_seconds` | mode | origin latency per attempt (histogram) |
| `gamesim_send_retries_total` | mode, reason | retries by status/exception |
| `gamesim_http_responses_total` | code | origin status codes |
| `gamesim_match_latest_seq` / `gamesim_match_acked_seq` | match_id, mode | newest request generated / acknowledged |
| `gamesim_queue_depth` / `gamesim_schedule_lag_seconds` | match_id | origin falling behind |
| `gamesim_active_matches` | mode | running matches |
| `gamesim_matches_finished_total` | mode, reason | completed matches |

## Layout

```
simulator/
  gamesim/
    models.py      origin request schemas (mirrors origin/app/schemas.py) + Op
    config.py      YAML + env config
    engines/       arena.py, rocket.py, base.py (deterministic timeline + expected stats), names.py
    runner.py      real-time pacing, per-match ordered sender, offline generate()
    sinks.py       origin HTTP client (retries, re-run detection), stdout, file, null
    metrics.py     Prometheus metrics
    cli.py         run / generate / describe
  scenarios/       ready-made YAML scenarios
  tests/           engine rules, origin-validation, end-to-end against fake_origin.py
```

On shutdown (SIGTERM/SIGINT) it stops generating, finishes the requests in
flight, drops the rest of the queue and exits within a couple of seconds. It
does not finish the match.

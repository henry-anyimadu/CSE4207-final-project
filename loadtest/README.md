# Load tests (k6)

k6 scripts for the caching benchmark. They play the "viewers" side: read
requests against the proxy (or straight at the origin for the baseline) while
the gameplay simulator keeps writing to the origin.

| File | What it does | Design-doc workload |
|---|---|---|
| `smoke.js` | One pass over every endpoint with checks. Run first. | sanity check |
| `leaderboard.js` | Fixed req/s on one leaderboard | 1. repeated leaderboard, 5. freshness |
| `mixed.js` | 60% leaderboard / 25% player / 10% stats / 5% recent events | 2. mixed traffic |
| `ttl-sweep.sh` | `leaderboard.js` at proxy TTLs 0, 1, 2, 5, 10s | 3. TTL comparison |
| `ramp.js` | Rate climbs to `PEAK` req/s and holds | 4. higher concurrency |
| `run.sh` | Runs any script in all three modes back to back | cache / bypass / direct |
| `common.js` | Shared config, request helper, custom metrics | |

Every script reports `data_age` (freshness, workload 5) and `cache_hits`.

## Modes

Set with `MODE=` (`run.sh` does all three for you):

| MODE | Route | Measures |
|---|---|---|
| `cache` (default) | k6 → proxy → Redis / origin | caching on |
| `bypass` | k6 → proxy → origin (sends `x-cache-bypass: true`) | proxy overhead, no caching |
| `direct` | k6 → origin | baseline |

## Setup (Minikube)

Install k6 (`brew install k6`). The scripts work on k6 1.x and 2.x.

```bash
# 1. the stack (from alfred_check1)
kubectl apply -f k8s/

# 2. origin port-forward: used by the simulator and by MODE=direct
kubectl port-forward svc/game-origin 8000:8000

# 3. start a match (from simulator/). benchmark.yaml = match 101, 12 players, 5 actions/s, 1 hour
gamesim run -c scenarios/benchmark.yaml --origin-url http://localhost:8000

# 4. proxy URL. Use the Service, not a port-forward: a port-forward only hits one
#    of the two proxy pods. (On macOS, leave this command running in its own terminal.)
minikube service proxy --url          # prints something like http://127.0.0.1:52345

export PROXY_URL=http://127.0.0.1:52345
export ORIGIN_URL=http://localhost:8000
```

Then:

```bash
cd loadtest
k6 run smoke.js && MODE=direct k6 run smoke.js     # everything green?
./run.sh leaderboard.js                            # the main A/B/C comparison
./run.sh mixed.js
./ttl-sweep.sh
./run.sh ramp.js
```

Results land in `loadtest/results/` (git-ignored), one text file per mode.

## Knobs (environment variables)

| Var | Default | Used by |
|---|---|---|
| `MODE` | `cache` | all |
| `PROXY_URL` / `ORIGIN_URL` | `http://localhost:8080` / `http://localhost:8000` | all |
| `MATCH_ID` | `101` | all; must be a live match from the simulator |
| `PLAYERS` | `12` | player requests; ids are `m{MATCH_ID}p01` .. `m{MATCH_ID}p{PLAYERS}` |
| `RATE` | `100` req/s | leaderboard, mixed |
| `DURATION` | `1m` | leaderboard, mixed |
| `PEAK` | `1000` req/s | ramp |
| `TTLS` | `0 1 2 5 10` | ttl-sweep |
| `PAUSE` | `15` s | run.sh, gap between modes |

If the simulator plays a different match (another scenario, or a changed
`match_id_start`), set `MATCH_ID` to match: `gamesim describe -c <scenario>`
lists the ids.

## Reading the results

In each run's summary, look at:

- **`http_req_duration{name:leaderboard}`**: latency (p50 / p95 / p99). `mixed.js` also prints a line for `player`, `stats` and `recent_events`.
- **`cache_hits`**: share of `X-Cache: HIT`. It's 0 in bypass mode, and missing in direct mode because the origin doesn't send the header.
- **`data_age`**: how old the data was when it arrived (`now - as_of`). Direct mode is the baseline, about half the gap between game events. Caching adds up to one TTL on top.
- **Origin load**: every bypass or direct request reaches the origin. In cache mode, roughly `(1 - cache_hits) × requests` do. The origin's own `/metrics` (Prometheus) gives the exact count.
- **`http_req_failed` / `checks`**: should stay at about 0% / 100%. In `ramp.js`, the point where they break is the finding.

Sanity numbers, from Alfred's origin and proxy run locally on SQLite (not
Minikube), single client, TTL 1s, 5 game actions per second:

| | direct | bypass | cache |
|---|---|---|---|
| data age, median | ~95 ms | ~90 ms | ~450-600 ms |
| hit rate | – | 0% | ~99% |

### Caveats

- **Different network paths.** Direct mode goes through `kubectl port-forward` and the proxy through the NodePort, so the latency comparison isn't perfectly like-for-like. For the final numbers, running k6 inside the cluster removes that difference.
- **Clocks.** `data_age` compares your laptop's clock with the origin pod's. Minikube's clock can drift, especially after the laptop sleeps. Compare against the direct-mode baseline from the same session rather than reading absolute values.

## Sending results to Prometheus / Grafana

Deploy the monitoring stack first (`kubectl apply -k monitoring/`, see
`monitoring/README.md`), then:

```bash
export K6_PROMETHEUS_RW_SERVER_URL=$(minikube service prometheus --url)/api/v1/write
./run.sh leaderboard.js
```

With that variable set, `run.sh` and `ttl-sweep.sh` add
`-o experimental-prometheus-rw`, p50/p95/p99/max trend stats and stale markers.
Every series carries `mode`, `name`, `match` and `testid` tags (plus `ttl`
from the sweep), and the **Live game caching** dashboard splits on them.

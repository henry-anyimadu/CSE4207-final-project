# CSE 4207 Final Project — Live Game Analytics & Caching Proxy

A containerized, Kubernetes-deployed live game analytics backend designed to benchmark how a short-TTL Redis caching proxy reduces origin/database load and improves viewer read latency during live gameplay.

## Architecture Overview

The stack runs on **Minikube** and separates live gameplay writes from high-concurrency viewer reads:

```text
Live Writes (never cached):
  Gameplay Simulator (gamesim) ──POST──▶ game-origin:8000 ──▶ game-postgres:5432

Cached / Bypassed Reads (viewers & k6):
  Client / k6 ──GET──▶ proxy:8080 (NodePort 30080) ──▶ redis:6379
                                      │
                               (on cache MISS / BYPASS)
                                      ▼
                               game-origin:8000 ──▶ game-postgres:5432

Direct-Origin Baseline Reads (k6):
  k6 ──GET──▶ game-origin:8000 ──▶ game-postgres:5432
```

### Services & Tech Stack

| Component | Path | Stack | K8s Workload & Service | Role |
| :--- | :--- | :--- | :--- | :--- |
| **PostgreSQL** | `k8s/03-postgres.yaml` | PostgreSQL 16 | `StatefulSet` (`game-postgres:5432`, Headless) | Persistent store for players, matches, teams, stats, and events (`1Gi` PVC). |
| **Origin API** | `origin/` | FastAPI, SQLAlchemy 2.0, Psycopg2, Prometheus Instrumentator | `Deployment` (`game-origin:8000`, `ClusterIP`) | Stateless API handling match lifecycle, atomic event ingestion, live analytics queries, and `/metrics`. |
| **Redis Cache** | `k8s/redis.yaml` | Redis 7 Alpine (`128mb`, `allkeys-lru`) | `Deployment` (`redis:6379`, `ClusterIP`) | Shared in-memory cache across proxy replicas. |
| **Caching Proxy** | `proxy/` | FastAPI, `httpx`, `redis.asyncio` | `Deployment` (2 replicas, `proxy:8080`, `NodePort 30080`) | Transparent `GET` caching layer with per-endpoint TTLs, `X-Cache` headers, bypass mode, and fail-open behavior. |
| **Gameplay Simulator** | `simulator/` | Python (`gamesim`), Pydantic, `httpx`, Prometheus client | Local / Docker (K8s manifest pending) | Deterministic synthetic match event generator (`arena` & `rocket` modes) with `:9100/metrics`. |

---

## Repository Structure

```text
CSE4207-final-project/
├── origin/                  # FastAPI Origin API + SQLAlchemy models + Dockerfile
│   ├── app/
│   │   ├── database.py      # PostgreSQL / SQLite connection & session setup
│   │   ├── main.py          # Match, event ingestion, analytics, /health, /ready, /metrics
│   │   ├── models.py        # ORM schema (players, matches, teams, match_player_stats, game_events)
│   │   └── schemas.py       # Pydantic v2 validation schemas
│   ├── Dockerfile
│   └── requirements.txt
├── proxy/                   # FastAPI + Redis Caching Proxy + Dockerfile
│   ├── main.py              # Per-endpoint TTL caching, X-Cache headers, X-Cache-Bypass
│   ├── Dockerfile
│   └── requirements.txt
├── simulator/               # Deterministic live gameplay simulator (gamesim)
│   ├── gamesim/             # Arena & Rocket engines, HTTP/file/stdout sinks, CLI, metrics
│   ├── scenarios/           # benchmark.yaml, arena.yaml, rocket.yaml, multi-match.yaml, stress.yaml
│   ├── contract/            # JSON Schema & example event payloads
│   ├── tests/               # Pytest suite for engines & runner
│   ├── Dockerfile
│   └── README.md
└── k8s/                     # Minikube Kubernetes manifests
    ├── 01-postgres-storage.yaml
    ├── 02-configmap.yaml
    ├── 03-postgres.yaml
    ├── 04-origin.yaml
    ├── configmap.yaml       # Duplicate of 02-configmap.yaml (pending cleanup)
    ├── secret.yaml          # PostgreSQL credentials
    ├── redis.yaml
    └── proxy.yaml
```

---

## Project Status

### Completed
- **Database & Persistence (`k8s/01-postgres-storage.yaml`, `k8s/03-postgres.yaml`):** PostgreSQL 16 StatefulSet running with persistent storage (`game-postgres-pvc`), readiness probes, and normalized relational tables (`players`, `matches`, `teams`, `match_player_stats`, `game_events`).
- **Origin API (`origin/` & `k8s/04-origin.yaml`):** Deployed and running in Minikube (`alfredsaccount/live-game-origin:v1`). Implements match creation/finishing, idempotent event ingestion with row locking, leaderboard/player/match/state/recent-event read endpoints, `/health`, `/ready`, and Prometheus `/metrics`.
- **Redis & Caching Proxy (`proxy/`, `k8s/redis.yaml`, `k8s/proxy.yaml`):** Built and pushed with `linux/amd64` compatibility (`alfredsaccount/game-proxy:v1`) and deployed to Minikube with 2 proxy replicas sharing 1 Redis instance.
  - Configured per-endpoint TTLs:
    - `/matches/{id}/leaderboard` — `1s`
    - `/matches/{id}/players/{id}` — `2s`
    - `/matches/{id}/stats` — `5s`
    - `/matches/{id}/events/recent` — `1s`
  - Supports `CACHE_ENABLED=false` and per-request `X-Cache-Bypass: true` header.
  - Updated `k8s/proxy.yaml` to point `ORIGIN_URL` to `http://game-origin:8000` (fixing the earlier `http://origin:8000` DNS mismatch).
- **Gameplay Simulator (`simulator/`):** Full `gamesim` package complete with `arena` and `rocket` engines, 5 YAML scenarios, JSON schema contract, unit tests, Dockerfile, and Prometheus metrics on `:9100/metrics`.

### In Progress
- **End-to-End Proxy Cache Verification:** Re-applying the updated `k8s/proxy.yaml` (`ORIGIN_URL=http://game-origin:8000`) and confirming `X-Cache: MISS` → `X-Cache: HIT` → `X-Cache: BYPASS` responses plus Redis key inspection against live match data.

---

## What Still Needs to Be Done

### 1. Reconcile the Origin ↔ Simulator Event Contract (High Priority)
There is currently a schema mismatch between `simulator` (`gamesim`) and `origin`:
- **Event types & lifecycle:** `gamesim` emits `match_start`, `match_end`, `tick`, `damage`, `headshot`, `goal`, `shot`, `save`, and `demo` events (expecting `match_start` to auto-create/reset a match), whereas `origin/app/schemas.py` currently only accepts `kill`, `death`, `assist`, `score`, `boost` and requires pre-creating matches via `POST /matches`.
- **ID types:** `gamesim` uses string IDs (`player_id: "m101p03"`, `team_id: "blue"` / `"t1"`), whereas `origin` expects integers (`int`).
- **Staleness tracking:** `gamesim` includes an incrementing `seq` field so `origin` can return `"version": <max_seq>` alongside `as_of` for quantifying cache staleness in `k6` and Grafana.
- **Action:** Update `origin` (models, schemas, and `POST /matches/{match_id}/events`) to align with `simulator/gamesim/reference.py` and `simulator/contract/gameplay-event.schema.json` (or build an adapter layer).

### 2. Proxy Enhancements & Observability
- **Prometheus Metrics:** Instrument `proxy/main.py` to expose `/metrics` (request latency histograms, cache hit/miss/bypass counters, origin error counts) and add `prometheus.io/*` scrape annotations to `k8s/proxy.yaml`.
- **Missing Cache Rule:** Add `/matches/{match_id}/state` to `TTL_RULES` in `proxy/main.py` if viewers or load tests will query that endpoint.
- **ConfigMap for Benchmark Sweeps:** Move `proxy` TTL and `CACHE_ENABLED` environment variables into a dedicated `ConfigMap` (`k8s/proxy-config.yaml`) to run TTL sweeps (`0s`, `1s`, `2s`, `5s`, `10s`) without editing the Deployment manifest.

### 3. Deploy Simulator to Minikube
- Build and push a multi-arch (`linux/amd64,linux/arm64`) Docker image for `simulator/`.
- Add a Kubernetes manifest (e.g., `k8s/07-simulator.yaml`, single replica) with `ORIGIN_URL=http://game-origin:8000` and `GAMESIM_CONFIG=/app/scenarios/benchmark.yaml`.

### 4. Load Testing (`k6`)
- Add `k6/` scripts to benchmark all three test modes under identical simulator write load:
  1. **Direct Origin** (`k6` → `game-origin:8000`; expose via `NodePort` or `port-forward`)
  2. **Cache Bypass** (`k6` → `proxy:8080` with `X-Cache-Bypass: true` or `CACHE_ENABLED=false`)
  3. **Cache On** (`k6` → `proxy:8080` across multiple TTL configurations)
- Collect p50/p95/p99 latency, throughput (RPS), error rate, cache hit ratio, origin QPS reduction, and data staleness.

### 5. Monitoring Stack (Prometheus & Grafana)
- Deploy Prometheus and Grafana in Minikube to scrape:
  - `game-origin:8000/metrics`
  - `proxy:8080/metrics` (once added)
  - `gamesim:9100/metrics`
- Create dashboards visualizing cache hit rate, latency distributions, origin request offload, PostgreSQL load, and staleness lag.

### 6. Repository & Manifest Cleanup
- Remove the duplicate `k8s/configmap.yaml` (keep `k8s/02-configmap.yaml`).
- Standardize manifest naming order (e.g., `05-redis.yaml`, `06-proxy.yaml`, `07-simulator.yaml`).
- Replace hardcoded credentials in `k8s/secret.yaml` with a `secret.yaml.example` template and add `k8s/secret.yaml` to `.gitignore`.
- Add automated unit/integration tests for `origin/` and `proxy/`.

---

## Quick Start (Minikube)

### 1. Start Minikube and Deploy Services
```bash
minikube start

kubectl apply -f k8s/01-postgres-storage.yaml
kubectl apply -f k8s/02-configmap.yaml
kubectl apply -f k8s/secret.yaml
kubectl apply -f k8s/03-postgres.yaml
kubectl apply -f k8s/04-origin.yaml
kubectl apply -f k8s/redis.yaml
kubectl apply -f k8s/proxy.yaml

kubectl get pods
```

### 2. Access and Test the Proxy
```bash
# Terminal 1: expose proxy locally
kubectl port-forward svc/proxy 8080:8080

# Terminal 2: check health & test MISS -> HIT -> BYPASS
curl -i http://localhost:8080/health
curl -i http://localhost:8080/matches/101/stats
curl -i http://localhost:8080/matches/101/stats
curl -i -H "X-Cache-Bypass: true" http://localhost:8080/matches/101/stats

# Inspect cached keys in Redis
kubectl exec deploy/redis -- redis-cli KEYS "*"
```

### 3. Build & Push Multi-Arch Images (Apple Silicon → Minikube)
```bash
docker buildx build --platform linux/amd64,linux/arm64 \
  -t alfredsaccount/game-proxy:v1 --push ./proxy
```

### 4. Stop the Stack
```bash
# Stop entire Minikube cluster (preserves manifests & DB volume)
minikube stop

# Or keep Minikube running and scale project pods to 0
kubectl scale deployment game-origin proxy redis --replicas=0
kubectl scale statefulset game-postgres --replicas=0
```

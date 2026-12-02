# Monitoring (Prometheus + Grafana)

One command adds observability to the stack in Minikube:

```bash
kubectl apply -k monitoring/      # note: -k, not -f
kubectl get pods -w               # wait for prometheus, grafana, redis-exporter to be Ready
```

Then open:

```bash
minikube service grafana --url      # dashboard (port 30030)
minikube service prometheus --url   # Prometheus UI (port 30090): Status > Targets shows what's scraped
```

Grafana opens straight on the **Live game caching** dashboard. No login: anonymous
access has the Admin role, so you can edit panels. That's fine on your laptop;
don't reuse this setup anywhere public.

## What feeds it

| Source | How it gets in | Gives you |
|---|---|---|
| **Origin** (`k8s/04-origin.yaml`) | scraped (pod annotations) | requests/s and latency per endpoint |
| **Simulator** (`k8s/simulator.yaml`, in-cluster) | scraped (pod annotations) | write rate, write errors, write latency, backlog |
| **Redis** via `redis-exporter` | scraped | cache hits/misses (= the proxy's cache lookups), keys, memory |
| **k6** | pushed (remote write) when you run `run.sh` / `ttl-sweep.sh` | viewer latency, data age (staleness), hit rate, all split by `mode` |

To send k6 results:

```bash
export K6_PROMETHEUS_RW_SERVER_URL=$(minikube service prometheus --url)/api/v1/write
cd loadtest && ./run.sh leaderboard.js
```

`run.sh` adds `-o experimental-prometheus-rw` and p50/p95/p99/max when that
variable is set. Each run gets its own `testid`; pick one or more in the
dashboard's **k6 run** dropdown to compare.

## The dashboard

- **Headline:** cache hit rate, viewer requests/s vs origin reads/s, game writes/s, k6 errors.
- **Viewers (k6):** latency p50/p95/p99 and data age p50/p95 per mode (cache / bypass / direct), requests/s and client-side hit rate per mode.
- **Origin load:** viewer requests vs reads reaching the origin (the gap is what the cache absorbs), Redis hits vs misses, origin traffic and latency per endpoint.
- **Game writes:** events/s by type, failures and retries, POST latency and backlog. These should stay flat during every benchmark.
- **Redis:** keys, memory, up, plus how many pods Prometheus is scraping (expect 3).

## Gaps and gotchas

- **The proxy isn't scraped.** It has no `/metrics`, and its catch-all route would forward `/metrics` to the origin, so you'd get the origin's numbers mislabelled as the proxy's. Cache hit/miss comes from Redis instead. That's exact, because the proxy only touches Redis for lookups and stores. Proxy-side latency comes from k6. To get server-side proxy metrics, the proxy owner would add `prometheus-fastapi-instrumentator` (as the origin does), plus the same three `prometheus.io/*` annotations on its pods.
- **A simulator on your laptop doesn't show up.** Prometheus can only scrape the in-cluster `gamesim` pod. If you run it from your laptop instead, the "Game writes" panels stay empty.
- **Data is lost on restart.** Prometheus keeps data in an `emptyDir`, so a pod restart wipes it. Fine for demos; export or screenshot what you need for the report.
- **k6 times are in seconds.** k6 sends time values to Prometheus in seconds, so the latency and data-age panels use seconds. The k6 console prints ms, so 0.66 s on the dashboard = 660 ms in the k6 summary.
- **Comparing runs.** `run.sh` sends stale markers, so each run's lines stop when it ends. Use the **k6 run** dropdown to show one run or put several side by side.

## Files

```
monitoring/
  kustomization.yaml          what `kubectl apply -k` deploys; builds the ConfigMaps
  prometheus.yaml             Prometheus + RBAC (read pods in this namespace) + NodePort 30090
  prometheus.yml              scrape config (annotated pods) - remote-write receiver is on
  redis-exporter.yaml         Redis stats for Prometheus
  grafana.yaml                Grafana + NodePort 30030
  grafana/                    provisioned datasource + dashboard provider
  dashboards/live-game.json   the dashboard
```

Changed the dashboard in the UI and want to keep it? Use Share > Export > JSON,
save it over `dashboards/live-game.json`, then run `kubectl apply -k monitoring/`
and `kubectl rollout restart deployment/grafana`.

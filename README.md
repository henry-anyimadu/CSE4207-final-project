# CSE4207 Final Project: Live Game Caching

Gameplay simulator → origin API (PostgreSQL) ← caching proxy (Redis) ← k6 viewers, watched with Prometheus + Grafana.

## 1. Start everything

```bash
minikube start --memory=4096
kubectl apply -f k8s/            # postgres, origin, redis, proxy, simulator (match 101 starts automatically)
kubectl apply -k monitoring/     # prometheus, grafana, redis-exporter
kubectl get pods -w              # wait until everything is Running
```

## 2. Open the dashboard

```bash
minikube service grafana --url   # open the URL → "Live game caching" dashboard
```

## 3. Run the load tests

Keep this running in its own terminal tab (needed for direct-to-origin mode):

```bash
kubectl port-forward svc/game-origin 8000:8000
```

Then, in another tab:

```bash
export PROXY_URL=$(minikube service proxy --url)
export ORIGIN_URL=http://localhost:8000
export K6_PROMETHEUS_RW_SERVER_URL=$(minikube service prometheus --url)/api/v1/write

cd loadtest
k6 run smoke.js                  # quick check that everything responds
./run.sh leaderboard.js          # cache vs bypass vs direct: watch it live in Grafana
```

Other tests: `./run.sh mixed.js`, `./run.sh ramp.js`, `./ttl-sweep.sh`. Results are saved in `loadtest/results/`.

More detail: `loadtest/README.md`, `monitoring/README.md`, `simulator/README.md`.

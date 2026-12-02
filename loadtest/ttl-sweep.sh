#!/usr/bin/env bash
# Workload 3: the same leaderboard load at different cache TTLs.
#
# For each TTL, sets TTL_LEADERBOARD on the proxy Deployment, waits for the
# new pods, then runs leaderboard.js in cache mode. Compare cache_hits,
# http_req_duration and data_age across the result files.
#
#   ./ttl-sweep.sh
#   TTLS="1 2 5" RATE=200 ./ttl-sweep.sh
#
# Notes:
# - The proxy only takes whole seconds. TTL 0 means "don't cache" (X-Cache: BYPASS).
# - PROXY_URL must point at the proxy Service (NodePort), not a port-forward:
#   a port-forward is tied to one pod and breaks when the rollout replaces it.
# - Puts the proxy back to TTL_LEADERBOARD=1 at the end.
set -u

cd "$(dirname "$0")"
mkdir -p results
run_id=$(date +%Y%m%d-%H%M%S)

output_flags=""
if [ -n "${K6_PROMETHEUS_RW_SERVER_URL:-}" ]; then
  output_flags="-o experimental-prometheus-rw"
  export K6_PROMETHEUS_RW_TREND_STATS="${K6_PROMETHEUS_RW_TREND_STATS:-p(50),p(95),p(99),max}"
  export K6_PROMETHEUS_RW_STALE_MARKERS=true # end each run's series cleanly in Grafana
fi

for ttl in ${TTLS:-0 1 2 5 10}; do
  echo "=== TTL_LEADERBOARD=${ttl}"
  kubectl set env deployment/proxy TTL_LEADERBOARD="$ttl"
  kubectl rollout status deployment/proxy --timeout=120s
  sleep 15 # let entries cached under the previous TTL expire

  out="results/${run_id}-ttl-${ttl}.txt"
  MODE=cache k6 run $output_flags --tag testid="$run_id" --tag ttl="$ttl" leaderboard.js 2>&1 | tee "$out"
done

kubectl set env deployment/proxy TTL_LEADERBOARD=1
echo "done. results in loadtest/results/${run_id}-ttl-*"

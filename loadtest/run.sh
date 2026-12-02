#!/usr/bin/env bash
# Run one workload in each mode, back to back, with the same settings, and
# save each summary to results/.
#
#   ./run.sh leaderboard.js                    # cache, bypass, direct
#   ./run.sh mixed.js cache direct             # just these modes
#   RATE=300 DURATION=2m ./run.sh leaderboard.js
#
# Needs PROXY_URL and ORIGIN_URL (see README). If K6_PROMETHEUS_RW_SERVER_URL
# is set, results also go to Prometheus.
set -u

script=${1:?usage: ./run.sh <script.js> [cache|bypass|direct ...]}
shift
modes=${*:-cache bypass direct}

cd "$(dirname "$0")"
mkdir -p results
run_id=$(date +%Y%m%d-%H%M%S)

output_flags=""
if [ -n "${K6_PROMETHEUS_RW_SERVER_URL:-}" ]; then
  output_flags="-o experimental-prometheus-rw"
  export K6_PROMETHEUS_RW_TREND_STATS="${K6_PROMETHEUS_RW_TREND_STATS:-p(50),p(95),p(99),max}"
  export K6_PROMETHEUS_RW_STALE_MARKERS=true # end each run's series cleanly in Grafana
fi

for mode in $modes; do
  out="results/${run_id}-${script%.js}-${mode}.txt"
  echo "=== ${script} mode=${mode} -> ${out}"
  MODE=$mode k6 run $output_flags --tag testid="$run_id" "$script" 2>&1 | tee "$out"
  # let the origin settle and old cache entries expire before the next mode
  sleep "${PAUSE:-15}"
done

echo "done. results in loadtest/results/${run_id}-*"

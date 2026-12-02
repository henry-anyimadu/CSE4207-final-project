// Workload 4: keep raising the request rate to find where things fall over.
//
// Ramps the leaderboard rate up in steps to PEAK req/s (default 1000), holds
// it, then backs off. Watch where latency and errors start climbing in each
// mode: with caching the origin should barely notice; without it, it won't
// keep up.
//
//   k6 run ramp.js
//   PEAK=2000 MODE=direct k6 run ramp.js

import { get, MATCH_ID, recordAge, tags, thresholds } from './common.js';

const PEAK = Number(__ENV.PEAK || 1000);

export const options = {
  tags: tags,
  thresholds: thresholds,
  scenarios: {
    ramp: {
      executor: 'ramping-arrival-rate',
      startRate: 10,
      timeUnit: '1s',
      preAllocatedVUs: 100,
      maxVUs: 2000,
      stages: [
        { target: Math.round(PEAK * 0.1), duration: '30s' },
        { target: Math.round(PEAK * 0.25), duration: '30s' },
        { target: Math.round(PEAK * 0.5), duration: '30s' },
        { target: PEAK, duration: '30s' },
        { target: PEAK, duration: '1m' }, // hold at the peak
        { target: 0, duration: '15s' },
      ],
    },
  },
};

export default function () {
  const res = get(`/matches/${MATCH_ID}/leaderboard`, 'leaderboard');
  recordAge(res, 'leaderboard');
}

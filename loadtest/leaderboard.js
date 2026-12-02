// Workload 1: lots of viewers watching the same live leaderboard.
//
// Sends a fixed RATE of requests per second no matter how fast the server
// answers (constant-arrival-rate), so cache / bypass / direct runs all offer
// the same load and the origin request counts are comparable.
// 100 req/s is roughly "100 viewers refreshing once a second".
//
//   k6 run leaderboard.js
//   RATE=300 DURATION=2m MODE=bypass k6 run leaderboard.js

import { get, MATCH_ID, recordAge, tags, thresholds } from './common.js';

export const options = {
  tags: tags,
  thresholds: thresholds,
  scenarios: {
    leaderboard: {
      executor: 'constant-arrival-rate',
      rate: Number(__ENV.RATE || 100),
      timeUnit: '1s',
      duration: __ENV.DURATION || '1m',
      preAllocatedVUs: 50,
      maxVUs: 500,
    },
  },
};

export default function () {
  const res = get(`/matches/${MATCH_ID}/leaderboard`, 'leaderboard');
  recordAge(res, 'leaderboard');
}

// Workload 2: a mix of what viewers' pages would ask for.
//
//   60% leaderboard, 25% one player's stats, 10% match stats, 5% recent events
//
//   k6 run mixed.js
//   RATE=200 MODE=direct k6 run mixed.js

import { get, MATCH_ID, randomPlayerId, recordAge, tags, thresholds } from './common.js';

// show a summary line per endpoint, not just the leaderboard
const perEndpoint = {
  'http_req_duration{name:player}': ['p(95)<1000'],
  'http_req_duration{name:stats}': ['p(95)<1000'],
  'http_req_duration{name:recent_events}': ['p(95)<1000'],
  'cache_hits{name:player}': ['rate>=0'],
  'cache_hits{name:stats}': ['rate>=0'],
};

export const options = {
  tags: tags,
  thresholds: Object.assign({}, thresholds, perEndpoint),
  scenarios: {
    mixed: {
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
  const r = Math.random();

  if (r < 0.6) {
    const res = get(`/matches/${MATCH_ID}/leaderboard`, 'leaderboard');
    recordAge(res, 'leaderboard');
  } else if (r < 0.85) {
    get(`/matches/${MATCH_ID}/players/${randomPlayerId()}`, 'player');
  } else if (r < 0.95) {
    const res = get(`/matches/${MATCH_ID}/stats`, 'stats');
    recordAge(res, 'stats');
  } else {
    get(`/matches/${MATCH_ID}/events/recent`, 'recent_events');
  }
}

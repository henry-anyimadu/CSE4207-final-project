// Smoke test: one pass over every endpoint, checking the responses look right.
// Run this first (in each mode) to make sure the URLs, match id and player ids are correct.
//
//   k6 run smoke.js
//   MODE=direct k6 run smoke.js

import { check, sleep } from 'k6';
import { get, MATCH_ID, MODE, PLAYERS, randomPlayerId, recordAge, tags } from './common.js';

export const options = {
  vus: 1,
  iterations: 3,
  tags: tags,
  thresholds: { checks: ['rate==1'] },
};

export default function () {
  const lb = get(`/matches/${MATCH_ID}/leaderboard`, 'leaderboard');
  check(lb, {
    'leaderboard has as_of': (r) => r.status === 200 && !!r.json('as_of'),
    'leaderboard has all players': (r) => r.status === 200 && (r.json('players') || []).length === PLAYERS,
  });
  recordAge(lb, 'leaderboard');

  const pid = randomPlayerId();
  const player = get(`/matches/${MATCH_ID}/players/${pid}`, 'player');
  check(player, { 'player response mentions the player': (r) => (r.body || '').includes(pid) });

  get(`/matches/${MATCH_ID}/stats`, 'stats');
  get(`/matches/${MATCH_ID}/events/recent`, 'recent_events');

  if (MODE !== 'direct') {
    // ask twice in a row: the second one should come from Redis (cache mode) or skip it (bypass mode)
    const again = get(`/matches/${MATCH_ID}/leaderboard`, 'leaderboard');
    const expected = MODE === 'cache' ? 'HIT' : 'BYPASS';
    check(again, { [`second leaderboard is ${expected}`]: (r) => r.headers['X-Cache'] === expected });
  }
  sleep(1);
}

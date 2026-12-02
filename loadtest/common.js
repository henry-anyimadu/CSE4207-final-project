// Shared bits for the k6 scripts.
//
// MODE picks which path we're measuring:
//   cache   -> proxy with Redis caching (default)
//   bypass  -> proxy, but send x-cache-bypass so every request goes to the origin
//   direct  -> origin only, no proxy (baseline)

import http from 'k6/http';
import { check } from 'k6';
import { Rate, Trend } from 'k6/metrics';

export const MODE = __ENV.MODE || 'cache';
const PROXY_URL = __ENV.PROXY_URL || 'http://localhost:8080';
const ORIGIN_URL = __ENV.ORIGIN_URL || 'http://localhost:8000';
const BASE_URL = MODE === 'direct' ? ORIGIN_URL : PROXY_URL;
const HEADERS = MODE === 'bypass' ? { 'x-cache-bypass': 'true' } : {};

if (!['cache', 'bypass', 'direct'].includes(MODE)) {
  throw new Error(`MODE must be cache, bypass or direct (got ${MODE})`);
}

// Match the simulator is playing (gamesim describe shows these).
// Player ids look like m101p01..m101p12 (match id + 2-digit player number).
export const MATCH_ID = Number(__ENV.MATCH_ID || 101);
export const PLAYERS = Number(__ENV.PLAYERS || 12);

export function randomPlayerId() {
  const n = 1 + Math.floor(Math.random() * PLAYERS);
  return `m${MATCH_ID}p${String(n).padStart(2, '0')}`;
}

// Custom metrics
export const cacheHits = new Rate('cache_hits'); // share of responses with X-Cache: HIT
export const dataAge = new Trend('data_age', true); // how old the data was when we got it (now - as_of)

// GET a path, tag it with a short name (so /players/101001 and /players/101007
// show up as one "player" line in the results) and count cache hits.
export function get(path, name) {
  const res = http.get(`${BASE_URL}${path}`, { headers: HEADERS, tags: { name: name } });
  check(res, { 'status is 200': (r) => r.status === 200 });

  const xcache = res.headers['X-Cache']; // HIT / MISS / BYPASS (missing in direct mode)
  if (xcache) {
    cacheHits.add(xcache === 'HIT', { name: name });
  }
  return res;
}

// Record how stale a response was. The origin sets as_of to the time of the
// last event it applied, so in direct mode this is ~half the gap between
// events; with caching it grows by up to the TTL.
export function recordAge(res, name) {
  if (res.status !== 200) return;
  const age = ageMs(res.json('as_of'));
  if (age !== null) {
    dataAge.add(age, { name: name });
  }
}

// as_of looks like 2026-12-02T06:34:33.229359+00:00. JS dates only take
// milliseconds, so cut the fraction down to 3 digits before parsing.
export function ageMs(asOf) {
  if (!asOf) return null;
  const m = String(asOf).match(/^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(\.\d+)?(Z|[+-]\d{2}:\d{2})?$/);
  if (!m) return null;
  const millis = (m[2] || '.000').slice(0, 4).padEnd(4, '0');
  const t = Date.parse(m[1] + millis + (m[3] || 'Z'));
  return isNaN(t) ? null : Date.now() - t;
}

// Same pass/fail rules for every script. Latency limits are generous on
// purpose: these are for spotting broken runs, not for grading.
// (k6 only prints a {name:...} line in the summary if a threshold mentions
// it, so the leaderboard ones are here mostly to get them shown.)
export const thresholds = {
  http_req_failed: ['rate<0.01'],
  checks: ['rate>0.99'],
  http_req_duration: ['p(95)<1000'],
  'http_req_duration{name:leaderboard}': ['p(95)<1000'],
  'data_age{name:leaderboard}': ['p(95)<30000'],
  'cache_hits{name:leaderboard}': ['rate>=0'],
};

// Every metric from this run gets a mode tag, so Grafana / the summary can
// split cache vs bypass vs direct.
export const tags = { mode: MODE, match: String(MATCH_ID) };

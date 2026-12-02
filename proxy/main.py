import os
import re
from contextlib import asynccontextmanager

import httpx
import redis.asyncio as redis
from fastapi import FastAPI, Request, Response

REDIS_URL = os.getenv("REDIS_URL", "redis://redis:6379/0")
ORIGIN_URL = os.getenv("ORIGIN_URL", "http://game-origin:8000")
CACHE_ENABLED = os.getenv("CACHE_ENABLED", "true").lower() == "true"


TTL_RULES: list[tuple[re.Pattern[str], int]] = [
    (re.compile(r"^/matches/\d+/leaderboard$"), int(os.getenv("TTL_LEADERBOARD", "1"))),
    (re.compile(r"^/matches/\d+/players/[^/]+$"), int(os.getenv("TTL_PLAYER_STATS", "2"))),
    (re.compile(r"^/matches/\d+/stats$"), int(os.getenv("TTL_MATCH_STATS", "5"))),
    (re.compile(r"^/matches/\d+/state$"), int(os.getenv("TTL_MATCH_STATE", "1"))),
    (re.compile(r"^/matches/\d+/events/recent$"), int(os.getenv("TTL_RECENT_EVENTS", "1"))),
]


def get_ttl(path: str) -> int:
    for pattern, ttl in TTL_RULES:
        if pattern.match(path):
            return ttl
    return 0  # Non-matching routes are not cached


def build_cache_key(request: Request) -> str:
    # Sort query params so ?a=1&b=2 and ?b=2&a=1 share one cache key
    query = "&".join(f"{k}={v}" for k, v in sorted(request.query_params.multi_items()))
    return f"cache:GET:{request.url.path}" + (f"?{query}" if query else "")


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Reuse connection pools across requests (critical under k6 load)
    app.state.redis = redis.from_url(REDIS_URL, decode_responses=False)
    app.state.http = httpx.AsyncClient(base_url=ORIGIN_URL, timeout=5.0)
    yield
    await app.state.http.aclose()
    await app.state.redis.aclose()


app = FastAPI(title="Live Game Caching Proxy", lifespan=lifespan)


@app.get("/health")
async def health():
    redis_ok = await app.state.redis.ping()
    return {"status": "ok", "redis": redis_ok}


@app.get("/{full_path:path}")
async def proxy_get(full_path: str, request: Request):
    path = f"/{full_path}"
    ttl = get_ttl(path)
    bypass = (
        not CACHE_ENABLED
        or request.headers.get("x-cache-bypass", "").lower() == "true"
        or ttl <= 0
    )
    cache_key = build_cache_key(request)

    # 1. Try Redis first
    if not bypass:
        try:
            cached_body = await app.state.redis.get(cache_key)
            if cached_body is not None:
                return Response(
                    content=cached_body,
                    status_code=200,
                    media_type="application/json",
                    headers={"X-Cache": "HIT", "X-Cache-TTL": str(ttl)},
                )
        except redis.RedisError:
            # Fail open: if Redis is unreachable, fall through to origin
            pass

    # 2. Cache MISS (or bypass): call Origin API -> PostgreSQL
    origin_resp = await app.state.http.get(path, params=request.query_params)
    cache_status = "BYPASS" if bypass else "MISS"

    # 3. Store successful responses in Redis with TTL
    if not bypass and origin_resp.status_code == 200:
        try:
            await app.state.redis.setex(cache_key, ttl, origin_resp.content)
        except redis.RedisError:
            pass

    return Response(
        content=origin_resp.content,
        status_code=origin_resp.status_code,
        media_type=origin_resp.headers.get("content-type", "application/json"),
        headers={"X-Cache": cache_status, "X-Cache-TTL": str(ttl)},
    )
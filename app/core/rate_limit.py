"""Fixed-window rate limiting in Redis (shared across API replicas).

Fails open: if Redis is down we log and allow the request, so an outage of an
optional dependency never locks recruiters out.
"""

from __future__ import annotations

from collections.abc import Callable

from fastapi import HTTPException, Request

from app.core.config import get_settings
from app.core.logging import get_logger
from app.utils.redis_client import get_redis

log = get_logger(__name__)


def client_ip(request: Request) -> str:
    # Uvicorn runs with --proxy-headers behind the reverse proxy, so client.host is the real IP.
    return request.client.host if request.client else "unknown"


async def hit(key: str, limit: int, window_seconds: int) -> tuple[bool, int]:
    """Returns (allowed, retry_after_seconds)."""
    redis = get_redis()
    try:
        full = f"hirevoice:rl:{key}"
        count = await redis.incr(full)
        if count == 1:
            await redis.expire(full, window_seconds)
        if count > limit:
            ttl = await redis.ttl(full)
            return False, max(1, ttl)
        return True, 0
    except Exception as exc:  # noqa: BLE001
        log.warning("rate limiter unavailable, allowing request", extra={"error": repr(exc)})
        return True, 0


def limit(name: str, per: Callable[[], int], window_seconds: int):
    """FastAPI dependency: ``Depends(limit("login", lambda: s.rate_limit_login_per_minute, 60))``."""

    async def dependency(request: Request) -> None:
        if not get_settings().rate_limit_enabled:
            return
        allowed, retry = await hit(f"{name}:{client_ip(request)}", per(), window_seconds)
        if not allowed:
            raise HTTPException(status_code=429, detail="Too many requests", headers={"Retry-After": str(retry)})

    return dependency

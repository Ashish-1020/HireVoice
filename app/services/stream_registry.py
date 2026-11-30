"""Cross-replica coordination for live media streams (Redis).

A call may have at most one live media stream. If Exotel (or an attacker who
somehow holds a valid URL) opens a second WebSocket for the same call while the
first is live, it is refused. Fails open when Redis is unavailable.
"""

from __future__ import annotations

import uuid

from app.core.logging import get_logger
from app.utils.redis_client import get_redis

log = get_logger(__name__)


def _key(call_id: uuid.UUID) -> str:
    return f"hirevoice:stream:{call_id}"


async def acquire_stream(call_id: uuid.UUID, ttl_seconds: int) -> bool:
    try:
        return bool(await get_redis().set(_key(call_id), "1", nx=True, ex=ttl_seconds))
    except Exception as exc:  # noqa: BLE001
        log.warning("stream registry unavailable, allowing stream", extra={"error": repr(exc)})
        return True


async def release_stream(call_id: uuid.UUID) -> None:
    try:
        await get_redis().delete(_key(call_id))
    except Exception as exc:  # noqa: BLE001
        log.warning("could not release stream lock", extra={"error": repr(exc)})

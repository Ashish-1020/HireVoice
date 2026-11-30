from __future__ import annotations

import asyncio
from typing import Literal

from fastapi import APIRouter, Response, status
from pydantic import BaseModel

from app.core.config import get_settings
from app.core.logging import get_logger
from app.database.session import check_database
from app.utils.redis_client import check_redis

router = APIRouter(tags=["health"])
log = get_logger(__name__)

CHECK_TIMEOUT_SECONDS = 3.0


class LivenessResponse(BaseModel):
    status: Literal["ok"]
    app: str
    environment: str


class ComponentStatus(BaseModel):
    database: Literal["ok", "error"]
    redis: Literal["ok", "error"]


class ReadinessResponse(BaseModel):
    status: Literal["ok", "degraded", "error"]
    components: ComponentStatus
    # Only booleans: never return credential values.
    integrations_configured: dict[str, bool]


async def _probe(name: str, coro) -> Literal["ok", "error"]:
    try:
        await asyncio.wait_for(coro, timeout=CHECK_TIMEOUT_SECONDS)
        return "ok"
    except Exception as exc:  # noqa: BLE001 - health checks must not raise
        log.warning("health check failed", extra={"component": name, "error": repr(exc)})
        return "error"


@router.get("/health", response_model=LivenessResponse)
async def liveness() -> LivenessResponse:
    """Process is up. Does not touch dependencies."""
    s = get_settings()
    return LivenessResponse(status="ok", app=s.app_name, environment=s.environment)


@router.get("/health/ready", response_model=ReadinessResponse)
async def readiness(response: Response) -> ReadinessResponse:
    """Dependencies reachable. Postgres is required; Redis is optional (degraded)."""
    db, redis = await asyncio.gather(
        _probe("database", check_database()), _probe("redis", check_redis())
    )
    if db == "error":
        overall: Literal["ok", "degraded", "error"] = "error"
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    elif redis == "error":
        overall = "degraded"
    else:
        overall = "ok"
    return ReadinessResponse(
        status=overall,
        components=ComponentStatus(database=db, redis=redis),
        integrations_configured=get_settings().integration_status(),
    )

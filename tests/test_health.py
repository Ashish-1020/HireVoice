from __future__ import annotations

import httpx


async def test_liveness(client: httpx.AsyncClient) -> None:
    r = await client.get("/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert body["environment"] == "test"
    assert r.headers["X-Request-ID"]


async def test_liveness_under_api_prefix(client: httpx.AsyncClient) -> None:
    r = await client.get("/api/v1/health")
    assert r.status_code == 200


async def test_request_id_is_propagated(client: httpx.AsyncClient) -> None:
    r = await client.get("/health", headers={"X-Request-ID": "abc-123"})
    assert r.headers["X-Request-ID"] == "abc-123"


async def test_readiness_reports_dependencies(client: httpx.AsyncClient) -> None:
    r = await client.get("/health/ready")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["components"]["database"] == "ok"
    assert body["components"]["redis"] == "ok"
    assert body["status"] == "ok"
    # Only booleans are exposed, never credentials.
    assert all(isinstance(v, bool) for v in body["integrations_configured"].values())


async def test_readiness_fails_when_database_unreachable(
    client: httpx.AsyncClient, monkeypatch
) -> None:
    from app.api.routes import health

    async def broken() -> bool:
        raise ConnectionError("db down")

    monkeypatch.setattr(health, "check_database", broken)
    r = await client.get("/health/ready")
    assert r.status_code == 503
    assert r.json()["status"] == "error"


async def test_readiness_degraded_without_redis(client: httpx.AsyncClient, monkeypatch) -> None:
    from app.api.routes import health

    async def broken() -> bool:
        raise ConnectionError("redis down")

    monkeypatch.setattr(health, "check_redis", broken)
    r = await client.get("/health/ready")
    assert r.status_code == 200
    assert r.json()["status"] == "degraded"

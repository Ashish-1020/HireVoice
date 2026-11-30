"""Shared fixtures.

Tests run against a dedicated Postgres database (``hirevoice_test``) in Docker.
Every test runs inside a transaction that is rolled back, so tests are isolated.
"""

from __future__ import annotations

import os

# Must be set before the app (and its cached settings) is imported.
os.environ["ENVIRONMENT"] = "test"
# Tests must not depend on the wall clock; calling-hour logic is tested explicitly.
os.environ["CALLING_HOURS_START"] = "00:00"
os.environ["CALLING_HOURS_END"] = "23:59"
os.environ["TELEPHONY_PROVIDER"] = "mock"
os.environ["PUBLIC_BASE_URL"] = "https://hirevoice.test"
os.environ["SECRET_KEY"] = "test-secret-key-not-for-production"
os.environ["RATE_LIMIT_ENABLED"] = "false"  # enabled explicitly in test_phase7
os.environ["METRICS_TOKEN"] = ""
os.environ["ALLOWED_HOSTS"] = "*"
os.environ["TEST_PHONE_ALLOWLIST"] = ""
os.environ["EMAIL_PROVIDER"] = "console"  # tests never send real email
os.environ["SMTP_HOST"] = ""
# Never let tests reach real providers even if .env has credentials.
for _k in ("OPENAI_API_KEY", "EXOTEL_API_KEY", "EXOTEL_API_TOKEN", "LIVEKIT_API_SECRET"):
    os.environ[_k] = ""
_TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL",
    "postgresql+asyncpg://hirevoice:hirevoice_dev_password@localhost:5432/hirevoice_test",
)
os.environ["DATABASE_URL"] = _TEST_DB_URL

import uuid  # noqa: E402
from collections.abc import AsyncIterator, Iterator  # noqa: E402
from pathlib import Path  # noqa: E402

import httpx  # noqa: E402
import pytest  # noqa: E402
from alembic import command  # noqa: E402
from alembic.config import Config  # noqa: E402
from sqlalchemy import text  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine  # noqa: E402
from sqlalchemy.pool import NullPool  # noqa: E402

from app.database.session import dispose_engine  # noqa: E402
from app.utils.redis_client import close_redis  # noqa: E402

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def alembic_config() -> Config:
    cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(PROJECT_ROOT / "migrations"))
    cfg.set_main_option("sqlalchemy.url", _TEST_DB_URL)
    return cfg


@pytest.fixture(scope="session", autouse=True)
def migrated_database() -> Iterator[None]:
    """Build the schema from migrations (not create_all) so migrations are tested too."""
    cfg = alembic_config()
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")
    yield


@pytest.fixture
async def db_session() -> AsyncIterator[AsyncSession]:
    engine = create_async_engine(_TEST_DB_URL, poolclass=NullPool)
    async with engine.connect() as conn:
        trans = await conn.begin()
        session = AsyncSession(
            bind=conn, expire_on_commit=False, join_transaction_mode="create_savepoint"
        )
        try:
            yield session
        finally:
            await session.close()
            await trans.rollback()
    await engine.dispose()


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    from app.main import app

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c
    # Globals are bound to this test's event loop; reset them.
    await dispose_engine()
    await close_redis()


async def _delete_orgs(*org_ids: uuid.UUID) -> None:
    """Organizations cascade to every tenant-owned row."""
    engine = create_async_engine(_TEST_DB_URL, poolclass=NullPool)
    async with engine.begin() as conn:
        for oid in org_ids:
            await conn.execute(text("DELETE FROM organizations WHERE id = :id"), {"id": oid})
    await engine.dispose()


@pytest.fixture
async def api(client: httpx.AsyncClient) -> AsyncIterator[httpx.AsyncClient]:
    """Authenticated client for a freshly registered organization (admin)."""
    slug = f"t-{uuid.uuid4().hex[:12]}"
    r = await client.post(
        "/api/v1/auth/register",
        json={
            "organization_name": "Test Org",
            "organization_slug": slug,
            "full_name": "Admin",
            "email": f"{slug}@example.com",
            "password": "correct-horse-battery",
        },
    )
    assert r.status_code == 201, r.text
    client.headers["Authorization"] = f"Bearer {r.json()['access_token']}"
    me = (await client.get("/api/v1/auth/me")).json()
    client.org_id = uuid.UUID(me["organization_id"])  # type: ignore[attr-defined]
    yield client
    await _delete_orgs(client.org_id)  # type: ignore[attr-defined]


@pytest.fixture
async def session_factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """Real, committing sessions (for services that manage their own
    transactions, row locks and concurrency). Pair with ``org``."""
    engine = create_async_engine(_TEST_DB_URL, poolclass=NullPool)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
async def org(session_factory) -> AsyncIterator:
    from tests.factories import create_org

    async with session_factory() as s:
        o = await create_org(s)
    yield o
    await _delete_orgs(o.id)

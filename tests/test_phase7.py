"""Phase 7: monitoring, hardening, safety guards, performance budgets."""

from __future__ import annotations

import asyncio
import time
import uuid

import httpx
import pytest
from pydantic import SecretStr, ValidationError

from app.core.config import Settings, get_settings
from app.core.metrics import REGISTRY
from app.models.enums import TelephonyProvider
from app.telephony.provider_interface import MockTelephonyProvider
from app.voice.audio_resampler import StreamingResampler


def metric(name: str, **labels) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


# ---------------------------------------------------------------- monitoring
async def test_metrics_endpoint_and_http_metrics(client: httpx.AsyncClient) -> None:
    before = metric("hirevoice_http_requests_total", method="GET", route="/health", status="200")
    await client.get("/health")
    r = await client.get("/metrics")
    assert r.status_code == 200 and "hirevoice_http_requests_total" in r.text
    assert metric("hirevoice_http_requests_total", method="GET", route="/health", status="200") == before + 1
    # Route templates, not raw paths, keep label cardinality bounded.
    await client.get(f"/api/v1/calls/{uuid.uuid4()}")
    assert metric("hirevoice_http_requests_total", method="GET", route="/api/v1/calls/{call_id}", status="401") >= 1


async def test_metrics_token_required_when_configured(client: httpx.AsyncClient, monkeypatch) -> None:
    from app.main import create_app
    monkeypatch.setattr(get_settings(), "metrics_token", SecretStr("s3cret-metrics-token"))
    app = create_app()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        assert (await c.get("/metrics")).status_code == 401
        assert (await c.get("/metrics", headers={"Authorization": "Bearer wrong"})).status_code == 401
        assert (await c.get("/metrics", headers={"Authorization": "Bearer s3cret-metrics-token"})).status_code == 200


async def test_tool_and_outcome_metrics(session_factory, org) -> None:
    from app.agents.campaign_context import load_call_context
    from app.agents.tools import RecruiterToolkit
    from app.services import call_service
    from tests.factories import create_call, create_campaign, create_candidate

    async with session_factory() as s:
        camp = await create_campaign(s, org.id)
        cand = await create_candidate(s, org.id, campaign_id=camp.id)
        call = await create_call(s, camp, cand)
        await call_service.mark_call_connected(s, call.id)
        ctx = await load_call_context(s, call.id)
    tk = RecruiterToolkit(session_factory, ctx)
    ok_before = metric("hirevoice_tool_calls_total", tool="confirm_identity_and_consent", success="true")
    wrong_before = metric("hirevoice_call_outcomes_total", outcome="wrong_number")
    await tk.dispatch("confirm_identity_and_consent", {"is_correct_person": False, "agreed_to_continue": False})
    assert metric("hirevoice_tool_calls_total", tool="confirm_identity_and_consent", success="true") == ok_before + 1
    assert metric("hirevoice_call_outcomes_total", outcome="wrong_number") == wrong_before + 1


# ---------------------------------------------------------------- hardening
async def test_security_headers(client: httpx.AsyncClient) -> None:
    r = await client.get("/api/v1/health")
    assert r.headers["X-Content-Type-Options"] == "nosniff"
    assert r.headers["X-Frame-Options"] == "DENY"
    assert r.headers["Cache-Control"] == "no-store"
    assert len((await client.get("/health", headers={"X-Request-ID": "x" * 500})).headers["X-Request-ID"]) == 64


async def test_login_rate_limit(client: httpx.AsyncClient, monkeypatch) -> None:
    s = get_settings()
    monkeypatch.setattr(s, "rate_limit_enabled", True)
    monkeypatch.setattr(s, "rate_limit_login_per_minute", 3)
    from app.utils.redis_client import get_redis
    await get_redis().delete("hirevoice:rl:login:127.0.0.1")
    codes = [(await client.post("/api/v1/auth/token", data={"username": "nobody@example.com", "password": "x"}))
             .status_code for _ in range(5)]
    assert codes[:3] == [401, 401, 401] and codes[3:] == [429, 429]
    r = await client.post("/api/v1/auth/token", data={"username": "nobody@example.com", "password": "x"})
    assert int(r.headers["Retry-After"]) > 0
    await get_redis().delete("hirevoice:rl:login:127.0.0.1")


async def test_rate_limiter_fails_open_without_redis(monkeypatch) -> None:
    from app.core import rate_limit

    class Broken:
        async def incr(self, *_):
            raise ConnectionError("redis down")

    monkeypatch.setattr(rate_limit, "get_redis", lambda: Broken())
    assert await rate_limit.hit("k", 1, 60) == (True, 0)


def test_production_settings_guards() -> None:
    base = dict(_env_file=None, environment="production", secret_key="x" * 64, cors_origins="https://app.example.com",
                allow_self_registration=False, metrics_token="m" * 32, email_provider="smtp",
                smtp_host="smtp.example.com")
    with pytest.raises(ValidationError, match="SMTP_HOST"):
        Settings(**{**base, "smtp_host": "mailpit"})  # dev mail catcher must never be used in production
    Settings(**base)  # valid
    with pytest.raises(ValidationError, match="ALLOW_SELF_REGISTRATION"):
        Settings(**{**base, "allow_self_registration": True})
    with pytest.raises(ValidationError, match="METRICS_TOKEN"):
        Settings(**{**base, "metrics_token": ""})
    with pytest.raises(ValidationError, match="https"):
        Settings(**{**base, "telephony_provider": "exotel", "public_base_url": "http://x.ngrok.app",
                    "openai_api_key": "sk"})
    with pytest.raises(ValidationError, match="OPENAI_API_KEY"):
        Settings(**{**base, "telephony_provider": "exotel", "public_base_url": "https://x.example.com"})


async def test_dev_credentials_cannot_call_real_candidates(api: httpx.AsyncClient, monkeypatch) -> None:
    """Outside production, the Exotel provider may only dial allow-listed test numbers."""
    from app.main import app
    from app.telephony.provider_interface import get_telephony_provider

    fake_exotel = MockTelephonyProvider()
    fake_exotel.name = TelephonyProvider.EXOTEL
    app.dependency_overrides[get_telephony_provider] = lambda: fake_exotel
    try:
        camp = (await api.post("/api/v1/campaigns", json={
            "name": "x", "company_name": "A", "company_introduction": "a", "job_title": "t", "job_description": "d",
            "status": "active", "calling_window_start": "00:00", "calling_window_end": "23:59"})).json()
        real = (await api.post("/api/v1/candidates", json={"full_name": "Real Candidate", "phone_number": "9811111111",
                                                           "campaign_id": camp["id"], "calling_consent": True})).json()
        mine = (await api.post("/api/v1/candidates", json={"full_name": "Me", "phone_number": "9822222222",
                                                           "campaign_id": camp["id"], "calling_consent": True})).json()
        monkeypatch.setattr(get_settings(), "test_phone_allowlist", "+91 98222 22222")

        r = await api.post("/api/v1/calls/initiate", json={"campaign_id": camp["id"], "candidate_id": real["id"]})
        assert r.status_code == 422 and r.json()["code"] == "test_number_only"
        assert fake_exotel.requests == []
        r = await api.post("/api/v1/calls/initiate", json={"campaign_id": camp["id"], "candidate_id": mine["id"]})
        assert r.status_code == 201, r.text
        assert len(fake_exotel.requests) == 1
    finally:
        app.dependency_overrides.pop(get_telephony_provider, None)


async def test_single_live_stream_per_call() -> None:
    from app.services.stream_registry import acquire_stream, release_stream
    from app.utils.redis_client import close_redis
    cid = uuid.uuid4()
    try:
        assert await acquire_stream(cid, 60) is True
        assert await acquire_stream(cid, 60) is False  # duplicate refused
        await release_stream(cid)
        assert await acquire_stream(cid, 60) is True
        await release_stream(cid)
    finally:
        await close_redis()


async def test_graceful_shutdown_hangs_up_live_calls(session_factory, org) -> None:
    from app.models import Call
    from app.models.enums import CallOutcome
    from app.voice.websocket_handler import ExotelCallBridge
    from tests.factories import create_call, create_campaign, create_candidate
    from tests.fakes import FakeExotelSocket, FakeRealtime, Say

    async with session_factory() as s:
        camp = await create_campaign(s, org.id)
        cand = await create_candidate(s, org.id, campaign_id=camp.id)
        call = await create_call(s, camp, cand)
    sock = FakeExotelSocket()
    sock.connect_and_start()
    bridge = ExotelCallBridge(sock, call_id=call.id, session_factory=session_factory,
                              realtime_factory=lambda ctx: FakeRealtime([Say("Hello, I'm Asha, an AI assistant.")]))
    task = asyncio.create_task(bridge.run())
    for _ in range(250):  # wait until the greeting audio is flowing (condition, not timer)
        if "greeting_latency_ms" in bridge.stats:
            break
        await asyncio.sleep(0.02)
    bridge.request_hangup("server shutting down")
    await asyncio.wait_for(task, 5)
    assert bridge.end_reason == "server shutting down" and sock.closed
    assert bridge.stats.get("greeting_latency_ms") is not None
    async with session_factory() as s:
        c = await s.get(Call, call.id)
        assert c.outcome == CallOutcome.INCOMPLETE  # retry policy applies, nothing lost


# ---------------------------------------------------------------- performance budgets
@pytest.mark.parametrize("src,dst", [(8000, 24000), (24000, 8000)])
def test_resampler_is_fast_enough_for_realtime(src: int, dst: int) -> None:
    """One 100 ms frame must convert in well under 100 ms (budget: 2 ms)."""
    r = StreamingResampler(src, dst)
    frame = b"\x10\x00" * (src // 10)
    r.process(frame)  # warm up
    t0 = time.perf_counter()
    for _ in range(100):
        r.process(frame)
    per_frame_ms = (time.perf_counter() - t0) * 1000 / 100
    assert per_frame_ms < 2.0, per_frame_ms


async def test_tool_execution_latency_budget(session_factory, org) -> None:
    """Tool round-trips happen while the candidate waits: keep them fast."""
    from app.agents.campaign_context import load_call_context
    from app.agents.tools import RecruiterToolkit
    from app.services import call_service
    from tests.factories import create_call, create_campaign, create_candidate

    async with session_factory() as s:
        camp = await create_campaign(s, org.id)
        cand = await create_candidate(s, org.id, campaign_id=camp.id)
        call = await create_call(s, camp, cand)
        await call_service.mark_call_connected(s, call.id)
        ctx = await load_call_context(s, call.id)
    tk = RecruiterToolkit(session_factory, ctx)
    await tk.dispatch("confirm_identity_and_consent", {"is_correct_person": True, "agreed_to_continue": True})
    t0 = time.perf_counter()
    r = await tk.dispatch("save_screening_answer", {"question_key": "experience_years", "answer": "4",
                                                    "confidence": "confirmed", "normalized_value": 4})
    elapsed_ms = (time.perf_counter() - t0) * 1000
    assert r["success"] and elapsed_ms < 250, elapsed_ms

"""Call initiation policy, idempotency, summaries, slots/booking API and analytics."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from app.main import app
from app.telephony.provider_interface import MockTelephonyProvider, get_telephony_provider

CAMPAIGN = {
    "name": "Hiring", "company_name": "Acme", "company_introduction": "Acme builds payments software.",
    "job_title": "Python Developer", "job_description": "Build APIs.", "status": "active",
    "calling_window_start": "00:00", "calling_window_end": "23:59", "max_attempts_per_candidate": 2,
    "retry_interval_minutes": 30,
    "screening_questions": [{"question_key": "experience_years", "question_text": "Years of Python?"}],
}


@pytest.fixture
def provider():
    p = MockTelephonyProvider()
    app.dependency_overrides[get_telephony_provider] = lambda: p
    yield p
    app.dependency_overrides.pop(get_telephony_provider, None)


async def make(api: httpx.AsyncClient, *, consent: bool = True, campaign: dict | None = None):
    camp = (await api.post("/api/v1/campaigns", json=campaign or CAMPAIGN)).json()
    phone = "98" + uuid.uuid4().int.__str__()[:8]
    cand = (await api.post("/api/v1/candidates", json={"full_name": "Ravi", "phone_number": phone,
                                                       "campaign_id": camp["id"], "calling_consent": consent})).json()
    return camp, cand


async def initiate(api, camp, cand, key: str | None = None):
    headers = {"Idempotency-Key": key} if key else {}
    return await api.post("/api/v1/calls/initiate", json={"campaign_id": camp["id"], "candidate_id": cand["id"]},
                          headers=headers)


async def test_initiate_call_and_idempotency(api, provider) -> None:
    camp, cand = await make(api)
    r = await initiate(api, camp, cand, "idem-key-0001")
    assert r.status_code == 201, r.text
    call = r.json()
    assert call["status"] == "initiated" and call["conversation_state"] == "CALLING"
    assert call["provider_call_id"].startswith("mock-")
    req = provider.requests[0]
    assert "token=" in req.stream_url and "sample-rate=" in req.stream_url and req.stream_url.startswith("wss://")
    assert req.record is False  # no recording consent

    again = await initiate(api, camp, cand, "idem-key-0001")
    assert again.status_code == 200 and again.json()["id"] == call["id"]
    assert len(provider.requests) == 1  # never dialed twice

    # A second, different request while the first call is live is refused.
    assert (await initiate(api, camp, cand, "idem-key-0002")).status_code == 409

    got = (await api.get(f"/api/v1/calls/{call['id']}")).json()
    assert got["id"] == call["id"]
    assert (await api.get(f"/api/v1/calls/{call['id']}/transcript")).json()["lines"] == []
    summary = (await api.get(f"/api/v1/calls/{call['id']}/summary")).json()
    assert summary["structured"]["unanswered_questions"][0]["question_key"] == "experience_years"


async def test_initiate_requires_consent(api, provider) -> None:
    camp, cand = await make(api, consent=False)
    r = await initiate(api, camp, cand)
    assert r.status_code == 422 and r.json()["code"] == "no_consent"
    assert provider.requests == []


async def test_initiate_blocks_opted_out_and_unenrolled(api, provider) -> None:
    camp, cand = await make(api)
    await api.post(f"/api/v1/candidates/{cand['id']}/consents",
                   json={"consent_type": "calling", "status": "revoked", "source": "manual"})
    assert (await initiate(api, camp, cand)).json()["code"] == "no_consent"

    other = (await api.post("/api/v1/candidates", json={"full_name": "X", "phone_number": "9123456780",
                                                        "calling_consent": True})).json()
    assert (await initiate(api, camp, other)).json()["code"] == "not_enrolled"


async def test_initiate_respects_calling_hours(api, provider, monkeypatch) -> None:
    from app.services import calling_policy
    camp, cand = await make(api)
    monkeypatch.setattr(calling_policy, "is_within_calling_hours", lambda c, now=None: False)
    r = await initiate(api, camp, cand)
    assert r.status_code == 422 and r.json()["code"] == "outside_calling_hours"


async def test_inactive_campaign(api, provider) -> None:
    camp, cand = await make(api, campaign={**CAMPAIGN, "status": "draft"})
    assert (await initiate(api, camp, cand)).json()["code"] == "campaign_inactive"


async def test_provider_failure_marks_call_failed_and_schedules_retry(api, provider, session_factory) -> None:
    from sqlalchemy import select

    from app.models import Call, CampaignCandidate
    camp, cand = await make(api)
    provider.fail_with = "Exotel returned HTTP 403: account not enabled"
    r = await initiate(api, camp, cand, "fail-key-001")
    assert r.status_code == 502
    async with session_factory() as s:
        call = (await s.execute(select(Call).where(Call.idempotency_key == "fail-key-001"))).scalar_one()
        assert call.status.value == "failed" and call.conversation_state.value == "FAILED"
        assert call.outcome.value == "failed"
        cc = await s.get(CampaignCandidate, call.campaign_candidate_id)
        assert cc.status.value == "pending" and cc.next_attempt_at is not None  # retry policy, not auto-redial
    provider.fail_with = None
    # Retry too soon is refused by policy.
    r = await initiate(api, camp, cand, "fail-key-002")
    assert r.status_code == 422 and r.json()["code"] == "retry_too_soon"


async def test_max_attempts(api, provider, session_factory) -> None:
    from sqlalchemy import select

    from app.models import CampaignCandidate
    camp, cand = await make(api)
    async with session_factory() as s:
        cc = (await s.execute(select(CampaignCandidate).where(
            CampaignCandidate.candidate_id == uuid.UUID(cand["id"])))).scalar_one()
        cc.attempt_count = 2
        await s.commit()
    assert (await initiate(api, camp, cand)).json()["code"] == "max_attempts"


async def test_slots_booking_and_analytics_api(api) -> None:
    camp, cand = await make(api)
    start = (datetime.now(UTC) + timedelta(days=1)).replace(hour=6, minute=0, second=0, microsecond=0)
    slots = [{"start_time": (start + timedelta(hours=i)).isoformat(),
              "end_time": (start + timedelta(hours=i, minutes=30)).isoformat(), "interviewer_name": "Priya"}
             for i in range(2)]
    r = await api.post(f"/api/v1/campaigns/{camp['id']}/interview-slots", json={"slots": slots})
    assert r.status_code == 201, r.text
    bad = await api.post(f"/api/v1/campaigns/{camp['id']}/interview-slots",
                         json={"slots": [{"start_time": "2030-01-01T10:00:00", "end_time": "2030-01-01T11:00:00"}]})
    assert bad.status_code == 422  # naive datetimes rejected

    listed = (await api.get(f"/api/v1/campaigns/{camp['id']}/interview-slots")).json()
    assert len(listed) == 2
    b = await api.post("/api/v1/interviews/book", json={"candidate_id": cand["id"], "slot_id": listed[0]["id"]})
    assert b.status_code == 201, b.text
    again = await api.post("/api/v1/interviews/book", json={"candidate_id": cand["id"], "slot_id": listed[0]["id"]})
    assert again.status_code == 200 and again.json()["id"] == b.json()["id"]
    other = await api.post("/api/v1/interviews/book", json={"candidate_id": cand["id"], "slot_id": listed[1]["id"]})
    assert other.status_code == 409 and other.json()["code"] == "already_booked"

    assert len((await api.get(f"/api/v1/campaigns/{camp['id']}/interview-slots")).json()) == 1

    stats = (await api.get(f"/api/v1/campaigns/{camp['id']}/analytics")).json()
    assert stats["candidates"]["total"] == 1 and stats["interviews"]["booked"] == 1
    assert stats["interviews"]["seats_booked"] == 1

    cancel = await api.post(f"/api/v1/interviews/{b.json()['id']}/cancel")
    assert cancel.json()["status"] == "cancelled"

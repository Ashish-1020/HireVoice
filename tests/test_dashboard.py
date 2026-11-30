"""Recruiter dashboard: static UI serving and the API endpoints it relies on
(start calling a campaign, call/booking lists, enriched candidates, team)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from app.main import app
from app.telephony.provider_interface import MockTelephonyProvider, get_telephony_provider

CAMPAIGN = {
    "name": "Dashboard test", "company_name": "Acme", "company_introduction": "Payments.", "job_title": "Dev",
    "job_description": "APIs.", "status": "draft", "calling_window_start": "00:00", "calling_window_end": "23:59",
    "max_attempts_per_candidate": 2,
    "screening_questions": [{"question_key": "years", "question_text": "Years of experience?", "answer_type": "number"}],
}
CSV = ("full_name,phone_number,consent_calling\n"
       "Asha Rao,9811100001,yes\nBharat Jain,9811100002,yes\nChitra Das,9811100003,no\n")


@pytest.fixture
def provider():
    p = MockTelephonyProvider()
    app.dependency_overrides[get_telephony_provider] = lambda: p
    yield p
    app.dependency_overrides.pop(get_telephony_provider, None)


async def setup_campaign(api: httpx.AsyncClient) -> dict:
    camp = (await api.post("/api/v1/campaigns", json=CAMPAIGN)).json()
    r = await api.post("/api/v1/candidates/upload", files={"file": ("c.csv", CSV.encode(), "text/csv")},
                       data={"campaign_id": camp["id"]})
    assert r.json()["enrolled"] == 3
    return camp


# ---------------------------------------------------------------- static UI
async def test_dashboard_is_served_with_strict_csp(client: httpx.AsyncClient) -> None:
    r = await client.get("/", follow_redirects=False)
    assert r.status_code in (302, 307) and r.headers["location"] == "/ui/"
    page = await client.get("/ui/")
    assert page.status_code == 200 and '<script type="module" src="/ui/js/main.js">' in page.text
    csp = page.headers["Content-Security-Policy"]
    assert "script-src 'self'" in csp and "frame-ancestors 'none'" in csp and "unsafe-inline" not in csp
    for asset in ("/ui/js/main.js", "/ui/js/views/campaign-detail.js", "/ui/css/app.css", "/ui/candidates-template.csv"):
        assert (await client.get(asset)).status_code == 200, asset


async def test_csv_template_is_accepted_by_the_upload(api: httpx.AsyncClient) -> None:
    template = (await api.get("/ui/candidates-template.csv")).content
    r = await api.post("/api/v1/candidates/upload", files={"file": ("t.csv", template, "text/csv")})
    assert r.status_code == 200 and r.json()["errors"] == [] and r.json()["created"] == 2


async def test_public_config(client: httpx.AsyncClient) -> None:
    cfg = (await client.get("/api/v1/auth/config")).json()
    assert cfg["telephony_provider"] == "mock" and cfg["self_registration"] is True
    assert "secret" not in str(cfg).lower()


# ---------------------------------------------------------------- start calling
async def test_start_calling_requires_launch(api: httpx.AsyncClient, provider) -> None:
    camp = await setup_campaign(api)
    r = await api.post(f"/api/v1/campaigns/{camp['id']}/start-calls", json={})
    assert r.status_code == 422 and r.json()["code"] == "campaign_inactive"
    assert provider.requests == []


async def test_start_calling_whole_campaign(api: httpx.AsyncClient, provider) -> None:
    camp = await setup_campaign(api)
    await api.patch(f"/api/v1/campaigns/{camp['id']}", json={"status": "active"})

    r = await api.post(f"/api/v1/campaigns/{camp['id']}/start-calls", json={"limit": 25})
    assert r.status_code == 200, r.text
    res = r.json()
    assert sorted(s["name"] for s in res["started"]) == ["Asha Rao", "Bharat Jain"]
    assert [s["code"] for s in res["skipped"]] == ["no_consent"]  # Chitra: consent_calling = no
    assert len(provider.requests) == 2

    # Clicking again never re-dials anyone, and explains why nobody was called.
    again = (await api.post(f"/api/v1/campaigns/{camp['id']}/start-calls", json={})).json()
    assert again["started"] == [] and len(provider.requests) == 2
    assert again["not_callable"] == {"in_progress": 2}

    # Candidate list now shows consent + the live call for the dashboard.
    cands = (await api.get(f"/api/v1/campaigns/{camp['id']}/candidates")).json()["items"]
    by_name = {c["candidate"]["full_name"]: c for c in cands}
    assert by_name["Asha Rao"]["calling_consent"] is True and by_name["Chitra Das"]["calling_consent"] is False
    assert by_name["Asha Rao"]["last_call"]["conversation_state"] == "CALLING"
    assert by_name["Chitra Das"]["last_call"] is None

    calls = (await api.get(f"/api/v1/campaigns/{camp['id']}/calls")).json()
    assert calls["total"] == 2 and {c["candidate_name"] for c in calls["items"]} == {"Asha Rao", "Bharat Jain"}


async def test_start_calling_respects_batch_limit_and_single_candidate(api: httpx.AsyncClient, provider) -> None:
    camp = await setup_campaign(api)
    await api.patch(f"/api/v1/campaigns/{camp['id']}", json={"status": "active"})
    res = (await api.post(f"/api/v1/campaigns/{camp['id']}/start-calls", json={"limit": 1})).json()
    assert len(res["started"]) == 1 and res["remaining"] == 1

    cands = (await api.get(f"/api/v1/campaigns/{camp['id']}/candidates")).json()["items"]
    waiting = next(c for c in cands if c["status"] == "pending" and c["calling_consent"])
    one = (await api.post(f"/api/v1/campaigns/{camp['id']}/start-calls",
                          json={"candidate_ids": [waiting["candidate"]["id"]], "limit": 1})).json()
    assert len(one["started"]) == 1 and len(provider.requests) == 2, one

    unknown = str(uuid.uuid4())
    none = (await api.post(f"/api/v1/campaigns/{camp['id']}/start-calls", json={"candidate_ids": [unknown]})).json()
    assert none["started"] == [] and none["skipped"][0]["code"] == "not_eligible"


async def test_start_calling_outside_hours(api: httpx.AsyncClient, provider, monkeypatch) -> None:
    from app.services import calling_policy
    camp = await setup_campaign(api)
    await api.patch(f"/api/v1/campaigns/{camp['id']}", json={"status": "active"})
    monkeypatch.setattr(calling_policy, "is_within_calling_hours", lambda c, now=None: False)
    r = await api.post(f"/api/v1/campaigns/{camp['id']}/start-calls", json={})
    assert r.status_code == 422 and r.json()["code"] == "outside_calling_hours"
    assert provider.requests == []


async def test_viewer_cannot_start_calls(api: httpx.AsyncClient, provider) -> None:
    camp = await setup_campaign(api)
    email = f"v-{uuid.uuid4().hex[:6]}@example.com"
    await api.post("/api/v1/auth/users", json={"full_name": "V", "email": email, "password": "viewer-pass-123", "role": "viewer"})
    tok = (await api.post("/api/v1/auth/token", data={"username": email, "password": "viewer-pass-123"})).json()
    r = await api.post(f"/api/v1/campaigns/{camp['id']}/start-calls", json={},
                       headers={"Authorization": f"Bearer {tok['access_token']}"})
    assert r.status_code == 403


async def test_missing_public_url_does_not_use_up_attempts(api: httpx.AsyncClient, monkeypatch) -> None:
    """A server setup error must be reported up front, not burn a candidate's attempt."""
    from app.core.config import get_settings
    camp = await setup_campaign(api)
    await api.patch(f"/api/v1/campaigns/{camp['id']}", json={"status": "active"})
    monkeypatch.setattr(get_settings(), "public_base_url", None)
    monkeypatch.setattr(get_settings(), "telephony_provider", "exotel")
    p = MockTelephonyProvider()
    app.dependency_overrides[get_telephony_provider] = lambda: p
    try:
        r = await api.post(f"/api/v1/campaigns/{camp['id']}/start-calls", json={})
        assert r.status_code == 422 and r.json()["code"] == "not_configured"
        assert "PUBLIC_BASE_URL" in r.json()["detail"]
        cand = (await api.get(f"/api/v1/campaigns/{camp['id']}/candidates")).json()["items"][0]
        single = await api.post("/api/v1/calls/initiate", json={"campaign_id": camp["id"], "candidate_id": cand["candidate"]["id"]})
        assert single.status_code == 422 and single.json()["code"] == "not_configured"
        after = (await api.get(f"/api/v1/campaigns/{camp['id']}/candidates")).json()["items"]
        assert all(c["attempt_count"] == 0 and c["status"] == "pending" and c["last_call"] is None for c in after)
        assert p.requests == []
    finally:
        app.dependency_overrides.pop(get_telephony_provider, None)


async def test_wrong_public_url_blocks_calls_before_dialing(api: httpx.AsyncClient, monkeypatch) -> None:
    """PUBLIC_BASE_URL pointing somewhere else (e.g. a docs page) would make the phone ring
    with silence. It must be caught before anyone is dialed or any attempt is used."""
    from app.core.config import get_settings
    from app.telephony import provider_interface
    camp = await setup_campaign(api)
    await api.patch(f"/api/v1/campaigns/{camp['id']}", json={"status": "active"})
    monkeypatch.setattr(get_settings(), "telephony_provider", "exotel")
    monkeypatch.setattr(get_settings(), "public_base_url", "http://127.0.0.1:9")  # nothing listens here
    provider_interface._reachability_cache.clear()
    p = MockTelephonyProvider()
    app.dependency_overrides[get_telephony_provider] = lambda: p
    try:
        r = await api.post(f"/api/v1/campaigns/{camp['id']}/start-calls", json={})
        assert r.status_code == 422 and r.json()["code"] == "not_configured"
        assert "does not reach this HireVoice server" in r.json()["detail"]
        assert p.requests == []
        after = (await api.get(f"/api/v1/campaigns/{camp['id']}/candidates")).json()["items"]
        assert all(c["attempt_count"] == 0 for c in after)
    finally:
        app.dependency_overrides.pop(get_telephony_provider, None)


async def test_new_attempt_after_reset_dials_again(api: httpx.AsyncClient, provider, session_factory) -> None:
    """Regression: resetting a candidate's attempt counter must not make the next
    click return the OLD call (and report it as started) instead of dialing."""
    from sqlalchemy import update

    from app.models import CampaignCandidate
    camp = await setup_campaign(api)
    await api.patch(f"/api/v1/campaigns/{camp['id']}", json={"status": "active"})
    first = (await api.post(f"/api/v1/campaigns/{camp['id']}/start-calls", json={})).json()
    assert len(first["started"]) == 2 and len(provider.requests) == 2
    async with session_factory() as s:  # e.g. an admin resets candidates after a failed test run
        await s.execute(update(CampaignCandidate).where(CampaignCandidate.campaign_id == uuid.UUID(camp["id"]))
                        .values(status="pending", attempt_count=0, next_attempt_at=None))
        await s.commit()
    second = (await api.post(f"/api/v1/campaigns/{camp['id']}/start-calls", json={})).json()
    assert len(second["started"]) == 2 and len(provider.requests) == 4
    old_ids = {x["call_id"] for x in first["started"]}
    assert not old_ids & {x["call_id"] for x in second["started"]}


# ---------------------------------------------------------------- lists used by the UI
async def test_bookings_list_and_team(api: httpx.AsyncClient) -> None:
    camp = await setup_campaign(api)
    start = (datetime.now(UTC) + timedelta(days=1)).replace(microsecond=0)
    slots = (await api.post(f"/api/v1/campaigns/{camp['id']}/interview-slots", json={"slots": [
        {"start_time": start.isoformat(), "end_time": (start + timedelta(minutes=30)).isoformat(),
         "interviewer_name": "Priya"}]})).json()
    cand = (await api.get(f"/api/v1/campaigns/{camp['id']}/candidates")).json()["items"][0]["candidate"]
    await api.post("/api/v1/interviews/book", json={"candidate_id": cand["id"], "slot_id": slots[0]["id"]})
    bookings = (await api.get(f"/api/v1/campaigns/{camp['id']}/bookings")).json()
    assert len(bookings) == 1 and bookings[0]["candidate_name"] == cand["full_name"]
    assert bookings[0]["interviewer_name"] == "Priya" and bookings[0]["status"] == "confirmed"

    users = (await api.get("/api/v1/auth/users")).json()
    assert len(users) == 1 and users[0]["role"] == "admin" and users[0]["created_at"]

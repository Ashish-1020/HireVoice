"""Exotel webhooks (auth, idempotency, monotonic status) and call-failure recovery."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select

from app.core.security import call_url_token
from app.models import Call, CampaignCandidate, WebhookEvent
from app.models.enums import CallOutcome, CallStatus, CampaignCandidateStatus
from app.models.enums import ConversationState as S
from app.services import call_service
from tests.factories import create_call, create_campaign, create_candidate


@pytest.fixture
async def call(session_factory, org):
    async with session_factory() as s:
        campaign = await create_campaign(s, org.id)
        cand = await create_candidate(s, org.id, campaign_id=campaign.id)
        return await create_call(s, campaign, cand)


def url(call, token=None):
    return f"/api/v1/webhooks/exotel/events?call_id={call.id}&token={token or call_url_token(call.id, 'status')}"


async def test_rejects_invalid_token(client, call) -> None:
    r = await client.post(url(call, "forged"), json={"CallSid": call.provider_call_id, "Status": "completed"})
    assert r.status_code == 401
    r = await client.post("/api/v1/webhooks/exotel/events", json={"CallSid": "x"})
    assert r.status_code == 401


async def test_status_progression_and_duplicates(client, call, session_factory) -> None:
    sid = call.provider_call_id
    r = await client.post(url(call), json={"CallSid": sid, "EventType": "ringing", "Status": "ringing"})
    assert r.json() == {"status": "processed"}
    r = await client.post(url(call), json={"CallSid": sid, "EventType": "answered", "Status": "in-progress"})
    assert r.json() == {"status": "processed"}
    # Exotel retry of the same event: ignored.
    r = await client.post(url(call), json={"CallSid": sid, "EventType": "answered", "Status": "in-progress"})
    assert r.json() == {"status": "duplicate"}
    # A late "ringing" must not move status backwards (different idempotency key, so processed).
    await client.post(url(call), json={"CallSid": sid, "EventType": "ringing", "Status": "queued"})
    async with session_factory() as s:
        c = await s.get(Call, call.id)
        assert c.status == CallStatus.IN_PROGRESS and c.answered_at is not None
        n = (await s.execute(select(func.count()).select_from(WebhookEvent).where(WebhookEvent.call_id == call.id))).scalar_one()
        assert n == 3


async def test_form_encoded_terminal_no_answer_finalizes(client, call, session_factory) -> None:
    files = {"CallSid": (None, call.provider_call_id), "EventType": (None, "terminal"), "Status": (None, "no-answer")}
    r = await client.post(url(call), files=files)  # multipart, Exotel's default content type
    assert r.json() == {"status": "processed"}
    async with session_factory() as s:
        c = await s.get(Call, call.id)
        assert c.status == CallStatus.NO_ANSWER and c.conversation_state == S.FAILED
        assert c.outcome == CallOutcome.NO_ANSWER and c.ended_at is not None
        cc = await s.get(CampaignCandidate, c.campaign_candidate_id)
        assert cc.status == CampaignCandidateStatus.PENDING and cc.next_attempt_at is not None


async def test_terminal_after_live_conversation_left_to_bridge(client, call, session_factory) -> None:
    async with session_factory() as s:
        await call_service.mark_call_connected(s, call.id)
    await client.post(url(call), json={"CallSid": call.provider_call_id, "EventType": "terminal",
                                       "Status": "completed", "ConversationDuration": "95",
                                       "RecordingUrl": "https://rec.example/1.mp3"})
    async with session_factory() as s:
        c = await s.get(Call, call.id)
        assert c.status == CallStatus.COMPLETED and c.duration_seconds == 95
        assert c.outcome is None  # the media bridge finalizes live calls
        assert c.recording_url is None  # no recording consent -> URL not stored


async def test_unknown_call_is_ignored(client, call) -> None:
    import uuid
    other = uuid.uuid4()
    r = await client.post(f"/api/v1/webhooks/exotel/events?call_id={other}&token={call_url_token(other, 'status')}",
                          json={"CallSid": "nope", "Status": "completed"})
    assert r.json() == {"status": "ignored"}


async def test_disconnect_recovery_keeps_answers(session_factory, call) -> None:
    from app.agents.campaign_context import load_call_context
    from app.agents.tools import RecruiterToolkit
    async with session_factory() as s:
        await call_service.mark_call_connected(s, call.id)
        ctx = await load_call_context(s, call.id)
    tk = RecruiterToolkit(session_factory, ctx)
    await tk.dispatch("confirm_identity_and_consent", {"is_correct_person": True, "agreed_to_continue": True})
    await tk.dispatch("save_screening_answer", {"question_key": "experience_years", "answer": "3",
                                                "confidence": "confirmed", "normalized_value": 3})
    async with session_factory() as s:
        c = await call_service.finalize_incomplete_call(s, call.id, "exotel disconnected")
        assert c.conversation_state == S.FAILED and c.outcome == CallOutcome.INCOMPLETE
        assert "SCREENING" in c.failure_reason
        assert c.state_context["last_live_state"] == "SCREENING"
        # finalize + complete are idempotent
        again = await call_service.finalize_incomplete_call(s, call.id, "again")
        assert again.outcome == CallOutcome.INCOMPLETE
        done = await call_service.complete_call(s, call.id, CallOutcome.SCREENING_COMPLETED, "late")
        assert done.outcome == CallOutcome.INCOMPLETE

    # A new call resumes: the answered question is marked as such.
    async with session_factory() as s:
        from app.models import Campaign, Candidate
        campaign = await s.get(Campaign, call.campaign_id)
        cand = await s.get(Candidate, call.candidate_id)
        cc = await s.get(CampaignCandidate, call.campaign_candidate_id)
        cc.next_attempt_at = None
        await s.commit()
        call2 = await create_call(s, campaign, cand)
        ctx2 = await load_call_context(s, call2.id)
        assert ctx2.answered_question_keys == {"experience_years"} and ctx2.is_resumed


async def test_stale_call_recovery(session_factory, call) -> None:
    async with session_factory() as s:
        await call_service.mark_call_connected(s, call.id)
    async with session_factory() as s:
        assert await call_service.recover_stale_calls(s) == []
        future = datetime.now(UTC) + timedelta(hours=2)
        assert await call_service.recover_stale_calls(s, now=future) == [call.id]
        c = await s.get(Call, call.id)
        assert c.outcome == CallOutcome.INCOMPLETE and c.conversation_state == S.FAILED


async def test_retention_purge(session_factory, call) -> None:
    from app.models import Organization
    from app.workers.maintenance import purge_expired_data
    async with session_factory() as s:
        await call_service.append_transcript(s, call.id, 1, __import__("app.models.enums", fromlist=["Speaker"]).Speaker.AGENT, "hello")
        org = await s.get(Organization, call.organization_id)
        org.data_retention_days = 0
        await s.commit()
    async with session_factory() as s:
        purged = await purge_expired_data(s, now=datetime.now(UTC) + timedelta(seconds=5))
        assert purged >= 1

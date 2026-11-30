"""Agent tools: validation, state gating, persistence, no false success."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.agents.campaign_context import load_call_context
from app.agents.prompts import build_instructions
from app.agents.tools import TOOL_SPECS, RecruiterToolkit
from app.models import Call, CampaignCandidate, Candidate, InterviewBooking, ScreeningAnswer
from app.models.enums import (
    AnswerConfidence,
    CallOutcome,
    CampaignCandidateStatus,
    ConsentType,
)
from app.models.enums import (
    ConversationState as S,
)
from app.services import call_service
from app.services.consent_service import has_consent
from tests.factories import create_call, create_campaign, create_candidate, create_slots


@pytest.fixture
async def setup(session_factory, org):
    async with session_factory() as s:
        campaign = await create_campaign(s, org.id)
        cand = await create_candidate(s, org.id, campaign_id=campaign.id)
        slots = await create_slots(s, campaign.id, 3)
        call = await create_call(s, campaign, cand)
        await call_service.mark_call_connected(s, call.id)
        ctx = await load_call_context(s, call.id)
    return {"campaign": campaign, "candidate": cand, "slots": slots, "call": call,
            "tk": RecruiterToolkit(session_factory, ctx), "sf": session_factory}


async def state_of(sf, call_id) -> S:
    async with sf() as s:
        return (await s.get(Call, call_id)).conversation_state


def test_tool_specs_are_valid_function_schemas() -> None:
    names = {t["name"] for t in TOOL_SPECS}
    assert names == {"get_candidate_details", "get_campaign_details", "confirm_identity_and_consent",
                     "save_screening_answer", "get_available_interview_slots", "book_interview",
                     "request_callback", "mark_candidate_opt_out", "complete_call"}
    for t in TOOL_SPECS:
        assert t["type"] == "function" and t["parameters"]["type"] == "object"
        assert "$ref" not in str(t) and "$defs" not in str(t)


async def test_prompt_contains_campaign_facts_and_rules(setup) -> None:
    text = build_instructions(setup["tk"].ctx)
    assert "AI recruitment assistant" in text and "Acme Payments" in text
    assert "INR 12-18 LPA" in text and "experience_years" in text
    assert "NEVER say something was saved" in text


async def test_read_tools(setup) -> None:
    tk = setup["tk"]
    cand = await tk.dispatch("get_candidate_details", {})
    assert cand["success"] and cand["candidate"]["name"] == "Ravi Kumar"
    assert "phone" not in str(cand)  # data minimisation
    camp = await tk.dispatch("get_campaign_details", {})
    assert camp["campaign"]["compensation"] == "INR 12-18 LPA depending on experience"


async def test_screening_blocked_before_consent(setup) -> None:
    r = await setup["tk"].dispatch("save_screening_answer",
                                   {"question_key": "experience_years", "answer": "4", "confidence": "confirmed"})
    assert r["success"] is False and r["code"] == "consent_required"
    r = await setup["tk"].dispatch("get_available_interview_slots", {})
    assert r["success"] is False


async def test_invalid_arguments_rejected(setup) -> None:
    tk = setup["tk"]
    r = await tk.dispatch("confirm_identity_and_consent", {"is_correct_person": "maybe"})
    assert r["success"] is False and "invalid arguments" in r["error"]
    r = await tk.dispatch("book_interview", {"slot_id": "not-a-uuid"})
    assert r["success"] is False
    r = await tk.dispatch("drop_database", {})
    assert r["success"] is False
    r = await tk.dispatch("save_screening_answer", '{"bad json')
    assert r["success"] is False


async def test_full_tool_flow_with_booking(setup) -> None:
    tk, sf, call = setup["tk"], setup["sf"], setup["call"]
    r = await tk.dispatch("confirm_identity_and_consent", {"is_correct_person": True, "agreed_to_continue": True})
    assert r["success"] and r["state"] == "JOB_EXPLANATION"
    assert "experience_years" in r["next_step"]

    r = await tk.dispatch("save_screening_answer", {"question_key": "experience_years", "answer": "about four years",
                                                    "confidence": "confirmed", "normalized_value": "4"})
    assert r["success"] and r["state"] == "SCREENING" and r["remaining_questions"] == ["notice_period", "relocation"]

    # Slots refused while required questions remain.
    r = await tk.dispatch("get_available_interview_slots", {})
    assert r["success"] is False and r["code"] == "screening_incomplete"

    # Correcting an answer updates it (upsert), not duplicates.
    r = await tk.dispatch("save_screening_answer", {"question_key": "experience_years", "answer": "five years",
                                                    "confidence": "confirmed", "normalized_value": 5})
    assert r["success"]
    r = await tk.dispatch("save_screening_answer", {"question_key": "notice_period", "answer": "joined 2019 maybe",
                                                    "confidence": "inferred"})
    r = await tk.dispatch("save_screening_answer", {"question_key": "relocation", "answer": "prefers not to say",
                                                    "confidence": "unanswered"})
    assert r["state"] == "AVAILABILITY_COLLECTION"

    async with sf() as s:
        answers = (await s.execute(select(ScreeningAnswer).where(ScreeningAnswer.call_id == call.id))).scalars().all()
    by_conf = {a.confidence for a in answers}
    assert len(answers) == 3 and by_conf == {AnswerConfidence.CONFIRMED, AnswerConfidence.INFERRED,
                                             AnswerConfidence.UNANSWERED}
    assert next(a for a in answers if a.answer_text == "five years").normalized_value == 5.0

    # Booking requires slots to have been offered.
    r = await tk.dispatch("book_interview", {"slot_id": str(setup["slots"][0].id), "candidate_confirmed": True})
    assert r["success"] is False and r["code"] == "slots_not_offered"

    r = await tk.dispatch("get_available_interview_slots", {})
    assert r["success"] and len(r["slots"]) == 3
    assert await state_of(sf, call.id) == S.SLOT_SELECTION

    # interview_booked can't be claimed before booking actually succeeded.
    r = await tk.dispatch("complete_call", {"outcome": "interview_booked", "summary": "Booked an interview."})
    assert r["success"] is False and r["code"] == "outcome_mismatch"
    assert tk.hangup_requested is False

    slot_id =(await tk.dispatch("get_available_interview_slots", {}))["slots"][1]["slot_id"]
    r = await tk.dispatch("book_interview", {"slot_id": slot_id, "candidate_confirmed": True})
    assert r["success"] and r["state"] == "BOOKING_CONFIRMATION"
    # Repeating the same booking is idempotent.
    assert (await tk.dispatch("book_interview", {"slot_id": slot_id, "candidate_confirmed": True}))["success"]

    r = await tk.dispatch("complete_call", {"outcome": "interview_booked",
                                            "summary": "Candidate has 5 years Python; interview booked."})
    assert r["success"] and tk.hangup_requested
    async with sf() as s:
        c = await s.get(Call, call.id)
        assert c.conversation_state == S.COMPLETED and c.outcome == CallOutcome.INTERVIEW_BOOKED
        assert c.structured_summary["interview_booking"]["slot_id"] == slot_id
        assert [x["question_key"] for x in c.structured_summary["inferred_answers"]] == ["notice_period"]
        assert "HireVoice does not make hiring decisions" in c.structured_summary["note"]
        cc = await s.get(CampaignCandidate, c.campaign_candidate_id)
        assert cc.status == CampaignCandidateStatus.COMPLETED
        assert len((await s.execute(select(InterviewBooking).where(
            InterviewBooking.candidate_id == setup["candidate"].id))).scalars().all()) == 1

    # Once closed, further mutations are refused.
    r = await tk.dispatch("save_screening_answer", {"question_key": "relocation", "answer": "yes",
                                                    "confidence": "confirmed"})
    assert r["success"] is False and r["code"] == "call_closed"


async def test_wrong_person_ends_call(setup) -> None:
    tk, sf = setup["tk"], setup["sf"]
    r = await tk.dispatch("confirm_identity_and_consent", {"is_correct_person": False, "agreed_to_continue": False})
    assert r["success"] and tk.hangup_requested
    async with sf() as s:
        c = await s.get(Call, setup["call"].id)
        assert c.outcome == CallOutcome.WRONG_NUMBER and c.conversation_state == S.COMPLETED


async def test_busy_candidate_callback(setup) -> None:
    tk, sf = setup["tk"], setup["sf"]
    r = await tk.dispatch("confirm_identity_and_consent", {"is_correct_person": True, "agreed_to_continue": False})
    assert r["success"] and r["state"] == "CONSENT_CONFIRMATION" and "request_callback" in r["next_step"]

    past = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    assert (await tk.dispatch("request_callback", {"requested_time": past}))["success"] is False
    far = (datetime.now(UTC) + timedelta(days=60)).isoformat()
    assert (await tk.dispatch("request_callback", {"requested_time": far}))["success"] is False

    when = (datetime.now(UTC) + timedelta(days=1)).replace(microsecond=0)
    r = await tk.dispatch("request_callback", {"requested_time": when.isoformat()})
    assert r["success"] and r["state"] == "CALLBACK_REQUESTED"
    r = await tk.dispatch("complete_call", {"outcome": "callback_requested", "summary": "Busy; callback tomorrow."})
    assert r["success"]
    async with sf() as s:
        c = await s.get(Call, setup["call"].id)
        cc = await s.get(CampaignCandidate, c.campaign_candidate_id)
        assert c.conversation_state == S.CALLBACK_REQUESTED and c.outcome == CallOutcome.CALLBACK_REQUESTED
        assert cc.status == CampaignCandidateStatus.CALLBACK_REQUESTED and cc.callback_time == when


async def test_callback_outside_calling_hours_rejected(setup, monkeypatch) -> None:
    from datetime import time

    from app.core.config import get_settings
    monkeypatch.setattr(get_settings(), "calling_hours_start", time(9, 0))
    monkeypatch.setattr(get_settings(), "calling_hours_end", time(20, 0))
    tk = setup["tk"]
    await tk.dispatch("confirm_identity_and_consent", {"is_correct_person": True, "agreed_to_continue": False})
    tomorrow_3am_ist = (datetime.now(UTC) + timedelta(days=1)).replace(hour=21, minute=30)  # 03:00 IST
    r = await tk.dispatch("request_callback", {"requested_time": tomorrow_3am_ist.isoformat()})
    assert r["success"] is False and r["code"] == "outside_calling_hours"


async def test_opt_out(setup) -> None:
    tk, sf = setup["tk"], setup["sf"]
    await tk.dispatch("confirm_identity_and_consent", {"is_correct_person": True, "agreed_to_continue": True})
    r = await tk.dispatch("mark_candidate_opt_out", {"reason": "not looking"})
    assert r["success"] and r["state"] == "OPTED_OUT"
    assert (await tk.dispatch("complete_call", {"outcome": "opted_out", "summary": "Asked not to be called."}))["success"]
    async with sf() as s:
        cand = await s.get(Candidate, setup["candidate"].id)
        assert cand.opted_out and not await has_consent(s, cand.id, ConsentType.CALLING)
        cc = (await s.execute(select(CampaignCandidate).where(CampaignCandidate.candidate_id == cand.id))).scalar_one()
        assert cc.status == CampaignCandidateStatus.OPTED_OUT

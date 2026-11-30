"""Screening-round quality: HR qualifying rules gate interviews, the AI can't upgrade
what the candidate said, bookings need a clear confirmation, slot preferences are
respected, and every per-turn prompt carries the campaign's names."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app.agents.campaign_context import load_call_context
from app.agents.prompts import build_instructions, for_turn, greeting_instruction
from app.agents.tools import RecruiterToolkit
from app.models import Call, ScreeningQuestion
from app.models.enums import AnswerType, Speaker
from app.schemas.campaign import ScreeningQuestionIn
from app.services import call_service
from app.services.screening_rules import validate_rule
from app.voice.realtime_client import build_session_config
from tests.factories import create_call, create_campaign, create_candidate


async def _setup(sf, org, *, rules: dict[str, dict] | None = None, gate: bool = True, slot_hours=(4, 9)):
    """Campaign with 3 questions (+ optional rules), slots at given UTC hours tomorrow."""
    from app.models import InterviewSlot
    async with sf() as s:
        camp = await create_campaign(s, org.id, company_name="Koi", job_title="Android Engineer Intern",
                                     required_skills=["Kotlin", "Jetpack Compose"], book_only_if_qualified=gate)
        qs = (await s.execute(__import__("sqlalchemy").select(ScreeningQuestion)
                              .where(ScreeningQuestion.campaign_id == camp.id))).scalars().all()
        for q in qs:
            if rules and q.question_key in rules:
                q.qualifying_rule = rules[q.question_key]
        base = (datetime.now(UTC) + timedelta(days=1)).replace(minute=0, second=0, microsecond=0)
        for h in slot_hours:  # 04:00 UTC = 09:30 IST, 09:00 UTC = 14:30 IST
            st = base.replace(hour=h)
            s.add(InterviewSlot(campaign_id=camp.id, start_time=st, end_time=st + timedelta(minutes=45),
                                interviewer_name="Aditya"))
        cand = await create_candidate(s, org.id, campaign_id=camp.id, full_name="Ashish Yadav")
        call = await create_call(s, camp, cand)
        await call_service.mark_call_connected(s, call.id)
        ctx = await load_call_context(s, call.id)
    tk = RecruiterToolkit(sf, ctx)
    await tk.dispatch("confirm_identity_and_consent", {"is_correct_person": True, "agreed_to_continue": True})
    return tk, call


async def _say(sf, call, text: str) -> None:
    async with sf() as s:
        seq = await call_service.next_transcript_sequence(s, call.id)
        await call_service.append_transcript(s, call.id, seq, Speaker.CANDIDATE, text)


async def _answer_all(tk, exp="0", notice="none", reloc="yes"):
    for key, ans in (("experience_years", exp), ("notice_period", notice), ("relocation", reloc)):
        r = await tk.dispatch("save_screening_answer", {"question_key": key, "answer": ans, "confidence": "confirmed"})
        assert r["success"], r


# ---------------------------------------------------------------- qualification gate
async def test_unqualified_candidate_is_not_offered_slots(session_factory, org) -> None:
    tk, call = await _setup(session_factory, org, rules={"notice_period": {"must_mention": ["jetpack compose|compose"]}})
    await _say(session_factory, call, "I am comfortable with Kotlin and Java")
    await _answer_all(tk, notice="I am comfortable with Kotlin and Java")
    r = await tk.dispatch("get_available_interview_slots", {})
    assert r["success"] is False and r["code"] == "not_shortlisted" and "slots" not in r
    assert "Never say they were rejected" in r["next_step"]
    # Booking is blocked too, even with a valid slot id.
    async with session_factory() as s:
        from sqlalchemy import select

        from app.models import InterviewSlot
        slot = (await s.execute(select(InterviewSlot).where(InterviewSlot.campaign_id == tk.ctx.campaign_id))).scalars().first()
    b = await tk.dispatch("book_interview", {"slot_id": str(slot.id), "candidate_confirmed": True})
    assert b["success"] is False
    done = await tk.dispatch("complete_call", {"outcome": "screening_completed", "summary": "Screened; Java not Compose."})
    assert done["success"]
    async with session_factory() as s:
        c = await s.get(Call, call.id)
        q = c.structured_summary["qualification"]
        assert q["qualified"] is False and "jetpack compose" in q["results"][0]["reason"]


async def test_ai_cannot_upgrade_what_candidate_said(session_factory, org) -> None:
    """The exact failure from the real call: candidate said 'Kotlin and Java', the AI saved
    'Kotlin and Jetpack Compose'. The transcript cross-check catches it."""
    tk, call = await _setup(session_factory, org, rules={"notice_period": {"must_mention": ["kotlin", "jetpack compose|compose"]}})
    await _say(session_factory, call, "I am comfortable with Kotlin and Java.")
    await _answer_all(tk, notice="I'm comfortable with Kotlin and Jetpack Compose")  # model's paraphrase
    r = await tk.dispatch("get_available_interview_slots", {})
    assert r["code"] == "not_shortlisted"
    async with session_factory() as s:
        c = await s.get(Call, call.id)
        reason = c.state_context["qualification"]["results"][0]["reason"]
    assert "not heard in the candidate's own words" in reason


async def test_qualified_candidate_gets_slots_and_preference_is_respected(session_factory, org) -> None:
    tk, call = await _setup(session_factory, org, rules={
        "experience_years": {"min": 0}, "relocation": {"equals": True},
        "notice_period": {"must_mention": ["kotlin", "compose"]}})
    await _say(session_factory, call, "Yes. I use Kotlin and Jetpack Compose daily.")
    await _answer_all(tk, notice="Kotlin and Jetpack Compose daily")
    all_slots = await tk.dispatch("get_available_interview_slots", {})
    assert all_slots["success"] and len(all_slots["slots"]) == 2
    after_two = await tk.dispatch("get_available_interview_slots", {"earliest_time": "14:00"})
    assert len(after_two["slots"]) == 1 and "2:30 PM" in after_two["slots"][0]["when"]
    # No clear yes -> no booking.
    r = await tk.dispatch("book_interview", {"slot_id": after_two["slots"][0]["slot_id"], "candidate_confirmed": False})
    assert r["success"] is False and r["code"] == "confirmation_required"
    r = await tk.dispatch("book_interview", {"slot_id": after_two["slots"][0]["slot_id"], "candidate_confirmed": True})
    assert r["success"]


async def test_gate_can_be_switched_off(session_factory, org) -> None:
    tk, call = await _setup(session_factory, org, gate=False, rules={"experience_years": {"min": 5}})
    await _answer_all(tk, exp="0")
    assert (await tk.dispatch("get_available_interview_slots", {}))["success"]


@pytest.mark.parametrize("answer_type,rule,error", [
    (AnswerType.NUMBER, {"equals": True}, "don't apply"),
    (AnswerType.NUMBER, {"min": 5, "max": 1}, "min is greater"),
    (AnswerType.CHOICE, {"one_of": ["Expert"]}, "not among"),
    (AnswerType.TEXT, {"must_mention": ["x"], "match": "some"}, "match must be"),
])
def test_rule_validation(answer_type, rule, error) -> None:
    with pytest.raises(ValueError, match=error):
        validate_rule(answer_type, rule, ["Beginner", "Advanced"])


def test_question_schema_validates_rule() -> None:
    q = ScreeningQuestionIn(question_key="skills", question_text="Which skills?",
                            qualifying_rule={"must_mention": [" kotlin ", ""]})
    assert q.qualifying_rule == {"must_mention": ["kotlin"], "match": "all"}


# ---------------------------------------------------------------- prompts / transcription
async def test_every_turn_prompt_names_agent_company_and_candidate(session_factory, org) -> None:
    tk, _ = await _setup(session_factory, org)
    ctx = tk.ctx
    greet = for_turn(ctx, greeting_instruction(ctx))
    for text in (greet, for_turn(ctx, "ask if still there")):
        assert "Asha" in text and "Koi" in text and "Ashish" in text  # full campaign context kept
    assert "Hi, this is Asha" in greeting_instruction(ctx) and "Jordan" not in greet
    full = build_instructions(ctx)
    assert "CANDIDATE'S OWN WORDS" in full and "clear yes" in full and "not_shortlisted" in full


async def test_transcription_language_and_vocabulary(session_factory, org) -> None:
    tk, _ = await _setup(session_factory, org)
    cfg = build_session_config(instructions="x", voice="marin", tools=[], language=tk.ctx.language,
                               vocabulary=tk.ctx.transcription_vocabulary())
    tr = cfg["audio"]["input"]["transcription"]
    assert tr["language"] == "en" and "Jetpack Compose" in tr["prompt"] and "Koi" in tr["prompt"]


async def test_edit_question_rule_via_api(api) -> None:
    camp = (await api.post("/api/v1/campaigns", json={
        "name": "Koi", "company_name": "Koi", "company_introduction": "Dating app.", "job_title": "Android Intern",
        "job_description": "Compose.", "screening_questions": [
            {"question_key": "skills", "question_text": "Which Android skills do you have?"},
            {"question_key": "years", "question_text": "Years of experience?", "answer_type": "number"}]})).json()
    assert camp["book_only_if_qualified"] is True
    qid = camp["screening_questions"][0]["id"]
    r = await api.patch(f"/api/v1/campaigns/{camp['id']}/screening-questions/{qid}",
                        json={"qualifying_rule": {"must_mention": ["kotlin", "compose"]}})
    assert r.status_code == 200 and r.json()["qualifying_rule"]["must_mention"] == ["kotlin", "compose"]
    bad = await api.patch(f"/api/v1/campaigns/{camp['id']}/screening-questions/{camp['screening_questions'][1]['id']}",
                          json={"qualifying_rule": {"must_mention": ["x"]}})
    assert bad.status_code == 409 and bad.json()["code"] == "invalid_rule"
    off = await api.patch(f"/api/v1/campaigns/{camp['id']}", json={"book_only_if_qualified": False})
    assert off.json()["book_only_if_qualified"] is False

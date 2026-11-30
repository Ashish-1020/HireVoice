"""Agent tools.

Two layers:

1. Backend operations with the signatures from the spec (``get_candidate_details``,
   ``save_screening_answer`` ... ``complete_call``). They take explicit IDs.
2. ``RecruiterToolkit``: the LLM-facing wrapper for ONE call. IDs are bound
   from the call context, so the model can never read or modify another
   candidate. Every tool validates its arguments, checks the conversation
   state, performs the backend change, and only then reports
   ``success: true``. Failures come back as ``success: false`` with a
   ``next_step`` hint; tools never raise into the voice pipeline.

``TOOL_SPECS`` is provider-neutral JSON Schema, used both by the OpenAI
Realtime bridge (Exotel calls) and the LiveKit agent (local simulation).
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field, ValidationError, field_validator
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agents.campaign_context import CallContext
from app.agents.state_machine import LIVE_STATES, TERMINAL_STATES
from app.core.errors import DomainError, InvalidStateTransition, NotFoundError, PolicyViolation
from app.core.logging import get_logger
from app.core.metrics import TOOL_CALLS
from app.models import (
    Call,
    CampaignCandidate,
    Candidate,
    InterviewSlot,
    ScreeningAnswer,
    ScreeningQuestion,
)
from app.models.enums import (
    AnswerConfidence,
    AnswerType,
    CallbackStatus,
    CallOutcome,
    CampaignCandidateStatus,
    ConsentSource,
    ConsentStatus,
    ConsentType,
)
from app.models.enums import (
    ConversationState as S,
)
from app.services import call_service, interview_service, notification_service
from app.services.calling_policy import is_within_calling_hours
from app.services.consent_service import record_consent
from app.services.screening_rules import evaluate_candidate

log = get_logger(__name__)


# =========================================================================== backend operations
async def get_candidate_details(session: AsyncSession, candidate_id: uuid.UUID) -> dict[str, Any]:
    c = await session.get(Candidate, candidate_id)
    if c is None or c.anonymized_at:
        raise NotFoundError("candidate not found")
    # Data minimisation: no phone/email to the model.
    return {
        "name": c.full_name,
        "current_location": c.current_location,
        "current_company": c.current_company,
        "total_experience_years": float(c.total_experience_years) if c.total_experience_years is not None else None,
        "skills": c.skills,
    }


async def get_campaign_details(session: AsyncSession, campaign_id: uuid.UUID,
                               candidate_id: uuid.UUID | None = None) -> dict[str, Any]:
    from app.models import Campaign

    campaign = await session.get(Campaign, campaign_id)
    if campaign is None:
        raise NotFoundError("campaign not found")
    questions = (
        await session.execute(
            select(ScreeningQuestion)
            .where(ScreeningQuestion.campaign_id == campaign_id, ScreeningQuestion.is_active.is_(True))
            .order_by(ScreeningQuestion.position)
        )
    ).scalars().all()
    answered: set[uuid.UUID] = set()
    if candidate_id:
        answered = set(
            (await session.execute(
                select(ScreeningAnswer.question_id).where(ScreeningAnswer.campaign_id == campaign_id,
                                                          ScreeningAnswer.candidate_id == candidate_id)
            )).scalars()
        )
    return {
        "company_name": campaign.company_name,
        "company_introduction": campaign.company_introduction,
        "job_title": campaign.job_title,
        "job_description": campaign.job_description,
        "job_location": campaign.job_location,
        "compensation": campaign.compensation_info,
        "required_skills": campaign.required_skills,
        "eligibility_requirements": campaign.eligibility_requirements,
        "screening_questions": [
            {"question_key": q.question_key, "question": q.question_text, "answer_type": q.answer_type.value,
             "choices": q.choices, "required": q.is_required, "already_answered": q.id in answered}
            for q in questions
        ],
    }


def _normalize(answer_type: AnswerType, choices: list[str] | None, value: Any) -> tuple[Any, str | None]:
    """Returns (normalized_value, warning)."""
    if value is None or value == "":
        return None, None
    try:
        if answer_type == AnswerType.NUMBER:
            return float(value), None
        if answer_type == AnswerType.BOOLEAN:
            if isinstance(value, bool):
                return value, None
            v = str(value).strip().lower()
            if v in {"yes", "true", "y", "1"}:
                return True, None
            if v in {"no", "false", "n", "0"}:
                return False, None
            return None, "normalized_value must be yes/no for this question"
        if answer_type == AnswerType.CHOICE and choices:
            match = next((c for c in choices if c.lower() == str(value).strip().lower()), None)
            if match is None:
                return None, f"normalized_value must be one of {choices}"
            return match, None
        if answer_type == AnswerType.DATE:
            return date.fromisoformat(str(value)).isoformat(), None
    except (TypeError, ValueError):
        return None, f"normalized_value is not a valid {answer_type.value}"
    return str(value), None


async def save_screening_answer(
    session: AsyncSession, candidate_id: uuid.UUID, question_id: uuid.UUID, answer: str | None, *,
    campaign_id: uuid.UUID, confidence: AnswerConfidence, normalized_value: Any = None,
    call_id: uuid.UUID | None = None,
) -> str | None:
    """Upsert the latest answer. Returns a validation warning, if any."""
    q = await session.get(ScreeningQuestion, question_id)
    if q is None or q.campaign_id != campaign_id:
        raise NotFoundError("question not found for this campaign")
    norm, warning = _normalize(q.answer_type, q.choices, normalized_value)
    if confidence == AnswerConfidence.UNANSWERED:
        norm = None
    values = dict(campaign_id=campaign_id, candidate_id=candidate_id, question_id=question_id, call_id=call_id,
                  answer_text=(answer or "").strip() or None, normalized_value=norm, confidence=confidence)
    stmt = pg_insert(ScreeningAnswer).values(id=uuid.uuid4(), **values)
    stmt = stmt.on_conflict_do_update(
        constraint="uq_screening_answers_campaign_id_candidate_id_question_id",
        set_={k: stmt.excluded[k] for k in ("call_id", "answer_text", "normalized_value", "confidence")}
        | {"updated_at": datetime.now(UTC)},
    )
    await session.execute(stmt)
    return warning


async def request_callback(
    session: AsyncSession, candidate_id: uuid.UUID, requested_time: datetime, *, campaign_id: uuid.UUID
) -> None:
    cc = (
        await session.execute(
            select(CampaignCandidate)
            .where(CampaignCandidate.campaign_id == campaign_id, CampaignCandidate.candidate_id == candidate_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if cc is None:
        raise NotFoundError("candidate is not enrolled in this campaign")
    cc.status = CampaignCandidateStatus.CALLBACK_REQUESTED
    cc.callback_requested_at = datetime.now(UTC)
    cc.callback_time = requested_time
    cc.callback_status = CallbackStatus.PENDING
    cc.next_attempt_at = requested_time


async def mark_candidate_opt_out(
    session: AsyncSession, candidate_id: uuid.UUID, *, call_id: uuid.UUID | None = None, reason: str | None = None
) -> None:
    c = await session.get(Candidate, candidate_id, with_for_update=True)
    if c is None:
        raise NotFoundError("candidate not found")
    c.opted_out = True
    c.opted_out_at = c.opted_out_at or datetime.now(UTC)
    record_consent(session, candidate_id, ConsentType.CALLING, ConsentStatus.REVOKED, ConsentSource.VERBAL_ON_CALL,
                   evidence=f"call:{call_id}" + (f" reason:{reason[:200]}" if reason else ""))
    links = (await session.execute(
        select(CampaignCandidate).where(CampaignCandidate.candidate_id == candidate_id))).scalars().all()
    for cc in links:  # stop every campaign for this candidate, not just this one
        cc.status = CampaignCandidateStatus.OPTED_OUT
        cc.next_attempt_at = None


async def complete_call(session: AsyncSession, call_id: uuid.UUID, outcome: CallOutcome, summary: str) -> Call:
    return await call_service.complete_call(session, call_id, outcome, summary)


# =========================================================================== LLM-facing schemas
class _Args(BaseModel):
    model_config = {"extra": "forbid"}


class NoArgs(_Args):
    pass


class ConfirmArgs(_Args):
    is_correct_person: bool
    agreed_to_continue: bool


class SaveAnswerArgs(_Args):
    question_key: str = Field(min_length=1, max_length=100)
    answer: str = Field(max_length=2000, description="The candidate's answer in their own words (short).")
    confidence: AnswerConfidence
    normalized_value: str | float | bool | None = None


_HHMM = r"^([01]\d|2[0-3]):[0-5]\d$"


class SlotsArgs(_Args):
    start_date: date | None = None
    end_date: date | None = None
    earliest_time: str | None = Field(default=None, pattern=_HHMM,
                                      description="Candidate's earliest time of day, 24h HH:MM (e.g. 'after 2 pm' -> 14:00)")
    latest_time: str | None = Field(default=None, pattern=_HHMM, description="Candidate's latest time of day, 24h HH:MM")


class BookArgs(_Args):
    slot_id: uuid.UUID
    candidate_confirmed: bool = Field(
        description="true ONLY if you repeated this exact day and time and the candidate clearly said yes")


class CallbackArgs(_Args):
    requested_time: datetime
    note: str | None = Field(default=None, max_length=500)


class OptOutArgs(_Args):
    reason: str | None = Field(default=None, max_length=500)


AgentOutcome = Literal["interview_booked", "screening_completed", "callback_requested", "not_interested",
                       "opted_out", "wrong_number", "incomplete"]


class CompleteArgs(_Args):
    outcome: AgentOutcome
    summary: str = Field(min_length=10, max_length=2000)

    @field_validator("summary")
    @classmethod
    def _strip(cls, v: str) -> str:
        return v.strip()


def _inline_refs(node: Any, defs: dict[str, Any]) -> Any:
    """Realtime function schemas should be self-contained: replace $ref with the definition."""
    if isinstance(node, dict):
        if "$ref" in node:
            target = defs[node["$ref"].split("/")[-1]]
            return _inline_refs({k: v for k, v in target.items() if k != "title"}, defs)
        return {k: _inline_refs(v, defs) for k, v in node.items() if k != "title"}
    if isinstance(node, list):
        return [_inline_refs(v, defs) for v in node]
    return node


def _schema(name: str, description: str, model: type[BaseModel]) -> dict[str, Any]:
    raw = model.model_json_schema()
    defs = raw.pop("$defs", {})
    params = _inline_refs(raw, defs)
    params.setdefault("properties", {})
    params["additionalProperties"] = False
    return {"type": "function", "name": name, "description": description, "parameters": params}


TOOL_SPECS: list[dict[str, Any]] = [
    _schema("get_candidate_details", "Get the candidate's profile (name, location, current company, experience, skills).", NoArgs),
    _schema("get_campaign_details", "Get the job/company facts and the screening questions with which are already answered.", NoArgs),
    _schema("confirm_identity_and_consent",
            "Call right after the introduction. Record whether you reached the right person and whether they agreed to continue now.",
            ConfirmArgs),
    _schema("save_screening_answer",
            "Save the candidate's answer to one screening question. Call after every answer. "
            "normalized_value: number for number questions, yes/no for boolean, one of the choices for choice, YYYY-MM-DD for date.",
            SaveAnswerArgs),
    _schema("get_available_interview_slots",
            "List open interview slots matching the candidate's preference. Optional start_date/end_date "
            "(YYYY-MM-DD, campaign local dates) and earliest_time/latest_time (HH:MM). May return code "
            "not_shortlisted: then do not offer any slot.", SlotsArgs),
    _schema("book_interview",
            "Reserve the slot the candidate chose (slot_id from get_available_interview_slots). Only after you "
            "repeated the exact day and time and the candidate clearly said yes (candidate_confirmed=true).", BookArgs),
    _schema("request_callback",
            "Schedule a callback at the time the candidate asked for. requested_time is ISO 8601 with UTC offset.",
            CallbackArgs),
    _schema("mark_candidate_opt_out", "The candidate does not want any more recruitment calls. Call immediately when asked.", OptOutArgs),
    _schema("complete_call",
            "Finish the call: record the outcome and a short factual summary. Call once, at the very end, before saying goodbye.",
            CompleteArgs),
]

_ARG_MODELS: dict[str, type[_Args]] = {
    "get_candidate_details": NoArgs, "get_campaign_details": NoArgs, "confirm_identity_and_consent": ConfirmArgs,
    "save_screening_answer": SaveAnswerArgs, "get_available_interview_slots": SlotsArgs, "book_interview": BookArgs,
    "request_callback": CallbackArgs, "mark_candidate_opt_out": OptOutArgs, "complete_call": CompleteArgs,
}


def ok(**data: Any) -> dict[str, Any]:
    return {"success": True, **data}


def fail(error: str, next_step: str | None = None, code: str | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"success": False, "error": error}
    if code:
        out["code"] = code
    if next_step:
        out["next_step"] = next_step
    return out


# =========================================================================== toolkit
class RecruiterToolkit:
    """Executes tools for exactly one call."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession], ctx: CallContext,
                 *, now_fn=lambda: datetime.now(UTC)) -> None:
        self._sf = session_factory
        self.ctx = ctx
        self._now = now_fn
        self.hangup_requested = False
        self.completed_outcome: CallOutcome | None = None
        self.executed: list[tuple[str, dict[str, Any], dict[str, Any]]] = []  # audit trail (tests / logs)

    # ------------------------------------------------------------------ dispatch
    async def dispatch(self, name: str, arguments: dict[str, Any] | str | None) -> dict[str, Any]:
        import json

        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments or "{}")
            except json.JSONDecodeError:
                return fail("arguments were not valid JSON")
        arguments = arguments or {}
        model = _ARG_MODELS.get(name)
        if model is None:
            TOOL_CALLS.labels("unknown", "false").inc()
            return fail(f"unknown tool {name}")
        try:
            args = model.model_validate(arguments)
        except ValidationError as exc:
            errs = "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors())
            return fail(f"invalid arguments: {errs}", "Fix the arguments and try again.")
        try:
            result = await getattr(self, f"_t_{name}")(args)
        except DomainError as exc:
            result = fail(exc.message, code=exc.code)
        except Exception:  # noqa: BLE001
            log.exception("tool failed", extra={"tool": name, "call_id": str(self.ctx.call_id)})
            result = fail("internal error", "Do not tell the candidate this worked. Apologise and offer a callback.")
        self.executed.append((name, arguments, result))
        TOOL_CALLS.labels(name if name in _ARG_MODELS else "unknown", str(bool(result.get("success"))).lower()).inc()
        log.info("tool executed", extra={"tool": name, "success": result.get("success"),
                                         "call_id": str(self.ctx.call_id)})
        return result

    # ------------------------------------------------------------------ helpers
    async def _state(self, s: AsyncSession) -> S:
        state = (await s.execute(select(Call.conversation_state).where(Call.id == self.ctx.call_id))).scalar_one()
        self.ctx.state = state
        return state

    def _remaining(self, answered: set[str]) -> list:
        return [q for q in self.ctx.questions if q.key not in answered]

    async def _answered_keys(self, s: AsyncSession) -> set[str]:
        rows = await s.execute(
            select(ScreeningQuestion.question_key)
            .join(ScreeningAnswer, ScreeningAnswer.question_id == ScreeningQuestion.id)
            .where(ScreeningAnswer.campaign_id == self.ctx.campaign_id,
                   ScreeningAnswer.candidate_id == self.ctx.candidate_id)
        )
        keys = set(rows.scalars())
        self.ctx.answered_question_keys = keys
        return keys

    def _local(self, dt: datetime) -> str:
        return dt.astimezone(ZoneInfo(self.ctx.timezone)).strftime("%A %d %B, %I:%M %p").replace(" 0", " ")

    @staticmethod
    def _ended(state: S) -> dict[str, Any]:
        return fail(f"the call is already closed ({state.value})", "Say goodbye politely.", code="call_closed")

    # ------------------------------------------------------------------ tools
    async def _t_get_candidate_details(self, _: NoArgs) -> dict[str, Any]:
        async with self._sf() as s:
            return ok(candidate=await get_candidate_details(s, self.ctx.candidate_id))

    async def _t_get_campaign_details(self, _: NoArgs) -> dict[str, Any]:
        async with self._sf() as s:
            return ok(campaign=await get_campaign_details(s, self.ctx.campaign_id, self.ctx.candidate_id))

    async def _t_confirm_identity_and_consent(self, a: ConfirmArgs) -> dict[str, Any]:
        async with self._sf() as s:
            state = await self._state(s)
            if state in TERMINAL_STATES:
                return self._ended(state)
            if state not in (S.INTRODUCTION, S.CONSENT_CONFIRMATION):
                if state in LIVE_STATES:  # already past this step: harmless repeat
                    return ok(state=state.value, next_step="Continue the conversation where you are.")
                return fail(f"cannot confirm consent in state {state.value}")

            if not a.is_correct_person:
                await s.commit()
                async with self._sf() as s2:
                    await call_service.complete_call(s2, self.ctx.call_id, CallOutcome.WRONG_NUMBER,
                                                     "Reached a person other than the candidate; no details shared.")
                self.hangup_requested, self.completed_outcome = True, CallOutcome.WRONG_NUMBER
                return ok(state=S.COMPLETED.value,
                          next_step="Apologise for the confusion, do not share any job or candidate details, say goodbye.")

            await call_service.advance_call_state(s, self.ctx.call_id, S.CONSENT_CONFIRMATION, reason="identity_confirmed")
            if not a.agreed_to_continue:
                await s.commit()
                return ok(state=S.CONSENT_CONFIRMATION.value,
                          next_step="Ask when would be a better time and use request_callback. If they are not "
                                    "interested at all, thank them and call complete_call with not_interested.")
            call = await call_service.advance_call_state(s, self.ctx.call_id, S.JOB_EXPLANATION, reason="consent_to_continue")
            call.state_context = {**call.state_context, "verbal_consent_at": self._now().isoformat()}
            await s.commit()
            answered = await self._answered_keys(s)
            nxt = self._remaining(answered)
            return ok(state=S.JOB_EXPLANATION.value,
                      next_step="Briefly explain the role using only the provided facts, answer any questions, then "
                                + (f"ask the first screening question ({nxt[0].key}): {nxt[0].text}" if nxt
                                   else "ask about their availability for an interview."))

    async def _t_save_screening_answer(self, a: SaveAnswerArgs) -> dict[str, Any]:
        q = self.ctx.question_by_key(a.question_key)
        if q is None:
            return fail(f"unknown question_key '{a.question_key}'",
                        f"Use one of: {', '.join(x.key for x in self.ctx.questions)}")
        async with self._sf() as s:
            state = await self._state(s)
            if state in TERMINAL_STATES:
                return self._ended(state)
            if state in (S.INTRODUCTION, S.CONSENT_CONFIRMATION):
                return fail("identity and consent are not confirmed yet",
                            "Confirm identity and permission to continue, then call confirm_identity_and_consent.",
                            code="consent_required")
            if state == S.JOB_EXPLANATION:
                await call_service.transition_call_state(s, self.ctx.call_id, S.SCREENING, reason="first_answer")
            warning = await save_screening_answer(
                s, self.ctx.candidate_id, q.id, a.answer, campaign_id=self.ctx.campaign_id,
                confidence=a.confidence, normalized_value=a.normalized_value, call_id=self.ctx.call_id,
            )
            await s.commit()
            answered = await self._answered_keys(s)
            remaining = self._remaining(answered)
            current = await self._state(s)
            if not remaining and current == S.SCREENING:
                await call_service.transition_call_state(s, self.ctx.call_id, S.AVAILABILITY_COLLECTION,
                                                         reason="screening_complete")
                await s.commit()
                current = S.AVAILABILITY_COLLECTION
            result = ok(saved_question=q.key, confidence=a.confidence.value, state=current.value,
                        remaining_questions=[r.key for r in remaining])
            if warning:
                result["warning"] = warning
            result["next_step"] = (
                f"Ask the next question ({remaining[0].key}): {remaining[0].text}" if remaining and current == S.SCREENING
                else "Screening is complete. Ask about their interview availability, then call get_available_interview_slots."
                if current == S.AVAILABILITY_COLLECTION else "Continue the conversation."
            )
            return result

    async def _t_get_available_interview_slots(self, a: SlotsArgs) -> dict[str, Any]:
        async with self._sf() as s:
            state = await self._state(s)
            if state in TERMINAL_STATES:
                return self._ended(state)
            if state in (S.INTRODUCTION, S.CONSENT_CONFIRMATION):
                return fail("identity and consent are not confirmed yet", code="consent_required")
            if state in (S.JOB_EXPLANATION, S.SCREENING):
                answered = await self._answered_keys(s)
                missing = [q for q in self._remaining(answered) if q.is_required]
                if missing:
                    return fail("screening is not finished",
                                f"First ask: {missing[0].text} (question_key {missing[0].key})",
                                code="screening_incomplete")
                await call_service.advance_call_state(s, self.ctx.call_id, S.AVAILABILITY_COLLECTION,
                                                      reason="required_questions_done")
            # Screening round: HR's qualifying rules decide whether an interview is offered.
            gate = await self._qualification_gate(s)
            if gate is not None:
                await s.commit()
                return gate
            start, end = interview_service.resolve_date_range(self.ctx.timezone, a.start_date, a.end_date,
                                                              now=self._now())
            candidates_slots = await interview_service.list_slots(s, self.ctx.campaign_id, start, end, limit=200)
            slots = [x for x in candidates_slots if self._fits(x.start_time, a.earliest_time, a.latest_time)][:6]
            if not slots:
                await s.commit()
                pref = " at the times they asked for" if (a.earliest_time or a.latest_time) else ""
                return ok(slots=[], next_step=f"There are no open slots{pref} in that range. Say so honestly and offer "
                                             "to check other days or times; if none suit, say a recruiter will "
                                             "contact them with options and call complete_call with screening_completed.")
            if (await self._state(s)) == S.AVAILABILITY_COLLECTION:
                await call_service.transition_call_state(s, self.ctx.call_id, S.SLOT_SELECTION, reason="slots_offered")
            await s.commit()
            return ok(
                timezone=self.ctx.timezone,
                slots=[{"slot_id": str(x.id), "when": self._local(x.start_time),
                        "duration_minutes": int((x.end_time - x.start_time).total_seconds() // 60),
                        "interviewer": x.interviewer_name} for x in slots],
                next_step="Offer up to three of these times in natural language and ask which works.",
            )

    def _fits(self, start: datetime, earliest: str | None, latest: str | None) -> bool:
        local = start.astimezone(ZoneInfo(self.ctx.timezone)).strftime("%H:%M")
        return (not earliest or local >= earliest) and (not latest or local <= latest)

    async def _qualification_gate(self, s: AsyncSession) -> dict[str, Any] | None:
        """None if the candidate may be offered an interview; otherwise the tool result."""
        if not self.ctx.book_only_if_qualified:
            return None
        q = await evaluate_candidate(s, self.ctx.campaign_id, self.ctx.candidate_id, self.ctx.call_id)
        call = await s.get(Call, self.ctx.call_id, with_for_update=True)
        call.state_context = {**(call.state_context or {}), "qualification": q.as_dict()}
        if q.qualified:
            return None
        return fail(
            "the candidate's answers do not meet this role's screening criteria",
            f"Do NOT offer or mention interview slots. Thank {self.ctx.candidate_first_name} warmly for their time, "
            f"say the {self.ctx.company_name} recruitment team will review their profile and get back to them. Never "
            "say they were rejected, unqualified or not shortlisted, and do not mention the criteria. Then call "
            "complete_call with screening_completed and a factual summary.",
            code="not_shortlisted",
        )

    async def _t_book_interview(self, a: BookArgs) -> dict[str, Any]:
        if not a.candidate_confirmed:
            return fail("the candidate has not clearly confirmed this time",
                        "Repeat the exact day and time and ask them to confirm. Book only after a clear yes.",
                        code="confirmation_required")
        async with self._sf() as s:
            state = await self._state(s)
            if state in TERMINAL_STATES:
                return self._ended(state)
            gate = await self._qualification_gate(s)
            if gate is not None:
                await s.commit()
                return gate
            if state == S.BOOKING_CONFIRMATION:
                pass  # repeated request: service returns the existing booking if same slot
            elif state != S.SLOT_SELECTION:
                return fail("offer slots first", "Call get_available_interview_slots, then book one of those.",
                            code="slots_not_offered")
            slot = await s.get(InterviewSlot, a.slot_id)
            if slot is None or slot.campaign_id != self.ctx.campaign_id:
                return fail("unknown slot_id", "Use a slot_id returned by get_available_interview_slots.")
        async with self._sf() as s:
            try:
                booking = await interview_service.book_interview(
                    s, campaign_id=self.ctx.campaign_id, candidate_id=self.ctx.candidate_id, slot_id=a.slot_id,
                    call_id=self.ctx.call_id, idempotency_key=f"call:{self.ctx.call_id}:slot:{a.slot_id}",
                    now=self._now(),
                )
            except DomainError as exc:
                return fail(exc.message, "Tell the candidate that time is no longer available and offer the other "
                                         "options (call get_available_interview_slots again).", code=exc.code)
        async with self._sf() as s:
            await call_service.advance_call_state(s, self.ctx.call_id, S.BOOKING_CONFIRMATION, reason="booked")
            await s.commit()
            has_email = bool((await s.get(Candidate, self.ctx.candidate_id)).email)
        # Confirmation emails (candidate + interviewer) were queued with the booking; send now.
        notification_service.dispatch_soon(self._sf, booking.id)
        email_step = ("Tell them a confirmation email with a calendar invite will be sent to the email address "
                      "we have on file." if has_email else
                      "We have no email address for them, so say the recruiter will share the interview details.")
        return ok(booking_id=str(booking.id), when=self._local(booking.slot.start_time),
                  interviewer=booking.slot.interviewer_name, location_or_link_available=bool(booking.slot.location_or_link),
                  confirmation_email_queued=has_email, state=S.BOOKING_CONFIRMATION.value,
                  next_step=f"Confirm the date and time back to the candidate. {email_step} "
                            "Then call complete_call with interview_booked.")

    async def _t_request_callback(self, a: CallbackArgs) -> dict[str, Any]:
        when = a.requested_time
        if when.tzinfo is None:
            when = when.replace(tzinfo=ZoneInfo(self.ctx.timezone))
        now = self._now()
        if when < now + timedelta(minutes=5):
            return fail("callback time must be in the future", "Ask for a later time.", code="bad_time")
        if when > now + timedelta(days=30):
            return fail("callback time must be within 30 days", "Ask for an earlier time.", code="bad_time")
        async with self._sf() as s:
            state = await self._state(s)
            if state in TERMINAL_STATES:
                return self._ended(state)
            from app.models import Campaign
            campaign = await s.get(Campaign, self.ctx.campaign_id)
            if not is_within_calling_hours(campaign, when):
                return fail("that time is outside permitted calling hours",
                            f"Suggest a time between {campaign.calling_window_start:%H:%M} and "
                            f"{campaign.calling_window_end:%H:%M} ({self.ctx.timezone}).", code="outside_calling_hours")
            await request_callback(s, self.ctx.candidate_id, when, campaign_id=self.ctx.campaign_id)
            await call_service.advance_call_state(s, self.ctx.call_id, S.CALLBACK_REQUESTED, reason="callback")
            await s.commit()
        return ok(callback_time=self._local(when), state=S.CALLBACK_REQUESTED.value,
                  next_step="Confirm the callback time, thank them, then call complete_call with callback_requested.")

    async def _t_mark_candidate_opt_out(self, a: OptOutArgs) -> dict[str, Any]:
        async with self._sf() as s:
            state = await self._state(s)
            await mark_candidate_opt_out(s, self.ctx.candidate_id, call_id=self.ctx.call_id, reason=a.reason)
            if state not in TERMINAL_STATES:
                await call_service.advance_call_state(s, self.ctx.call_id, S.OPTED_OUT, reason="opt_out")
            await s.commit()
        return ok(state=S.OPTED_OUT.value,
                  next_step="Confirm they will not be called again, apologise for the disturbance, then call "
                            "complete_call with opted_out and say goodbye.")

    async def _t_complete_call(self, a: CompleteArgs) -> dict[str, Any]:
        outcome = CallOutcome(a.outcome)
        async with self._sf() as s:
            state = await self._state(s)
            # The outcome must match what actually happened in the backend.
            required = {
                CallOutcome.INTERVIEW_BOOKED: ({S.BOOKING_CONFIRMATION, S.COMPLETED}, "book_interview"),
                CallOutcome.CALLBACK_REQUESTED: ({S.CALLBACK_REQUESTED}, "request_callback"),
                CallOutcome.OPTED_OUT: ({S.OPTED_OUT}, "mark_candidate_opt_out"),
            }.get(outcome)
            if required and state not in required[0]:
                return fail(f"outcome '{outcome.value}' does not match the call state ({state.value})",
                            f"Call {required[1]} first (and wait for success), or choose the correct outcome.",
                            code="outcome_mismatch")
            if outcome == CallOutcome.SCREENING_COMPLETED and state in (S.INTRODUCTION, S.CONSENT_CONFIRMATION):
                return fail("screening has not started", "Use not_interested, callback_requested or incomplete.",
                            code="outcome_mismatch")
            try:
                call = await complete_call(s, self.ctx.call_id, outcome, a.summary)
            except InvalidStateTransition as exc:
                return fail(exc.message, code=exc.code)
        self.hangup_requested = True
        self.completed_outcome = call.outcome
        return ok(outcome=call.outcome.value if call.outcome else outcome.value,
                  next_step="Say a brief, warm goodbye. The call will end automatically.")


__all__ = ["TOOL_SPECS", "RecruiterToolkit", "PolicyViolation"]

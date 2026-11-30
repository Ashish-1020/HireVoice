"""Call lifecycle: initiation (policy checks + idempotency), persisted state
transitions (row-locked), transcripts, completion and recovery."""

from __future__ import annotations

import statistics
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.state_machine import LIVE_STATES, TERMINAL_STATES, is_terminal, path_to, validate_transition
from app.core.config import get_settings
from app.core.errors import ConflictError, NotFoundError, PolicyViolation, ProviderError
from app.core.logging import get_logger
from app.core.metrics import CALL_OUTCOMES, CALLS_BLOCKED, CALLS_INITIATED
from app.models import Call, CallTranscript, Campaign, CampaignCandidate, Candidate
from app.models.enums import (
    CallOutcome,
    CallStatus,
    CampaignCandidateStatus,
    CampaignStatus,
    ConsentType,
    Speaker,
    TelephonyProvider,
)
from app.models.enums import (
    ConversationState as S,
)
from app.services.calling_policy import assert_within_calling_hours
from app.services.consent_service import assert_can_call, has_consent
from app.services.summary_service import build_structured_summary, fallback_summary_text

log = get_logger(__name__)

ACTIVE_CALL_STATUSES = (CallStatus.QUEUED, CallStatus.INITIATED, CallStatus.RINGING, CallStatus.IN_PROGRESS)
TERMINAL_CALL_STATUSES = (CallStatus.COMPLETED, CallStatus.NO_ANSWER, CallStatus.BUSY, CallStatus.FAILED,
                          CallStatus.CANCELED)


def _now() -> datetime:
    return datetime.now(UTC)


# --------------------------------------------------------------------------- state
async def lock_call(session: AsyncSession, call_id: uuid.UUID) -> Call:
    call = (await session.execute(select(Call).where(Call.id == call_id).with_for_update())).scalar_one_or_none()
    if call is None:
        raise NotFoundError("call not found")
    return call


def _apply_state(call: Call, target: S, reason: str | None) -> None:
    ctx = dict(call.state_context or {})
    history = list(ctx.get("history", []))
    history.append({"from": call.conversation_state.value, "to": target.value, "at": _now().isoformat(),
                    "reason": reason})
    ctx["history"] = history[-100:]
    if call.conversation_state in LIVE_STATES:
        ctx["last_live_state"] = call.conversation_state.value
    call.state_context = ctx
    call.conversation_state = target
    call.state_updated_at = _now()


async def transition_call_state(
    session: AsyncSession, call_id: uuid.UUID, target: S, *, reason: str | None = None, call: Call | None = None
) -> Call:
    """Single validated step. Caller commits."""
    call = call or await lock_call(session, call_id)
    validate_transition(call.conversation_state, target)
    if call.conversation_state != target:
        _apply_state(call, target, reason)
    return call


async def advance_call_state(
    session: AsyncSession, call_id: uuid.UUID, target: S, *, reason: str | None = None, call: Call | None = None
) -> Call:
    """Move forward through every intermediate state (each step validated)."""
    call = call or await lock_call(session, call_id)
    for step in path_to(call.conversation_state, target):
        _apply_state(call, step, reason)
    return call


async def mark_call_connected(session: AsyncSession, call_id: uuid.UUID) -> Call:
    """Media stream is up and the candidate is on the line."""
    call = await lock_call(session, call_id)
    if is_terminal(call.conversation_state):
        raise ConflictError(f"call already ended ({call.conversation_state.value})")
    if call.conversation_state in (S.INITIALIZING, S.CALLING, S.CONNECTED):
        await advance_call_state(session, call_id, S.INTRODUCTION, reason="media_connected", call=call)
    if call.status not in TERMINAL_CALL_STATUSES:
        call.status = CallStatus.IN_PROGRESS
    call.answered_at = call.answered_at or _now()
    await session.commit()
    return call


async def update_state_context(session: AsyncSession, call_id: uuid.UUID, **values: Any) -> None:
    call = await lock_call(session, call_id)
    call.state_context = {**(call.state_context or {}), **values}
    await session.commit()


# --------------------------------------------------------------------------- transcripts / metrics
async def next_transcript_sequence(session: AsyncSession, call_id: uuid.UUID) -> int:
    current = (
        await session.execute(select(func.max(CallTranscript.sequence)).where(CallTranscript.call_id == call_id))
    ).scalar_one()
    return (current or 0) + 1


async def append_transcript(
    session: AsyncSession, call_id: uuid.UUID, sequence: int, speaker: Speaker, text: str,
    *, offset_ms: int | None = None, interrupted: bool = False,
) -> None:
    text = (text or "").strip()
    if not text:
        return
    session.add(CallTranscript(call_id=call_id, sequence=sequence, speaker=speaker, text=text,
                               offset_ms=offset_ms, interrupted=interrupted))
    await session.commit()


async def mark_transcript_interrupted(session: AsyncSession, call_id: uuid.UUID, sequence: int) -> None:
    line = (await session.execute(select(CallTranscript).where(
        CallTranscript.call_id == call_id, CallTranscript.sequence == sequence))).scalar_one_or_none()
    if line is not None:
        line.interrupted = True
        await session.commit()


async def record_call_metrics(
    session: AsyncSession, call_id: uuid.UUID, latencies_ms: list[float], extra: dict[str, Any] | None = None
) -> None:
    call = await lock_call(session, call_id)
    if latencies_ms:
        ordered = sorted(latencies_ms)
        call.avg_response_latency_ms = int(statistics.fmean(ordered))
        call.p95_response_latency_ms = int(ordered[min(len(ordered) - 1, int(round(0.95 * (len(ordered) - 1))))])
    metrics = dict(call.metrics or {})
    metrics.update(extra or {})
    metrics["response_latencies_ms"] = [round(x) for x in latencies_ms][-200:]
    call.metrics = metrics
    await session.commit()


# --------------------------------------------------------------------------- completion / recovery
_OUTCOME_TO_STATE = {
    CallOutcome.OPTED_OUT: S.OPTED_OUT,
    CallOutcome.CALLBACK_REQUESTED: S.CALLBACK_REQUESTED,
    CallOutcome.FAILED: S.FAILED,
    CallOutcome.NO_ANSWER: S.FAILED,
}
_OUTCOME_TO_CC_STATUS = {
    CallOutcome.INTERVIEW_BOOKED: CampaignCandidateStatus.COMPLETED,
    CallOutcome.SCREENING_COMPLETED: CampaignCandidateStatus.COMPLETED,
    CallOutcome.NOT_INTERESTED: CampaignCandidateStatus.COMPLETED,
    CallOutcome.WRONG_NUMBER: CampaignCandidateStatus.COMPLETED,
    CallOutcome.CALLBACK_REQUESTED: CampaignCandidateStatus.CALLBACK_REQUESTED,
    CallOutcome.OPTED_OUT: CampaignCandidateStatus.OPTED_OUT,
}
_STATE_TO_OUTCOME = {
    S.CALLBACK_REQUESTED: CallOutcome.CALLBACK_REQUESTED,
    S.OPTED_OUT: CallOutcome.OPTED_OUT,
}


async def _campaign_candidate(session: AsyncSession, call: Call) -> CampaignCandidate | None:
    if call.campaign_candidate_id:
        return await session.get(CampaignCandidate, call.campaign_candidate_id, with_for_update=True)
    return None


async def _schedule_retry_or_fail(session: AsyncSession, call: Call, cc: CampaignCandidate, failed_status) -> None:
    campaign = await session.get(Campaign, call.campaign_id)
    if cc.attempt_count < campaign.max_attempts_per_candidate:
        cc.status = CampaignCandidateStatus.PENDING
        cc.next_attempt_at = _now() + timedelta(minutes=campaign.retry_interval_minutes)
    else:
        cc.status = failed_status


async def complete_call(
    session: AsyncSession, call_id: uuid.UUID, outcome: CallOutcome, summary: str | None
) -> Call:
    """Record the final outcome + summary. Idempotent: a second call is a no-op."""
    call = await lock_call(session, call_id)
    if call.outcome is not None:
        return call
    target = _OUTCOME_TO_STATE.get(outcome, S.COMPLETED)
    if not is_terminal(call.conversation_state):
        await advance_call_state(session, call_id, target, reason=f"complete_call:{outcome.value}", call=call)
    call.outcome = outcome
    call.structured_summary = await build_structured_summary(session, call)
    call.summary = (summary or "").strip() or fallback_summary_text(call.structured_summary)
    call.state_context = {**(call.state_context or {}), "conversation_completed_at": _now().isoformat()}

    cc = await _campaign_candidate(session, call)
    if cc is not None:
        if outcome in _OUTCOME_TO_CC_STATUS:
            cc.status = _OUTCOME_TO_CC_STATUS[outcome]
        else:
            await _schedule_retry_or_fail(session, call, cc, CampaignCandidateStatus.FAILED)
        cc.screening_result = call.structured_summary
    await session.commit()
    CALL_OUTCOMES.labels(outcome.value).inc()
    return call


async def finalize_incomplete_call(session: AsyncSession, call_id: uuid.UUID, reason: str) -> Call:
    """Safely close a call that ended without complete_call (hang-up, network
    drop, crash). Partial screening answers are kept, so the next attempt
    resumes from the first unanswered question."""
    call = await lock_call(session, call_id)
    if call.outcome is not None:
        return call

    state = call.conversation_state
    if state in _STATE_TO_OUTCOME:
        outcome = _STATE_TO_OUTCOME[state]
    elif state == S.COMPLETED:
        outcome = CallOutcome.SCREENING_COMPLETED
    elif state in (S.INITIALIZING, S.CALLING, S.CONNECTED):
        outcome = CallOutcome.NO_ANSWER if call.status in (CallStatus.NO_ANSWER, CallStatus.BUSY) else CallOutcome.FAILED
    else:
        outcome = CallOutcome.INCOMPLETE  # dropped mid-conversation

    if not is_terminal(state):
        await transition_call_state(session, call_id, S.FAILED, reason=reason, call=call)
    call.outcome = outcome
    call.failure_reason = call.failure_reason or f"{reason} (last state: {state.value})"
    call.structured_summary = await build_structured_summary(session, call)
    call.summary = call.summary or fallback_summary_text(call.structured_summary)

    cc = await _campaign_candidate(session, call)
    if cc is not None:
        if outcome in _OUTCOME_TO_CC_STATUS:
            cc.status = _OUTCOME_TO_CC_STATUS[outcome]
        elif cc.status not in (CampaignCandidateStatus.OPTED_OUT, CampaignCandidateStatus.COMPLETED):
            failed = CampaignCandidateStatus.NO_ANSWER if outcome == CallOutcome.NO_ANSWER else CampaignCandidateStatus.FAILED
            await _schedule_retry_or_fail(session, call, cc, failed)
        cc.screening_result = call.structured_summary
    await session.commit()
    CALL_OUTCOMES.labels(outcome.value).inc()
    log.info("call finalized as incomplete", extra={"call_id": str(call_id), "outcome": outcome.value,
                                                     "reason": reason})
    return call


async def recover_stale_calls(session: AsyncSession, now: datetime | None = None) -> list[uuid.UUID]:
    """Worker job: close calls stuck in a non-terminal state far past their
    maximum duration (process crash, lost webhooks)."""
    now = now or _now()
    grace = get_settings().stale_call_grace_seconds
    rows = (
        await session.execute(
            select(Call.id, Call.state_updated_at, Campaign.max_call_duration_seconds)
            .join(Campaign, Campaign.id == Call.campaign_id)
            .where(Call.conversation_state.not_in([s.value for s in TERMINAL_STATES]))
        )
    ).all()
    recovered = []
    for call_id, updated_at, max_dur in rows:
        if updated_at + timedelta(seconds=max_dur + grace) < now:
            await finalize_incomplete_call(session, call_id, "stale call recovered by worker")
            recovered.append(call_id)
    return recovered


# --------------------------------------------------------------------------- initiation
async def _enrollment(session: AsyncSession, campaign_id: uuid.UUID, candidate_id: uuid.UUID) -> CampaignCandidate:
    cc = (
        await session.execute(
            select(CampaignCandidate)
            .where(CampaignCandidate.campaign_id == campaign_id, CampaignCandidate.candidate_id == candidate_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if cc is None:
        raise PolicyViolation("candidate is not enrolled in this campaign", code="not_enrolled")
    return cc


def _check_retry_policy(cc: CampaignCandidate, campaign: Campaign, now: datetime) -> None:
    if cc.status in (CampaignCandidateStatus.QUEUED, CampaignCandidateStatus.IN_PROGRESS):
        raise ConflictError("a call to this candidate is already in progress")
    if cc.status in (CampaignCandidateStatus.COMPLETED, CampaignCandidateStatus.OPTED_OUT):
        raise PolicyViolation(f"candidate already {cc.status.value} for this campaign", code="already_done")
    if cc.status == CampaignCandidateStatus.CALLBACK_REQUESTED:
        # A requested callback is the candidate's own request: allowed, but not early.
        if cc.callback_time and now < cc.callback_time - timedelta(minutes=10):
            raise PolicyViolation(f"candidate asked to be called back at {cc.callback_time.isoformat()}",
                                  code="callback_not_due")
        return
    if cc.attempt_count >= campaign.max_attempts_per_candidate:
        raise PolicyViolation("maximum call attempts reached for this candidate", code="max_attempts")
    if cc.next_attempt_at and now < cc.next_attempt_at:
        raise PolicyViolation(f"retry not allowed before {cc.next_attempt_at.isoformat()}", code="retry_too_soon")


def _assert_test_number(provider, phone: str) -> None:
    """Outside production, real calls may only reach allow-listed test numbers,
    so development credentials can never ring real candidates."""
    s = get_settings()
    if s.is_production or provider.name != TelephonyProvider.EXOTEL:
        return
    if phone not in s.test_phone_allowlist_set:
        raise PolicyViolation(
            f"{s.environment} environment: real calls are limited to TEST_PHONE_ALLOWLIST numbers",
            code="test_number_only",
        )


async def initiate_call(
    session: AsyncSession,
    organization_id: uuid.UUID,
    campaign_id: uuid.UUID,
    candidate_id: uuid.UUID,
    idempotency_key: str,
    provider,  # app.telephony.provider_interface.TelephonyProvider
    *,
    now: datetime | None = None,
) -> tuple[Call, bool]:
    """Returns (call, created). Repeating with the same idempotency key returns
    the original call and never dials twice."""
    try:
        call, created = await _initiate_call(session, organization_id, campaign_id, candidate_id,
                                             idempotency_key, provider, now=now)
    except PolicyViolation as exc:
        CALLS_BLOCKED.labels(exc.code).inc()
        raise
    if created:
        CALLS_INITIATED.labels(provider.name.value).inc()
    return call, created


async def _initiate_call(session, organization_id, campaign_id, candidate_id, idempotency_key, provider,
                         *, now=None) -> tuple[Call, bool]:
    from app.telephony.provider_interface import OutboundCallRequest, build_call_urls, verify_public_url

    now = now or _now()
    existing = (await session.execute(select(Call).where(Call.idempotency_key == idempotency_key))).scalar_one_or_none()
    if existing is not None:
        if existing.organization_id != organization_id or existing.candidate_id != candidate_id:
            raise ConflictError("idempotency key already used for a different call")
        return existing, False

    campaign = (
        await session.execute(select(Campaign).where(Campaign.id == campaign_id,
                                                     Campaign.organization_id == organization_id))
    ).scalar_one_or_none()
    if campaign is None:
        raise NotFoundError("campaign not found")
    if campaign.status != CampaignStatus.ACTIVE:
        raise PolicyViolation("campaign is not active", code="campaign_inactive")
    candidate = (
        await session.execute(select(Candidate).where(Candidate.id == candidate_id,
                                                      Candidate.organization_id == organization_id))
    ).scalar_one_or_none()
    if candidate is None:
        raise NotFoundError("candidate not found")

    await assert_can_call(session, candidate)
    _assert_test_number(provider, candidate.phone_number)
    assert_within_calling_hours(campaign, now)
    cc = await _enrollment(session, campaign_id, candidate_id)
    _check_retry_policy(cc, campaign, now)

    # Validate server setup (e.g. PUBLIC_BASE_URL) BEFORE recording anything, so a
    # configuration problem never uses up a candidate's attempt or starts a retry wait.
    call_id = uuid.uuid4()
    try:
        urls = build_call_urls(call_id)
        await verify_public_url()
    except ProviderError as exc:
        await session.rollback()
        raise PolicyViolation(f"HireVoice is not set up for real calls yet: {exc.message}",
                              code="not_configured") from exc

    recording = campaign.recording_enabled and await has_consent(session, candidate.id, ConsentType.RECORDING, at=now)
    call = Call(
        id=call_id,
        organization_id=organization_id,
        campaign_id=campaign.id,
        candidate_id=candidate.id,
        campaign_candidate_id=cc.id,
        idempotency_key=idempotency_key,
        provider=provider.name,
        to_number=candidate.phone_number,
        attempt_number=cc.attempt_count + 1,
        status=CallStatus.QUEUED,
        conversation_state=S.INITIALIZING,
        recording_consent=recording,
    )
    session.add(call)
    cc.attempt_count += 1
    cc.last_attempt_at = now
    cc.next_attempt_at = None
    cc.status = CampaignCandidateStatus.QUEUED
    try:
        await session.flush()
    except IntegrityError as exc:  # concurrent request with the same key
        await session.rollback()
        raise ConflictError("duplicate call initiation") from exc
    await transition_call_state(session, call.id, S.CALLING, reason="dialing", call=call)
    # Commit BEFORE dialing: if we crash mid-request the record exists and the
    # idempotency key prevents a second dial.
    await session.commit()

    try:
        result = await provider.initiate_call(
            OutboundCallRequest(
                call_id=call.id,
                to_number=candidate.phone_number,
                record=recording,
                time_limit_seconds=campaign.max_call_duration_seconds,
                stream_url=urls.stream_url,
                status_callback_url=urls.status_callback_url,
                custom_field=str(call.id),
            )
        )
    except ProviderError as exc:
        call = await lock_call(session, call.id)
        call.status = CallStatus.FAILED
        call.failure_reason = f"provider error: {exc.message}"[:2000]
        await session.commit()
        await finalize_incomplete_call(session, call.id, "provider rejected call")
        raise

    call = await lock_call(session, call.id)
    call.provider_call_id = result.provider_call_id
    if call.status == CallStatus.QUEUED:
        call.status = result.status
    call.initiated_at = now
    cc = await session.get(CampaignCandidate, cc.id, with_for_update=True)
    cc.status = CampaignCandidateStatus.IN_PROGRESS
    await session.commit()
    return call, True

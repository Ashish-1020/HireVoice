"""Operations the recruiter dashboard performs on a whole campaign:
start calling eligible candidates, list calls and bookings, enrich the
candidate list with consent and last-call info."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.errors import DomainError, PolicyViolation, ProviderError
from app.core.logging import get_logger
from app.models import Call, CampaignCandidate, Candidate, CandidateConsent, InterviewBooking, InterviewSlot
from app.models.enums import (
    CampaignCandidateStatus,
    CampaignStatus,
    ConsentStatus,
    ConsentType,
)
from app.schemas.candidate import CampaignCandidateOut, LastCallOut
from app.services import call_service
from app.services.calling_policy import assert_within_calling_hours
from app.services.campaign_service import get_campaign
from app.services.notification_service import statuses_for_bookings
from app.telephony.provider_interface import build_call_urls, verify_public_url

log = get_logger(__name__)

MAX_BATCH = 50
PARALLEL_DIALS = 5


async def calling_consent_map(
    session: AsyncSession, candidate_ids: list[uuid.UUID], now: datetime | None = None
) -> dict[uuid.UUID, bool]:
    """Valid calling consent per candidate in one query (newest record wins)."""
    now = now or datetime.now(UTC)
    consent: dict[uuid.UUID, bool] = {}
    if not candidate_ids:
        return consent
    for c in (await session.execute(
        select(CandidateConsent)
        .where(CandidateConsent.candidate_id.in_(candidate_ids), CandidateConsent.consent_type == ConsentType.CALLING)
        .order_by(CandidateConsent.candidate_id, CandidateConsent.effective_at.desc(),
                  CandidateConsent.created_at.desc())
    )).scalars():
        if c.candidate_id not in consent:
            consent[c.candidate_id] = c.status == ConsentStatus.GRANTED and (
                c.expires_at is None or c.expires_at > now)
    return consent


async def enrich_campaign_candidates(
    session: AsyncSession, campaign_id: uuid.UUID, rows: list[CampaignCandidate]
) -> list[CampaignCandidateOut]:
    """Adds calling-consent status and the latest call to each enrolled candidate (2 queries total)."""
    ids = [r.candidate_id for r in rows]
    if not ids:
        return []
    consent = await calling_consent_map(session, ids)
    last_call: dict[uuid.UUID, Call] = {}
    for call in (await session.execute(
        select(Call).where(Call.campaign_id == campaign_id, Call.candidate_id.in_(ids))
        .order_by(Call.candidate_id, Call.created_at.desc())
    )).scalars():
        last_call.setdefault(call.candidate_id, call)

    out = []
    for r in rows:
        item = CampaignCandidateOut.model_validate(r)
        lc = last_call.get(r.candidate_id)
        out.append(item.model_copy(update={
            "calling_consent": consent.get(r.candidate_id, False),
            "last_call": LastCallOut.model_validate(lc) if lc else None,
        }))
    return out


def _not_eligible_reason(cc: CampaignCandidate, max_attempts: int, now: datetime,
                         tz: ZoneInfo) -> tuple[str, str] | None:
    def local(dt: datetime) -> str:
        return dt.astimezone(tz).strftime("%d %b, %I:%M %p").lstrip("0")

    if cc.status == CampaignCandidateStatus.CALLBACK_REQUESTED:
        if cc.callback_time and now < cc.callback_time - timedelta(minutes=10):
            return "callback_not_due", f"asked to be called back at {local(cc.callback_time)}"
        return None
    if cc.attempt_count >= max_attempts:
        return "max_attempts", f"all {max_attempts} call attempts used"
    if cc.next_attempt_at and now < cc.next_attempt_at:
        return "retry_too_soon", f"previous attempt failed; next try allowed after {local(cc.next_attempt_at)}"
    return None


async def start_campaign_calls(
    session_factory: async_sessionmaker[AsyncSession],
    organization_id: uuid.UUID,
    campaign_id: uuid.UUID,
    provider,
    *,
    candidate_ids: list[uuid.UUID] | None = None,
    limit: int = 25,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Recruiter-triggered: call eligible candidates (pending, or callback due).

    Every call goes through call_service.initiate_call, so consent, opt-out,
    calling hours, retry policy and the test-number allowlist all apply. The
    idempotency key is per candidate attempt: clicking twice never dials twice.
    """
    now = now or datetime.now(UTC)
    limit = max(1, min(limit, MAX_BATCH))
    # Fail fast on server setup problems (e.g. PUBLIC_BASE_URL missing) before touching anyone.
    try:
        build_call_urls(uuid.uuid4())
        await verify_public_url()
    except ProviderError as exc:
        raise PolicyViolation(f"HireVoice is not set up for real calls yet: {exc.message}",
                              code="not_configured") from exc
    async with session_factory() as s:
        campaign = await get_campaign(s, organization_id, campaign_id)
        if campaign.status != CampaignStatus.ACTIVE:
            raise PolicyViolation("Launch (or resume) the campaign before starting calls", code="campaign_inactive")
        assert_within_calling_hours(campaign, now)
        tz = ZoneInfo(campaign.timezone)
        # Everyone else in the campaign, so the result can explain who wasn't called and why.
        other_q = (
            select(CampaignCandidate.status, func.count())
            .where(CampaignCandidate.campaign_id == campaign_id,
                   CampaignCandidate.status.not_in([CampaignCandidateStatus.PENDING,
                                                    CampaignCandidateStatus.CALLBACK_REQUESTED]))
            .group_by(CampaignCandidate.status)
        )
        if candidate_ids:
            other_q = other_q.where(CampaignCandidate.candidate_id.in_(candidate_ids))
        not_callable = {st.value: n for st, n in (await s.execute(other_q)).all()}
        q = (
            select(CampaignCandidate, Candidate)
            .join(Candidate, Candidate.id == CampaignCandidate.candidate_id)
            .where(CampaignCandidate.campaign_id == campaign_id,
                   CampaignCandidate.status.in_([CampaignCandidateStatus.PENDING,
                                                 CampaignCandidateStatus.CALLBACK_REQUESTED]),
                   Candidate.opted_out.is_(False), Candidate.anonymized_at.is_(None))
            .order_by(CampaignCandidate.created_at)
        )
        if candidate_ids:
            q = q.where(CampaignCandidate.candidate_id.in_(candidate_ids))
        rows = (await s.execute(q)).all()
        max_attempts = campaign.max_attempts_per_candidate
        # Check consent BEFORE choosing the batch, so batch slots go to callable people.
        consent = await calling_consent_map(s, [cand.id for _, cand in rows], now)

    skipped: list[dict[str, Any]] = []
    eligible: list[tuple[CampaignCandidate, Candidate]] = []
    for cc, cand in rows:
        if not consent.get(cand.id, False):
            skipped.append({"candidate_id": str(cand.id), "name": cand.full_name, "code": "no_consent",
                            "reason": "no valid calling consent on record"})
            continue
        reason = _not_eligible_reason(cc, max_attempts, now, tz)
        if reason:
            skipped.append({"candidate_id": str(cand.id), "name": cand.full_name, "code": reason[0], "reason": reason[1]})
        else:
            eligible.append((cc, cand))
    if candidate_ids:
        seen = {cand.id for _, cand in rows}
        skipped += [{"candidate_id": str(cid), "name": None, "code": "not_eligible",
                     "reason": "already called, completed, opted out, or not enrolled"}
                    for cid in candidate_ids if cid not in seen]

    batch, remaining = eligible[:limit], max(0, len(eligible) - limit)
    sem = asyncio.Semaphore(PARALLEL_DIALS)

    # The idempotency key is "this candidate's Nth call in this campaign", counted from
    # the calls that actually exist (not attempt_count, which can be reset), so a double
    # click maps to the same key while a genuinely new attempt always gets a fresh one.
    async with session_factory() as s:
        existing_calls = dict((await s.execute(
            select(Call.candidate_id, func.count()).where(
                Call.campaign_id == campaign_id, Call.candidate_id.in_([cand.id for _, cand in batch]))
            .group_by(Call.candidate_id))).all())

    async def dial(cc: CampaignCandidate, cand: Candidate) -> tuple[str, dict[str, Any]]:
        key = f"campaign:{campaign_id}:candidate:{cand.id}:call:{existing_calls.get(cand.id, 0) + 1}"
        async with sem, session_factory() as s:
            try:
                call, created = await call_service.initiate_call(s, organization_id, campaign_id, cand.id, key,
                                                                 provider, now=now)
                if not created:  # same request repeated (e.g. double click): nothing new was dialed
                    return "skipped", {"candidate_id": str(cand.id), "name": cand.full_name, "code": "already_started",
                                       "reason": "this call was already started", "call_id": str(call.id)}
                return "started", {"candidate_id": str(cand.id), "name": cand.full_name, "call_id": str(call.id),
                                   "status": call.status.value}
            except DomainError as exc:
                return "skipped", {"candidate_id": str(cand.id), "name": cand.full_name, "code": exc.code,
                                   "reason": exc.message}

    started: list[dict[str, Any]] = []
    for kind, item in await asyncio.gather(*(dial(cc, cand) for cc, cand in batch)):
        (started if kind == "started" else skipped).append(item)
    log.info("campaign calls started", extra={"campaign_id": str(campaign_id), "started": len(started),
                                              "skipped": len(skipped), "remaining": remaining})
    return {"started": started, "skipped": skipped, "remaining": remaining, "not_callable": not_callable}


async def list_campaign_calls(
    session: AsyncSession, organization_id: uuid.UUID, campaign_id: uuid.UUID, *, limit: int, offset: int
) -> tuple[list[dict[str, Any]], int]:
    await get_campaign(session, organization_id, campaign_id)
    total = (await session.execute(
        select(func.count()).select_from(Call).where(Call.campaign_id == campaign_id))).scalar_one()
    rows = (await session.execute(
        select(Call, Candidate.full_name).join(Candidate, Candidate.id == Call.candidate_id)
        .where(Call.campaign_id == campaign_id).order_by(Call.created_at.desc()).limit(limit).offset(offset)
    )).all()
    return [{"id": c.id, "candidate_id": c.candidate_id, "candidate_name": name, "status": c.status,
             "conversation_state": c.conversation_state, "outcome": c.outcome, "attempt_number": c.attempt_number,
             "duration_seconds": c.duration_seconds, "created_at": c.created_at} for c, name in rows], total


async def list_campaign_bookings(
    session: AsyncSession, organization_id: uuid.UUID, campaign_id: uuid.UUID
) -> list[dict[str, Any]]:
    await get_campaign(session, organization_id, campaign_id)
    rows = (await session.execute(
        select(InterviewBooking, Candidate.full_name, Candidate.email, InterviewSlot)
        .join(Candidate, Candidate.id == InterviewBooking.candidate_id)
        .join(InterviewSlot, InterviewSlot.id == InterviewBooking.slot_id)
        .where(InterviewBooking.campaign_id == campaign_id)
        .order_by(InterviewSlot.start_time)
    )).all()
    emails = await statuses_for_bookings(session, [b.id for b, *_ in rows])
    return [{"id": b.id, "slot_id": b.slot_id, "candidate_id": b.candidate_id, "candidate_name": name,
             "candidate_email": email, "status": b.status, "call_id": b.call_id, "start_time": slot.start_time,
             "end_time": slot.end_time, "interviewer_name": slot.interviewer_name,
             "interviewer_email": slot.interviewer_email, "emails": emails.get(b.id, [])}
            for b, name, email, slot in rows]

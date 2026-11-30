"""Interview email notifications (transactional outbox).

queue_*  -> called INSIDE the booking/cancellation transaction (no I/O).
dispatch_pending -> claims due rows, renders and sends them, records the result.
Triggered right after a booking commits (fast path) and by the worker every
pass (retries + anything missed). Claiming uses FOR UPDATE SKIP LOCKED, so two
senders never send the same email.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import get_settings
from app.core.logging import get_logger
from app.models import (
    Campaign,
    Candidate,
    EmailNotification,
    InterviewBooking,
    InterviewSlot,
    ScreeningAnswer,
    ScreeningQuestion,
)
from app.models.enums import AnswerConfidence, NotificationKind, NotificationStatus, RecipientRole
from app.notifications.email_sender import EmailSender, EmailSendError, get_email_sender
from app.notifications.templates import InterviewDetails, build_message

log = get_logger(__name__)

MAX_ATTEMPTS = 5
RETRY_DELAYS_MIN = [1, 5, 15, 60]          # after attempt 1, 2, 3, 4
STALE_CLAIM = timedelta(minutes=10)        # a sender that crashed mid-send
_background: set[asyncio.Task] = set()


def _now() -> datetime:
    return datetime.now(UTC)


async def queue_interview_emails(
    session: AsyncSession, booking: InterviewBooking, slot: InterviewSlot, candidate: Candidate,
    kind: NotificationKind,
) -> None:
    """Add outbox rows for candidate + interviewer. Call before the transaction commits."""
    for role, email in ((RecipientRole.CANDIDATE, candidate.email), (RecipientRole.INTERVIEWER, slot.interviewer_email)):
        values: dict[str, Any] = dict(id=uuid.uuid4(), booking_id=booking.id, kind=kind, recipient_role=role,
                                      recipient_email=email, attempts=0, next_attempt_at=_now())
        if email:
            values["status"] = NotificationStatus.PENDING
        else:
            values.update(status=NotificationStatus.SKIPPED,
                          last_error=f"no {role.value} email address on file")
        await session.execute(pg_insert(EmailNotification).values(**values)
                              .on_conflict_do_nothing(constraint="uq_email_notifications_booking_id_kind_recipient_role"))


async def _details(session: AsyncSession, booking_id: uuid.UUID, kind: NotificationKind) -> InterviewDetails:
    booking = await session.get(InterviewBooking, booking_id)
    slot = await session.get(InterviewSlot, booking.slot_id)
    campaign = await session.get(Campaign, booking.campaign_id)
    candidate = await session.get(Candidate, booking.candidate_id)
    highlights = [
        (q.question_text, a.answer_text or str(a.normalized_value))
        for q, a in (await session.execute(
            select(ScreeningQuestion, ScreeningAnswer)
            .join(ScreeningAnswer, ScreeningAnswer.question_id == ScreeningQuestion.id)
            .where(ScreeningAnswer.campaign_id == booking.campaign_id,
                   ScreeningAnswer.candidate_id == booking.candidate_id,
                   ScreeningAnswer.confidence == AnswerConfidence.CONFIRMED)
            .order_by(ScreeningQuestion.position))).all()
    ]
    s = get_settings()
    base = (s.dashboard_url or s.public_base_url or "http://localhost:8000").rstrip("/")
    return InterviewDetails(
        booking_id=str(booking.id), kind=kind, company_name=campaign.company_name, job_title=campaign.job_title,
        timezone=campaign.timezone, start_time=slot.start_time, end_time=slot.end_time,
        candidate_name=candidate.full_name, candidate_email=candidate.email, candidate_phone=candidate.phone_number,
        interviewer_name=slot.interviewer_name, interviewer_email=slot.interviewer_email,
        location_or_link=slot.location_or_link,
        sequence=1 if kind == NotificationKind.INTERVIEW_CANCELLED else 0,
        screening_highlights=highlights,
        call_url=f"{base}/ui/#call/{booking.call_id}" if booking.call_id else None,
    )


async def _claim(session: AsyncSession, *, booking_id: uuid.UUID | None, limit: int) -> list[EmailNotification]:
    now = _now()
    q = (
        select(EmailNotification.id)
        .where(or_(
            (EmailNotification.status == NotificationStatus.PENDING) & (EmailNotification.next_attempt_at <= now),
            (EmailNotification.status == NotificationStatus.SENDING) & (EmailNotification.claimed_at < now - STALE_CLAIM),
        ))
        .order_by(EmailNotification.next_attempt_at).limit(limit).with_for_update(skip_locked=True)
    )
    if booking_id:
        q = q.where(EmailNotification.booking_id == booking_id)
    ids = list((await session.execute(q)).scalars())
    if not ids:
        await session.commit()
        return []
    rows = list((await session.execute(
        update(EmailNotification).where(EmailNotification.id.in_(ids))
        .values(status=NotificationStatus.SENDING, claimed_at=now, attempts=EmailNotification.attempts + 1)
        .returning(EmailNotification))).scalars())
    await session.commit()
    return rows


async def dispatch_pending(
    session_factory: async_sessionmaker[AsyncSession], *, booking_id: uuid.UUID | None = None,
    limit: int = 50, sender: EmailSender | None = None,
) -> dict[str, int]:
    sender = sender or get_email_sender()
    s = get_settings()
    result = {"sent": 0, "retry": 0, "failed": 0}
    async with session_factory() as session:
        claimed = await _claim(session, booking_id=booking_id, limit=limit)
        for n in claimed:
            try:
                details = await _details(session, n.booking_id, n.kind)
                msg = build_message(details, n.recipient_role, n.recipient_email, sender=s.email_from,
                                    reply_to=s.email_reply_to)
                await sender.send(msg)
                n.status, n.sent_at, n.last_error = NotificationStatus.SENT, _now(), None
                result["sent"] += 1
            except Exception as exc:  # noqa: BLE001 - record every failure on the row
                permanent = isinstance(exc, EmailSendError) and exc.permanent
                n.last_error = str(exc)[:1000]
                if permanent or n.attempts >= MAX_ATTEMPTS:
                    n.status = NotificationStatus.FAILED
                    result["failed"] += 1
                else:
                    n.status = NotificationStatus.PENDING
                    n.next_attempt_at = _now() + timedelta(minutes=RETRY_DELAYS_MIN[min(n.attempts, len(RETRY_DELAYS_MIN)) - 1])
                    result["retry"] += 1
                log.warning("interview email not sent", extra={"notification_id": str(n.id), "role": n.recipient_role.value,
                                                               "attempt": n.attempts, "error": n.last_error})
            await session.commit()
    if claimed:
        log.info("interview emails processed", extra=result)
    return result


def dispatch_soon(session_factory: async_sessionmaker[AsyncSession], booking_id: uuid.UUID) -> None:
    """Fire-and-forget send right after a booking commits; the worker retries anything that fails."""
    async def run() -> None:
        try:
            await dispatch_pending(session_factory, booking_id=booking_id)
        except Exception:  # noqa: BLE001
            log.exception("background email dispatch failed (worker will retry)")
    task = asyncio.create_task(run())
    _background.add(task)
    task.add_done_callback(_background.discard)


async def requeue(session: AsyncSession, booking_id: uuid.UUID) -> int:
    """Resend: reset this booking's failed/skipped/sent emails of its CURRENT kind to pending
    (refreshing recipient addresses in case they were added or corrected)."""
    booking = await session.get(InterviewBooking, booking_id)
    slot = await session.get(InterviewSlot, booking.slot_id)
    candidate = await session.get(Candidate, booking.candidate_id)
    kind = NotificationKind.INTERVIEW_CANCELLED if booking.status.value == "cancelled" else NotificationKind.INTERVIEW_BOOKED
    await queue_interview_emails(session, booking, slot, candidate, kind)  # creates rows if missing
    count = 0
    for n in (await session.execute(select(EmailNotification).where(
            EmailNotification.booking_id == booking_id, EmailNotification.kind == kind).with_for_update())).scalars():
        email = candidate.email if n.recipient_role == RecipientRole.CANDIDATE else slot.interviewer_email
        if n.status == NotificationStatus.SENDING:
            continue
        n.recipient_email = email
        if email:
            n.status, n.attempts, n.next_attempt_at, n.last_error, n.sent_at = (
                NotificationStatus.PENDING, 0, _now(), None, None)
            count += 1
        else:
            n.status, n.last_error = NotificationStatus.SKIPPED, f"no {n.recipient_role.value} email address on file"
    await session.commit()
    return count


async def statuses_for_bookings(session: AsyncSession, booking_ids: list[uuid.UUID]) -> dict[uuid.UUID, list[dict]]:
    out: dict[uuid.UUID, list[dict]] = {}
    if not booking_ids:
        return out
    for n in (await session.execute(select(EmailNotification).where(EmailNotification.booking_id.in_(booking_ids))
                                    .order_by(EmailNotification.created_at))).scalars():
        out.setdefault(n.booking_id, []).append({
            "kind": n.kind.value, "recipient_role": n.recipient_role.value, "recipient_email": n.recipient_email,
            "status": n.status.value, "attempts": n.attempts, "last_error": n.last_error,
            "sent_at": n.sent_at.isoformat() if n.sent_at else None})
    return out

"""Interview slots and transactional, double-booking-safe reservations.

Concurrency guarantees:
* The slot row is locked (SELECT ... FOR UPDATE) and availability re-checked
  inside the same transaction, so two candidates can't take the last seat.
* A partial unique index allows only ONE confirmed booking per candidate per
  campaign, so the same candidate can't hold two slots even under a race.
* CHECK (booked_count <= capacity) is the database's last line of defence.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.errors import ConflictError, NotFoundError, PolicyViolation
from app.models import Campaign, Candidate, InterviewBooking, InterviewSlot
from app.models.enums import BookingStatus, NotificationKind, SlotStatus
from app.schemas.interview import InterviewSlotIn
from app.services.notification_service import queue_interview_emails

MAX_RANGE_DAYS = 60


def _now() -> datetime:
    return datetime.now(UTC)


async def create_slots(session: AsyncSession, campaign: Campaign, slots: list[InterviewSlotIn]) -> list[InterviewSlot]:
    rows = [InterviewSlot(campaign_id=campaign.id, **s.model_dump()) for s in slots]
    session.add_all(rows)
    await session.commit()
    return rows


def resolve_date_range(
    campaign_tz: str, start: date | None, end: date | None, *, now: datetime | None = None
) -> tuple[datetime, datetime]:
    """Inclusive local dates -> [utc_start, utc_end). Defaults to next 14 days."""
    tz = ZoneInfo(campaign_tz)
    now = now or _now()
    today = now.astimezone(tz).date()
    start = start or today
    end = end or (start + timedelta(days=13))
    if end < start:
        raise PolicyViolation("end date is before start date", code="bad_date_range")
    if (end - start).days > MAX_RANGE_DAYS:
        raise PolicyViolation(f"date range too large (max {MAX_RANGE_DAYS} days)", code="bad_date_range")
    lo = datetime.combine(start, time.min, tz)
    hi = datetime.combine(end + timedelta(days=1), time.min, tz)
    return max(lo, now), hi


async def list_slots(
    session: AsyncSession, campaign_id: uuid.UUID, start_utc: datetime, end_utc: datetime,
    *, available_only: bool = True, limit: int = 200,
) -> list[InterviewSlot]:
    where = [InterviewSlot.campaign_id == campaign_id, InterviewSlot.start_time >= start_utc,
             InterviewSlot.start_time < end_utc]
    if available_only:
        where += [InterviewSlot.status == SlotStatus.OPEN, InterviewSlot.booked_count < InterviewSlot.capacity]
    return list(
        (await session.execute(select(InterviewSlot).where(*where).order_by(InterviewSlot.start_time).limit(limit)))
        .scalars().all()
    )


async def book_interview(
    session: AsyncSession,
    *,
    campaign_id: uuid.UUID,
    candidate_id: uuid.UUID,
    slot_id: uuid.UUID,
    call_id: uuid.UUID | None = None,
    idempotency_key: str | None = None,
    now: datetime | None = None,
) -> InterviewBooking:
    """Reserve a slot. Commits on success. Idempotent for the same
    candidate+slot (returns the existing booking)."""
    now = now or _now()
    if idempotency_key:
        prior = (
            await session.execute(select(InterviewBooking).where(InterviewBooking.idempotency_key == idempotency_key))
        ).scalar_one_or_none()
        if prior is not None:
            if prior.candidate_id != candidate_id or prior.slot_id != slot_id:
                raise ConflictError("idempotency key already used for a different booking")
            return await _load(session, prior.id)

    candidate = await session.get(Candidate, candidate_id)
    if candidate is None:
        raise NotFoundError("candidate not found")

    # Lock the slot row: concurrent bookings of this slot are serialized here.
    slot = (
        await session.execute(select(InterviewSlot).where(InterviewSlot.id == slot_id).with_for_update())
    ).scalar_one_or_none()
    if slot is None or slot.campaign_id != campaign_id:
        raise NotFoundError("interview slot not found for this campaign")

    existing = (
        await session.execute(
            select(InterviewBooking).where(
                InterviewBooking.campaign_id == campaign_id,
                InterviewBooking.candidate_id == candidate_id,
                InterviewBooking.status == BookingStatus.CONFIRMED,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        existing_id, existing_slot = existing.id, existing.slot_id  # read before rollback expires them
        await session.rollback()
        if existing_slot == slot_id:
            return await _load(session, existing_id)  # same request repeated
        raise ConflictError("candidate already has a confirmed interview for this campaign", code="already_booked")

    # Re-check availability under the lock.
    if slot.status != SlotStatus.OPEN or slot.booked_count >= slot.capacity:
        await session.rollback()
        raise ConflictError("this interview slot is no longer available", code="slot_unavailable")
    if slot.start_time <= now:
        await session.rollback()
        raise ConflictError("this interview slot is in the past", code="slot_unavailable")

    booking = InterviewBooking(slot_id=slot.id, campaign_id=campaign_id, candidate_id=candidate_id,
                               call_id=call_id, idempotency_key=idempotency_key)
    session.add(booking)
    slot.booked_count += 1
    if slot.booked_count >= slot.capacity:
        slot.status = SlotStatus.FULL
    try:
        await session.flush()  # assigns booking.id; raises on the per-candidate unique index
        # Confirmation emails are queued in the SAME transaction (outbox): they exist
        # if and only if the booking does.
        await queue_interview_emails(session, booking, slot, candidate, NotificationKind.INTERVIEW_BOOKED)
        await session.commit()
    except IntegrityError as exc:
        # Lost a race on the per-candidate unique index (same candidate, two slots).
        await session.rollback()
        raise ConflictError("candidate already has a confirmed interview for this campaign",
                            code="already_booked") from exc
    return await _load(session, booking.id)


async def cancel_booking(session: AsyncSession, booking_id: uuid.UUID) -> InterviewBooking:
    booking = await session.get(InterviewBooking, booking_id, with_for_update=True)
    if booking is None:
        raise NotFoundError("booking not found")
    if booking.status == BookingStatus.CONFIRMED:
        slot = await session.get(InterviewSlot, booking.slot_id, with_for_update=True)
        slot.booked_count = max(0, slot.booked_count - 1)
        if slot.status == SlotStatus.FULL and slot.booked_count < slot.capacity:
            slot.status = SlotStatus.OPEN
        booking.status = BookingStatus.CANCELLED
        booking.cancelled_at = _now()
        candidate = await session.get(Candidate, booking.candidate_id)
        await queue_interview_emails(session, booking, slot, candidate, NotificationKind.INTERVIEW_CANCELLED)
        await session.commit()
    return await _load(session, booking_id)


async def _load(session: AsyncSession, booking_id: uuid.UUID) -> InterviewBooking:
    return (
        await session.execute(
            select(InterviewBooking)
            .options(selectinload(InterviewBooking.slot))
            .where(InterviewBooking.id == booking_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()

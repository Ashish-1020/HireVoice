"""Interview availability and double-booking prevention (real concurrency)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.core.errors import ConflictError
from app.models import InterviewBooking, InterviewSlot
from app.models.enums import BookingStatus, SlotStatus
from app.services import interview_service
from tests.factories import create_campaign, create_candidate, create_slots


@pytest.fixture
async def world(session_factory, org):
    async with session_factory() as s:
        campaign = await create_campaign(s, org.id)
        a = await create_candidate(s, org.id, campaign_id=campaign.id, full_name="A")
        b = await create_candidate(s, org.id, campaign_id=campaign.id, full_name="B")
        slots = await create_slots(s, campaign.id, 3)
    return campaign, a, b, slots


async def book(sf, campaign, cand, slot, **kw):
    async with sf() as s:
        return await interview_service.book_interview(s, campaign_id=campaign.id, candidate_id=cand.id,
                                                      slot_id=slot.id, **kw)


async def test_availability_listing(session_factory, world) -> None:
    campaign, a, _, slots = world
    async with session_factory() as s:
        start, end = interview_service.resolve_date_range(campaign.timezone, None, None)
        assert len(await interview_service.list_slots(s, campaign.id, start, end)) == 3
    await book(session_factory, campaign, a, slots[0])
    async with session_factory() as s:
        listed = await interview_service.list_slots(s, campaign.id, start, end)
        assert [x.id for x in listed] == [slots[1].id, slots[2].id]  # full slot hidden
        everything = await interview_service.list_slots(s, campaign.id, start, end, available_only=False)
        assert len(everything) == 3


async def test_date_range_validation(world) -> None:
    from datetime import date

    from app.core.errors import PolicyViolation
    with pytest.raises(PolicyViolation):
        interview_service.resolve_date_range("Asia/Kolkata", date(2030, 1, 10), date(2030, 1, 1))
    with pytest.raises(PolicyViolation):
        interview_service.resolve_date_range("Asia/Kolkata", date(2030, 1, 1), date(2030, 6, 1))


async def test_concurrent_booking_of_last_seat(session_factory, world) -> None:
    """Two candidates race for a capacity-1 slot: exactly one wins."""
    campaign, a, b, slots = world
    results = await asyncio.gather(book(session_factory, campaign, a, slots[0]),
                                   book(session_factory, campaign, b, slots[0]), return_exceptions=True)
    wins = [r for r in results if isinstance(r, InterviewBooking)]
    losses = [r for r in results if isinstance(r, ConflictError)]
    assert len(wins) == 1 and len(losses) == 1 and losses[0].code == "slot_unavailable"
    async with session_factory() as s:
        slot = await s.get(InterviewSlot, slots[0].id)
        assert slot.booked_count == 1 and slot.status == SlotStatus.FULL


async def test_same_candidate_cannot_hold_two_slots_even_concurrently(session_factory, world) -> None:
    campaign, a, _, slots = world
    results = await asyncio.gather(book(session_factory, campaign, a, slots[1]),
                                   book(session_factory, campaign, a, slots[2]), return_exceptions=True)
    assert sum(isinstance(r, InterviewBooking) for r in results) == 1
    assert sum(isinstance(r, ConflictError) for r in results) == 1
    async with session_factory() as s:
        confirmed = (await s.execute(select(InterviewBooking).where(
            InterviewBooking.candidate_id == a.id, InterviewBooking.status == BookingStatus.CONFIRMED))).scalars().all()
        assert len(confirmed) == 1
        counts = sorted([(await s.get(InterviewSlot, x.id)).booked_count for x in slots[1:]])
        assert counts == [0, 1]  # the loser's seat was rolled back


async def test_capacity_greater_than_one(session_factory, org) -> None:
    async with session_factory() as s:
        campaign = await create_campaign(s, org.id)
        cands = [await create_candidate(s, org.id, campaign_id=campaign.id, full_name=f"C{i}") for i in range(4)]
        (slot,) = await create_slots(s, campaign.id, 1, capacity=3)
    results = await asyncio.gather(*(book(session_factory, campaign, c, slot) for c in cands), return_exceptions=True)
    assert sum(isinstance(r, InterviewBooking) for r in results) == 3
    async with session_factory() as s:
        assert (await s.get(InterviewSlot, slot.id)).booked_count == 3


async def test_idempotent_and_repeat_booking(session_factory, world) -> None:
    campaign, a, _, slots = world
    first = await book(session_factory, campaign, a, slots[0], idempotency_key="book-key-123")
    again = await book(session_factory, campaign, a, slots[0], idempotency_key="book-key-123")
    same_slot = await book(session_factory, campaign, a, slots[0])
    assert first.id == again.id == same_slot.id
    with pytest.raises(ConflictError):
        await book(session_factory, campaign, a, slots[1], idempotency_key="book-key-123")


async def test_cancel_frees_seat(session_factory, world) -> None:
    campaign, a, b, slots = world
    booking = await book(session_factory, campaign, a, slots[0])
    async with session_factory() as s:
        cancelled = await interview_service.cancel_booking(s, booking.id)
        assert cancelled.status == BookingStatus.CANCELLED
    second = await book(session_factory, campaign, b, slots[0])
    assert second.status == BookingStatus.CONFIRMED


async def test_past_slot_cannot_be_booked(session_factory, world) -> None:
    campaign, a, _, _ = world
    async with session_factory() as s:
        past = InterviewSlot(campaign_id=campaign.id, start_time=datetime.now(UTC) - timedelta(hours=2),
                             end_time=datetime.now(UTC) - timedelta(hours=1))
        s.add(past)
        await s.commit()
    with pytest.raises(ConflictError):
        await book(session_factory, campaign, a, past)

from __future__ import annotations

import uuid
from datetime import date

from fastapi import APIRouter, Query, Response, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import CurrentUser, DbSession, reader, writer
from app.core.errors import NotFoundError
from app.database.session import get_session_factory
from app.models import InterviewBooking, InterviewSlot
from app.models.enums import BookingStatus
from app.schemas.interview import BookingOut, BookingRequest, InterviewSlotOut, InterviewSlotsCreate
from app.services import analytics_service, campaign_service, interview_service, notification_service
from app.services.candidate_service import get_candidate

campaign_router = APIRouter(prefix="/campaigns", tags=["interviews"])
router = APIRouter(prefix="/interviews", tags=["interviews"])


@campaign_router.post("/{campaign_id}/interview-slots", response_model=list[InterviewSlotOut],
                      status_code=status.HTTP_201_CREATED)
async def create_slots(campaign_id: uuid.UUID, req: InterviewSlotsCreate, user: CurrentUser = writer,
                       session: AsyncSession = DbSession):
    campaign = await campaign_service.get_campaign(session, user.organization_id, campaign_id)
    return await interview_service.create_slots(session, campaign, req.slots)


@campaign_router.get("/{campaign_id}/interview-slots", response_model=list[InterviewSlotOut])
async def list_slots(
    campaign_id: uuid.UUID,
    start_date: date | None = Query(default=None, description="campaign-local date, inclusive"),
    end_date: date | None = Query(default=None, description="campaign-local date, inclusive"),
    available_only: bool = True,
    user: CurrentUser = reader,
    session: AsyncSession = DbSession,
):
    campaign = await campaign_service.get_campaign(session, user.organization_id, campaign_id)
    start, end = interview_service.resolve_date_range(campaign.timezone, start_date, end_date)
    return await interview_service.list_slots(session, campaign.id, start, end, available_only=available_only)


@campaign_router.get("/{campaign_id}/analytics")
async def analytics(campaign_id: uuid.UUID, user: CurrentUser = reader, session: AsyncSession = DbSession):
    await campaign_service.get_campaign(session, user.organization_id, campaign_id)
    return await analytics_service.campaign_analytics(session, campaign_id)


@router.post("/book", response_model=BookingOut)
async def book(req: BookingRequest, response: Response, user: CurrentUser = writer,
               session: AsyncSession = DbSession):
    """Book on behalf of a candidate (recruiter action). Same guarantees as the agent's tool."""
    await get_candidate(session, user.organization_id, req.candidate_id)
    slot = await session.get(InterviewSlot, req.slot_id)
    if slot is None:
        raise NotFoundError("interview slot not found")
    campaign = await campaign_service.get_campaign(session, user.organization_id, slot.campaign_id)
    before = (await session.execute(select(InterviewBooking.id).where(
        InterviewBooking.candidate_id == req.candidate_id, InterviewBooking.slot_id == req.slot_id,
        InterviewBooking.status == BookingStatus.CONFIRMED))).scalar_one_or_none()
    booking = await interview_service.book_interview(
        session, campaign_id=campaign.id, candidate_id=req.candidate_id, slot_id=req.slot_id,
        idempotency_key=req.idempotency_key,
    )
    notification_service.dispatch_soon(get_session_factory(), booking.id)  # confirmation emails
    response.status_code = status.HTTP_200_OK if before else status.HTTP_201_CREATED
    return booking


async def _booking_in_org(session: AsyncSession, user: CurrentUser, booking_id: uuid.UUID) -> InterviewBooking:
    booking = await session.get(InterviewBooking, booking_id)
    if booking is None:
        raise NotFoundError("booking not found")
    await campaign_service.get_campaign(session, user.organization_id, booking.campaign_id)
    return booking


@router.post("/{booking_id}/cancel", response_model=BookingOut)
async def cancel(booking_id: uuid.UUID, user: CurrentUser = writer, session: AsyncSession = DbSession):
    await _booking_in_org(session, user, booking_id)
    booking = await interview_service.cancel_booking(session, booking_id)
    notification_service.dispatch_soon(get_session_factory(), booking.id)  # cancellation emails
    return booking


@router.post("/{booking_id}/resend-emails")
async def resend_emails(booking_id: uuid.UUID, user: CurrentUser = writer, session: AsyncSession = DbSession) -> dict:
    """Send this booking's confirmation (or cancellation) emails again, using the current
    candidate and interviewer addresses."""
    await _booking_in_org(session, user, booking_id)
    queued = await notification_service.requeue(session, booking_id)
    result = await notification_service.dispatch_pending(get_session_factory(), booking_id=booking_id)
    emails = (await notification_service.statuses_for_bookings(session, [booking_id])).get(booking_id, [])
    return {"queued": queued, **result, "emails": emails}

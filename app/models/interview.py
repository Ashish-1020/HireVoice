from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String, Text, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database.base import Base, TimestampMixin, UUIDPrimaryKeyMixin
from app.models.enums import BookingStatus, SlotStatus, enum_type

if TYPE_CHECKING:
    from app.models.campaign import Campaign
    from app.models.candidate import Candidate


class InterviewSlot(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "interview_slots"
    __table_args__ = (
        Index("ix_interview_slots_campaign_start", "campaign_id", "start_time"),
        CheckConstraint("end_time > start_time", name="end_after_start"),
        CheckConstraint("capacity >= 1", name="capacity_positive"),
        # Last line of defence against overbooking (bookings also lock the row).
        CheckConstraint("booked_count >= 0 AND booked_count <= capacity", name="booked_within_capacity"),
    )

    campaign_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("campaigns.id", ondelete="CASCADE"), nullable=False
    )
    start_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    end_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    interviewer_name: Mapped[str | None] = mapped_column(String(200))
    # Receives the booking confirmation + calendar invite.
    interviewer_email: Mapped[str | None] = mapped_column(String(320))
    location_or_link: Mapped[str | None] = mapped_column(Text)
    capacity: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("1"))
    booked_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    status: Mapped[SlotStatus] = mapped_column(enum_type(SlotStatus), nullable=False, default=SlotStatus.OPEN)

    campaign: Mapped[Campaign] = relationship(back_populates="interview_slots")
    bookings: Mapped[list[InterviewBooking]] = relationship(back_populates="slot")


class InterviewBooking(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "interview_bookings"
    __table_args__ = (
        # A candidate may hold at most one confirmed booking per campaign.
        Index(
            "uq_interview_bookings_active_candidate_campaign",
            "campaign_id",
            "candidate_id",
            unique=True,
            postgresql_where=text("status = 'confirmed'"),
        ),
        Index("ix_interview_bookings_slot", "slot_id"),
    )

    slot_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("interview_slots.id", ondelete="CASCADE"), nullable=False
    )
    campaign_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("campaigns.id", ondelete="CASCADE"), nullable=False
    )
    candidate_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("candidates.id", ondelete="CASCADE"), nullable=False, index=True
    )
    call_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("calls.id", ondelete="SET NULL"))
    status: Mapped[BookingStatus] = mapped_column(
        enum_type(BookingStatus), nullable=False, default=BookingStatus.CONFIRMED
    )
    idempotency_key: Mapped[str | None] = mapped_column(String(128), unique=True)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    slot: Mapped[InterviewSlot] = relationship(back_populates="bookings")
    candidate: Mapped[Candidate] = relationship()

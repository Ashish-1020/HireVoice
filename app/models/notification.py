from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base, TimestampMixin, UUIDPrimaryKeyMixin
from app.models.enums import NotificationKind, NotificationStatus, RecipientRole, enum_type


class EmailNotification(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Transactional outbox for interview emails.

    Rows are written in the SAME transaction as the booking (or cancellation),
    so an email can never be lost or sent for a booking that rolled back. A
    sender claims pending rows, sends, and records the result; failures are
    retried with backoff. Unique per (booking, kind, recipient role) so the
    same email is never queued twice.
    """

    __tablename__ = "email_notifications"
    __table_args__ = (
        UniqueConstraint("booking_id", "kind", "recipient_role"),
        Index("ix_email_notifications_due", "status", "next_attempt_at"),
    )

    booking_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("interview_bookings.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[NotificationKind] = mapped_column(enum_type(NotificationKind), nullable=False)
    recipient_role: Mapped[RecipientRole] = mapped_column(enum_type(RecipientRole), nullable=False)
    recipient_email: Mapped[str | None] = mapped_column(String(320))
    status: Mapped[NotificationStatus] = mapped_column(
        enum_type(NotificationStatus), nullable=False, default=NotificationStatus.PENDING
    )
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    next_attempt_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)

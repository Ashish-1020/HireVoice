from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, String, Text, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base, UUIDPrimaryKeyMixin
from app.models.enums import TelephonyProvider, WebhookProcessingStatus, enum_type


class WebhookEvent(UUIDPrimaryKeyMixin, Base):
    """Every inbound provider webhook, stored before processing.

    The (provider, idempotency_key) unique constraint makes redelivered events
    a no-op: insert fails -> event already handled.
    """

    __tablename__ = "webhook_events"
    __table_args__ = (
        UniqueConstraint("provider", "idempotency_key"),
        Index("ix_webhook_events_status_received", "processing_status", "received_at"),
    )

    provider: Mapped[TelephonyProvider] = mapped_column(enum_type(TelephonyProvider), nullable=False)
    event_type: Mapped[str] = mapped_column(String(100), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(255), nullable=False)
    provider_call_id: Mapped[str | None] = mapped_column(String(128), index=True)
    call_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("calls.id", ondelete="SET NULL"), index=True
    )
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    signature_valid: Mapped[bool | None] = mapped_column(Boolean)
    processing_status: Mapped[WebhookProcessingStatus] = mapped_column(
        enum_type(WebhookProcessingStatus), nullable=False, default=WebhookProcessingStatus.RECEIVED
    )
    error: Mapped[str | None] = mapped_column(Text)
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

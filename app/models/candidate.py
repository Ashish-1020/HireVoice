from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database.base import Base, TimestampMixin, UUIDPrimaryKeyMixin
from app.models.enums import (
    CallbackStatus,
    CampaignCandidateStatus,
    ConsentSource,
    ConsentStatus,
    ConsentType,
    enum_type,
)

if TYPE_CHECKING:
    from app.models.campaign import Campaign
    from app.models.organization import Organization


class Candidate(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "candidates"
    __table_args__ = (
        UniqueConstraint("organization_id", "phone_number"),
        CheckConstraint("phone_number ~ '^\\+[1-9][0-9]{7,14}$'", name="phone_e164"),
        Index("ix_candidates_org_opted_out", "organization_id", "opted_out"),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    full_name: Mapped[str] = mapped_column(String(200), nullable=False)
    phone_number: Mapped[str] = mapped_column(String(20), nullable=False)  # E.164
    email: Mapped[str | None] = mapped_column(String(320))
    current_location: Mapped[str | None] = mapped_column(String(200))
    current_company: Mapped[str | None] = mapped_column(String(200))
    total_experience_years: Mapped[Decimal | None] = mapped_column(Numeric(4, 1))
    skills: Mapped[list[str]] = mapped_column(JSONB, nullable=False, server_default=text("'[]'::jsonb"))
    external_ref: Mapped[str | None] = mapped_column(String(100))
    notes: Mapped[str | None] = mapped_column(Text)

    # Global do-not-call flag for this organization.
    opted_out: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    opted_out_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Set when personal data has been purged under the retention policy.
    anonymized_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    organization: Mapped[Organization] = relationship(back_populates="candidates")
    campaign_links: Mapped[list[CampaignCandidate]] = relationship(back_populates="candidate")
    consents: Mapped[list[CandidateConsent]] = relationship(
        back_populates="candidate", cascade="all, delete-orphan"
    )


class CampaignCandidate(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A candidate enrolled in a campaign, with per-campaign progress."""

    __tablename__ = "campaign_candidates"
    __table_args__ = (
        UniqueConstraint("campaign_id", "candidate_id"),
        Index("ix_campaign_candidates_campaign_status", "campaign_id", "status"),
        Index("ix_campaign_candidates_next_attempt", "next_attempt_at"),
        CheckConstraint("attempt_count >= 0", name="attempt_count_non_negative"),
    )

    campaign_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("campaigns.id", ondelete="CASCADE"), nullable=False
    )
    candidate_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("candidates.id", ondelete="CASCADE"), nullable=False, index=True
    )
    status: Mapped[CampaignCandidateStatus] = mapped_column(
        enum_type(CampaignCandidateStatus), nullable=False, default=CampaignCandidateStatus.PENDING
    )
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Structured, human-reviewable screening result (no automated rejection).
    screening_result: Mapped[dict[str, Any] | None] = mapped_column(JSONB)

    # Callback request captured by the agent.
    callback_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    callback_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    callback_status: Mapped[CallbackStatus | None] = mapped_column(enum_type(CallbackStatus))

    campaign: Mapped[Campaign] = relationship(back_populates="campaign_candidates")
    candidate: Mapped[Candidate] = relationship(back_populates="campaign_links")


class CandidateConsent(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Auditable consent records. Latest row per (candidate, type) is authoritative."""

    __tablename__ = "candidate_consents"
    __table_args__ = (
        Index("ix_candidate_consents_candidate_type", "candidate_id", "consent_type", "created_at"),
    )

    candidate_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("candidates.id", ondelete="CASCADE"), nullable=False
    )
    consent_type: Mapped[ConsentType] = mapped_column(enum_type(ConsentType), nullable=False)
    status: Mapped[ConsentStatus] = mapped_column(enum_type(ConsentStatus), nullable=False)
    source: Mapped[ConsentSource] = mapped_column(enum_type(ConsentSource), nullable=False)
    evidence: Mapped[str | None] = mapped_column(Text)  # e.g. form submission id, call id
    recorded_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    effective_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    candidate: Mapped[Candidate] = relationship(back_populates="consents")

from __future__ import annotations

import uuid
from datetime import time
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    Time,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database.base import Base, TimestampMixin, UUIDPrimaryKeyMixin
from app.models.enums import AnswerType, CampaignStatus, enum_type

if TYPE_CHECKING:
    from app.models.candidate import CampaignCandidate
    from app.models.interview import InterviewSlot
    from app.models.organization import Organization, User


class Campaign(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "campaigns"
    __table_args__ = (
        Index("ix_campaigns_org_status", "organization_id", "status"),
        CheckConstraint("max_call_duration_seconds BETWEEN 60 AND 3600", name="max_call_duration_range"),
        CheckConstraint("max_attempts_per_candidate BETWEEN 1 AND 10", name="max_attempts_range"),
        CheckConstraint("calling_window_start < calling_window_end", name="calling_window_order"),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    status: Mapped[CampaignStatus] = mapped_column(
        enum_type(CampaignStatus), nullable=False, default=CampaignStatus.DRAFT
    )

    # ---- Company / job information (the agent may only state what is here) ----
    company_name: Mapped[str] = mapped_column(String(200), nullable=False)
    company_introduction: Mapped[str] = mapped_column(Text, nullable=False)
    job_title: Mapped[str] = mapped_column(String(200), nullable=False)
    job_description: Mapped[str] = mapped_column(Text, nullable=False)
    job_location: Mapped[str | None] = mapped_column(String(300))
    # Free text so it can express "INR 6-8 LPA", "Stipend 20k/month", or be withheld (NULL).
    compensation_info: Mapped[str | None] = mapped_column(Text)
    required_skills: Mapped[list[str]] = mapped_column(JSONB, nullable=False, server_default=text("'[]'::jsonb"))
    eligibility_requirements: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    min_experience_years: Mapped[Decimal | None] = mapped_column(Numeric(4, 1))
    # Screening round: offer interview slots only to candidates whose answers meet
    # every qualifying rule HR set on the questions. Others are left for HR review.
    book_only_if_qualified: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))

    # ---- Calling policy ----
    language: Mapped[str] = mapped_column(String(16), nullable=False, server_default="en-IN")
    timezone: Mapped[str] = mapped_column(String(64), nullable=False, server_default="Asia/Kolkata")
    calling_window_start: Mapped[time] = mapped_column(Time, nullable=False, server_default=text("'09:00'"))
    calling_window_end: Mapped[time] = mapped_column(Time, nullable=False, server_default=text("'20:00'"))
    max_call_duration_seconds: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("600"))
    max_attempts_per_candidate: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("1"))
    retry_interval_minutes: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("240"))
    recording_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))

    organization: Mapped[Organization] = relationship(back_populates="campaigns")
    created_by: Mapped[User | None] = relationship()
    agent_configuration: Mapped[AgentConfiguration | None] = relationship(
        back_populates="campaign", uselist=False, cascade="all, delete-orphan"
    )
    screening_questions: Mapped[list[ScreeningQuestion]] = relationship(
        back_populates="campaign", cascade="all, delete-orphan", order_by="ScreeningQuestion.position"
    )
    campaign_candidates: Mapped[list[CampaignCandidate]] = relationship(back_populates="campaign")
    interview_slots: Mapped[list[InterviewSlot]] = relationship(back_populates="campaign")


class AgentConfiguration(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Per-campaign voice-agent persona and model settings."""

    __tablename__ = "agent_configurations"
    __table_args__ = (
        CheckConstraint("temperature >= 0 AND temperature <= 2", name="temperature_range"),
        CheckConstraint("silence_timeout_seconds BETWEEN 3 AND 120", name="silence_timeout_range"),
    )

    campaign_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("campaigns.id", ondelete="CASCADE"), nullable=False, unique=True
    )
    agent_name: Mapped[str] = mapped_column(String(100), nullable=False, server_default="Asha")
    personality: Mapped[str | None] = mapped_column(Text)
    speaking_instructions: Mapped[str | None] = mapped_column(Text)
    voice: Mapped[str | None] = mapped_column(String(64))
    llm_model: Mapped[str | None] = mapped_column(String(100))  # NULL -> settings default
    temperature: Mapped[Decimal] = mapped_column(Numeric(3, 2), nullable=False, server_default=text("0.7"))
    silence_timeout_seconds: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("10"))
    extra_settings: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )

    campaign: Mapped[Campaign] = relationship(back_populates="agent_configuration")


class ScreeningQuestion(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "screening_questions"
    __table_args__ = (
        UniqueConstraint("campaign_id", "question_key"),
        Index("ix_screening_questions_campaign_position", "campaign_id", "position"),
    )

    campaign_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("campaigns.id", ondelete="CASCADE"), nullable=False
    )
    # Stable machine key, e.g. "notice_period_days", used in structured results.
    question_key: Mapped[str] = mapped_column(String(100), nullable=False)
    question_text: Mapped[str] = mapped_column(Text, nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    answer_type: Mapped[AnswerType] = mapped_column(enum_type(AnswerType), nullable=False, default=AnswerType.TEXT)
    choices: Mapped[list[str] | None] = mapped_column(JSONB)
    is_required: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    follow_up_hint: Mapped[str | None] = mapped_column(Text)
    # HR-defined pass criterion, e.g. {"min": 1} / {"equals": true} / {"one_of": [...]}
    # / {"must_mention": ["kotlin", "jetpack compose|compose"], "match": "all"}
    qualifying_rule: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))

    campaign: Mapped[Campaign] = relationship(back_populates="screening_questions")

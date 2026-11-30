from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy import text as sql_text  # aliased: CallTranscript has a "text" column
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database.base import Base, TimestampMixin, UUIDPrimaryKeyMixin
from app.models.enums import (
    AnswerConfidence,
    CallDirection,
    CallOutcome,
    CallStatus,
    ConversationState,
    Speaker,
    TelephonyProvider,
    enum_type,
)

if TYPE_CHECKING:
    from app.models.campaign import Campaign, ScreeningQuestion
    from app.models.candidate import CampaignCandidate, Candidate


class Call(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "calls"
    __table_args__ = (
        UniqueConstraint("provider", "provider_call_id"),
        Index("ix_calls_campaign_created", "campaign_id", "created_at"),
        Index("ix_calls_candidate_created", "candidate_id", "created_at"),
        Index("ix_calls_status", "status"),
        CheckConstraint("attempt_number >= 1", name="attempt_number_positive"),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    campaign_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("campaigns.id", ondelete="CASCADE"), nullable=False
    )
    candidate_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("candidates.id", ondelete="CASCADE"), nullable=False
    )
    campaign_candidate_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("campaign_candidates.id", ondelete="SET NULL"), index=True
    )

    # Client-supplied key: repeating POST /calls/initiate never dials twice.
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    provider: Mapped[TelephonyProvider] = mapped_column(enum_type(TelephonyProvider), nullable=False)
    provider_call_id: Mapped[str | None] = mapped_column(String(128))
    direction: Mapped[CallDirection] = mapped_column(
        enum_type(CallDirection), nullable=False, default=CallDirection.OUTBOUND
    )
    to_number: Mapped[str] = mapped_column(String(20), nullable=False)
    from_number: Mapped[str | None] = mapped_column(String(20))
    attempt_number: Mapped[int] = mapped_column(Integer, nullable=False, server_default=sql_text("1"))

    # Telephony status (provider) and conversation state (state machine) are separate.
    status: Mapped[CallStatus] = mapped_column(enum_type(CallStatus), nullable=False, default=CallStatus.QUEUED)
    conversation_state: Mapped[ConversationState] = mapped_column(
        enum_type(ConversationState), nullable=False, default=ConversationState.INITIALIZING
    )
    state_updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=sql_text("now()")
    )
    # Workflow context needed to resume/inspect (current question index, etc.).
    state_context: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, server_default=sql_text("'{}'::jsonb"))

    initiated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    answered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    duration_seconds: Mapped[int | None] = mapped_column(Integer)

    outcome: Mapped[CallOutcome | None] = mapped_column(enum_type(CallOutcome))
    summary: Mapped[str | None] = mapped_column(Text)
    structured_summary: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    failure_reason: Mapped[str | None] = mapped_column(Text)

    recording_consent: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=sql_text("false"))
    recording_url: Mapped[str | None] = mapped_column(Text)

    # Latency metrics (ms) from end of candidate speech to first agent audio.
    avg_response_latency_ms: Mapped[int | None] = mapped_column(Integer)
    p95_response_latency_ms: Mapped[int | None] = mapped_column(Integer)
    metrics: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, server_default=sql_text("'{}'::jsonb"))

    campaign: Mapped[Campaign] = relationship()
    candidate: Mapped[Candidate] = relationship()
    campaign_candidate: Mapped[CampaignCandidate | None] = relationship()
    transcript: Mapped[list[CallTranscript]] = relationship(
        back_populates="call", cascade="all, delete-orphan", order_by="CallTranscript.sequence"
    )
    screening_answers: Mapped[list[ScreeningAnswer]] = relationship(back_populates="call")


class CallTranscript(UUIDPrimaryKeyMixin, Base):
    """Raw utterances. Kept separate from structured screening results."""

    __tablename__ = "call_transcripts"
    __table_args__ = (UniqueConstraint("call_id", "sequence"),)

    call_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("calls.id", ondelete="CASCADE"), nullable=False
    )
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    speaker: Mapped[Speaker] = mapped_column(enum_type(Speaker), nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    # Offset from call answer, for aligning with recordings.
    offset_ms: Mapped[int | None] = mapped_column(Integer)
    interrupted: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=sql_text("false"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=sql_text("now()")
    )

    call: Mapped[Call] = relationship(back_populates="transcript")


class ScreeningAnswer(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Latest structured answer per (campaign, candidate, question)."""

    __tablename__ = "screening_answers"
    __table_args__ = (
        UniqueConstraint("campaign_id", "candidate_id", "question_id"),
        Index("ix_screening_answers_call", "call_id"),
    )

    campaign_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("campaigns.id", ondelete="CASCADE"), nullable=False
    )
    candidate_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("candidates.id", ondelete="CASCADE"), nullable=False, index=True
    )
    question_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("screening_questions.id", ondelete="CASCADE"), nullable=False
    )
    call_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("calls.id", ondelete="SET NULL")
    )
    answer_text: Mapped[str | None] = mapped_column(Text)
    normalized_value: Mapped[Any | None] = mapped_column(JSONB)
    confidence: Mapped[AnswerConfidence] = mapped_column(enum_type(AnswerConfidence), nullable=False)

    call: Mapped[Call | None] = relationship(back_populates="screening_answers")
    question: Mapped[ScreeningQuestion] = relationship()

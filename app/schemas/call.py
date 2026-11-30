from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field

from app.models.enums import (
    AnswerConfidence,
    CallOutcome,
    CallStatus,
    ConversationState,
    Speaker,
    TelephonyProvider,
)
from app.schemas.common import ORMModel


class CallInitiateRequest(BaseModel):
    campaign_id: uuid.UUID
    candidate_id: uuid.UUID
    # Same key => same call; never dials twice. Generated if omitted.
    idempotency_key: str | None = Field(default=None, min_length=8, max_length=128)


class CallOut(ORMModel):
    id: uuid.UUID
    campaign_id: uuid.UUID
    candidate_id: uuid.UUID
    provider: TelephonyProvider
    provider_call_id: str | None
    idempotency_key: str
    attempt_number: int
    status: CallStatus
    conversation_state: ConversationState
    state_updated_at: datetime
    initiated_at: datetime | None
    answered_at: datetime | None
    ended_at: datetime | None
    duration_seconds: int | None
    outcome: CallOutcome | None
    failure_reason: str | None
    recording_consent: bool
    avg_response_latency_ms: int | None
    p95_response_latency_ms: int | None
    created_at: datetime


class TranscriptLine(ORMModel):
    sequence: int
    speaker: Speaker
    text: str
    offset_ms: int | None
    interrupted: bool
    created_at: datetime


class TranscriptOut(BaseModel):
    call_id: uuid.UUID
    lines: list[TranscriptLine]


class AnswerSummary(BaseModel):
    question_key: str
    question_text: str
    answer: str | None
    normalized_value: Any | None = None
    confidence: AnswerConfidence


class CampaignCallItem(BaseModel):
    id: uuid.UUID
    candidate_id: uuid.UUID
    candidate_name: str
    status: CallStatus
    conversation_state: ConversationState
    outcome: CallOutcome | None
    attempt_number: int
    duration_seconds: int | None
    created_at: datetime


class CampaignBookingItem(BaseModel):
    id: uuid.UUID
    slot_id: uuid.UUID
    candidate_id: uuid.UUID
    candidate_name: str
    status: str
    call_id: uuid.UUID | None
    start_time: datetime
    end_time: datetime
    interviewer_name: str | None
    interviewer_email: str | None = None
    candidate_email: str | None = None
    # Delivery status of confirmation/cancellation emails (candidate + interviewer)
    emails: list[dict] = []


class CallSummaryOut(BaseModel):
    call_id: uuid.UUID
    candidate_id: uuid.UUID
    campaign_id: uuid.UUID
    outcome: CallOutcome | None
    conversation_state: ConversationState
    summary: str | None
    # Deterministic, backend-built facts (never LLM-invented)
    structured: dict[str, Any]

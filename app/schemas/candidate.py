from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, EmailStr, Field, field_validator

from app.models.enums import (
    CallbackStatus,
    CallOutcome,
    CallStatus,
    CampaignCandidateStatus,
    ConsentSource,
    ConsentStatus,
    ConsentType,
    ConversationState,
)
from app.schemas.common import ORMModel
from app.utils.phone import normalize_phone


class CandidateCreate(BaseModel):
    full_name: str = Field(min_length=1, max_length=200)
    phone_number: str = Field(min_length=6, max_length=32)
    email: EmailStr | None = None
    current_location: str | None = Field(default=None, max_length=200)
    current_company: str | None = Field(default=None, max_length=200)
    total_experience_years: Decimal | None = Field(default=None, ge=0, le=60)
    skills: list[str] = Field(default_factory=list, max_length=100)
    external_ref: str | None = Field(default=None, max_length=100)
    notes: str | None = Field(default=None, max_length=4000)
    # Enroll into a campaign right away (optional)
    campaign_id: uuid.UUID | None = None
    # Record consent captured outside HireVoice (web form, job portal, ...)
    calling_consent: bool = False
    recording_consent: bool = False
    consent_source: ConsentSource = ConsentSource.API
    consent_evidence: str | None = Field(default=None, max_length=1000)

    @field_validator("phone_number")
    @classmethod
    def _phone(cls, v: str) -> str:
        return normalize_phone(v)


class CandidateOut(ORMModel):
    id: uuid.UUID
    organization_id: uuid.UUID
    full_name: str
    phone_number: str
    email: str | None
    current_location: str | None
    current_company: str | None
    total_experience_years: Decimal | None
    skills: list[str]
    external_ref: str | None
    opted_out: bool
    anonymized_at: datetime | None
    created_at: datetime


class ConsentCreate(BaseModel):
    consent_type: ConsentType
    status: ConsentStatus
    source: ConsentSource
    evidence: str | None = Field(default=None, max_length=1000)
    expires_at: datetime | None = None


class ConsentOut(ORMModel):
    id: uuid.UUID
    consent_type: ConsentType
    status: ConsentStatus
    source: ConsentSource
    evidence: str | None
    effective_at: datetime
    expires_at: datetime | None


class LastCallOut(ORMModel):
    id: uuid.UUID
    status: CallStatus
    conversation_state: ConversationState
    outcome: CallOutcome | None
    created_at: datetime


class CampaignCandidateOut(ORMModel):
    id: uuid.UUID
    campaign_id: uuid.UUID
    status: CampaignCandidateStatus
    attempt_count: int
    last_attempt_at: datetime | None
    next_attempt_at: datetime | None
    callback_time: datetime | None
    callback_status: CallbackStatus | None
    candidate: CandidateOut
    calling_consent: bool = False
    last_call: LastCallOut | None = None


class StartCallsRequest(BaseModel):
    # Omit to call every eligible candidate (pending or callback due), up to `limit`.
    candidate_ids: list[uuid.UUID] | None = Field(default=None, max_length=500)
    limit: int = Field(default=25, ge=1, le=50)


class CsvRowError(BaseModel):
    row: int
    error: str


class CsvUploadResult(BaseModel):
    total_rows: int
    created: int
    existing: int
    enrolled: int
    consents_recorded: int
    errors: list[CsvRowError]

from __future__ import annotations

import uuid
from datetime import datetime, time
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, Field, field_validator, model_validator

from app.models.enums import AnswerType, CampaignStatus
from app.schemas.common import ORMModel
from app.services.screening_rules import validate_rule


class ScreeningQuestionIn(BaseModel):
    question_key: str = Field(min_length=1, max_length=100, pattern=r"^[a-z][a-z0-9_]*$")
    question_text: str = Field(min_length=3, max_length=2000)
    position: int | None = None
    answer_type: AnswerType = AnswerType.TEXT
    choices: list[str] | None = None
    is_required: bool = True
    follow_up_hint: str | None = Field(default=None, max_length=2000)
    # HR's pass criterion for the screening round (see services/screening_rules.py)
    qualifying_rule: dict[str, Any] | None = None

    @model_validator(mode="after")
    def _choices_required_for_choice(self) -> ScreeningQuestionIn:
        if self.answer_type == AnswerType.CHOICE and not self.choices:
            raise ValueError("choices are required when answer_type is 'choice'")
        self.qualifying_rule = validate_rule(self.answer_type, self.qualifying_rule, self.choices)
        return self


class ScreeningQuestionUpdate(BaseModel):
    """Edit a question's wording, rule or status (answer type and key are fixed)."""

    question_text: str | None = Field(default=None, min_length=3, max_length=2000)
    is_required: bool | None = None
    is_active: bool | None = None
    follow_up_hint: str | None = Field(default=None, max_length=2000)
    qualifying_rule: dict[str, Any] | None = None


class ScreeningQuestionOut(ORMModel):
    id: uuid.UUID
    question_key: str
    question_text: str
    position: int
    answer_type: AnswerType
    choices: list[str] | None
    is_required: bool
    follow_up_hint: str | None
    qualifying_rule: dict[str, Any] | None = None
    is_active: bool


class AgentConfigurationIn(BaseModel):
    agent_name: str = Field(default="Asha", min_length=1, max_length=100)
    personality: str | None = Field(default=None, max_length=4000)
    speaking_instructions: str | None = Field(default=None, max_length=4000)
    voice: str | None = Field(default=None, max_length=64)
    llm_model: str | None = Field(default=None, max_length=100)
    temperature: Decimal = Field(default=Decimal("0.8"), ge=0, le=2)
    silence_timeout_seconds: int = Field(default=10, ge=3, le=120)


class AgentConfigurationOut(ORMModel):
    agent_name: str
    personality: str | None
    speaking_instructions: str | None
    voice: str | None
    llm_model: str | None
    temperature: Decimal
    silence_timeout_seconds: int


def _check_tz(v: str) -> str:
    try:
        ZoneInfo(v)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"unknown timezone: {v}") from exc
    return v


class CampaignBase(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    company_name: str = Field(min_length=1, max_length=200)
    company_introduction: str = Field(min_length=1, max_length=8000)
    job_title: str = Field(min_length=1, max_length=200)
    job_description: str = Field(min_length=1, max_length=16000)
    job_location: str | None = Field(default=None, max_length=300)
    compensation_info: str | None = Field(default=None, max_length=2000)
    required_skills: list[str] = Field(default_factory=list, max_length=100)
    eligibility_requirements: list[str] = Field(default_factory=list, max_length=100)
    min_experience_years: Decimal | None = Field(default=None, ge=0, le=60)
    language: str = Field(default="en-IN", max_length=16)
    timezone: str = "Asia/Kolkata"
    calling_window_start: time = time(9, 0)
    calling_window_end: time = time(20, 0)
    max_call_duration_seconds: int = Field(default=600, ge=60, le=3600)
    max_attempts_per_candidate: int = Field(default=1, ge=1, le=10)
    retry_interval_minutes: int = Field(default=240, ge=15, le=10080)
    recording_enabled: bool = False
    # Screening round: only offer interview slots if every qualifying rule is met
    book_only_if_qualified: bool = True

    _tz = field_validator("timezone")(_check_tz)

    @model_validator(mode="after")
    def _window(self) -> CampaignBase:
        if self.calling_window_start >= self.calling_window_end:
            raise ValueError("calling_window_start must be before calling_window_end")
        return self


class CampaignCreate(CampaignBase):
    status: CampaignStatus = CampaignStatus.DRAFT
    agent_configuration: AgentConfigurationIn = Field(default_factory=AgentConfigurationIn)
    screening_questions: list[ScreeningQuestionIn] = Field(default_factory=list, max_length=50)

    @field_validator("screening_questions")
    @classmethod
    def _unique_keys(cls, v: list[ScreeningQuestionIn]) -> list[ScreeningQuestionIn]:
        keys = [q.question_key for q in v]
        if len(keys) != len(set(keys)):
            raise ValueError("question_key values must be unique within a campaign")
        return v


class CampaignUpdate(BaseModel):
    """Partial update. Only provided fields change."""

    name: str | None = Field(default=None, min_length=1, max_length=200)
    status: CampaignStatus | None = None
    company_introduction: str | None = Field(default=None, max_length=8000)
    job_description: str | None = Field(default=None, max_length=16000)
    job_location: str | None = Field(default=None, max_length=300)
    compensation_info: str | None = Field(default=None, max_length=2000)
    calling_window_start: time | None = None
    calling_window_end: time | None = None
    max_call_duration_seconds: int | None = Field(default=None, ge=60, le=3600)
    max_attempts_per_candidate: int | None = Field(default=None, ge=1, le=10)
    recording_enabled: bool | None = None
    book_only_if_qualified: bool | None = None


class CampaignOut(ORMModel, CampaignBase):
    id: uuid.UUID
    organization_id: uuid.UUID
    status: CampaignStatus
    created_at: datetime
    updated_at: datetime


class CampaignDetailOut(CampaignOut):
    agent_configuration: AgentConfigurationOut | None
    screening_questions: list[ScreeningQuestionOut]

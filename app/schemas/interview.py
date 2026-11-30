from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, EmailStr, Field, model_validator

from app.models.enums import BookingStatus, SlotStatus
from app.schemas.common import ORMModel


class InterviewSlotIn(BaseModel):
    start_time: datetime
    end_time: datetime
    interviewer_name: str | None = Field(default=None, max_length=200)
    # Receives the booking confirmation + calendar invite
    interviewer_email: EmailStr | None = None
    location_or_link: str | None = Field(default=None, max_length=2000)
    capacity: int = Field(default=1, ge=1, le=100)

    @model_validator(mode="after")
    def _check(self) -> InterviewSlotIn:
        if self.start_time.tzinfo is None or self.end_time.tzinfo is None:
            raise ValueError("start_time and end_time must include a timezone offset")
        if self.end_time <= self.start_time:
            raise ValueError("end_time must be after start_time")
        return self


class InterviewSlotsCreate(BaseModel):
    slots: list[InterviewSlotIn] = Field(min_length=1, max_length=500)


class InterviewSlotOut(ORMModel):
    id: uuid.UUID
    campaign_id: uuid.UUID
    start_time: datetime
    end_time: datetime
    interviewer_name: str | None
    interviewer_email: str | None = None
    location_or_link: str | None
    capacity: int
    booked_count: int
    status: SlotStatus


class BookingRequest(BaseModel):
    candidate_id: uuid.UUID
    slot_id: uuid.UUID
    idempotency_key: str | None = Field(default=None, min_length=8, max_length=128)


class BookingOut(ORMModel):
    id: uuid.UUID
    slot_id: uuid.UUID
    campaign_id: uuid.UUID
    candidate_id: uuid.UUID
    call_id: uuid.UUID | None
    status: BookingStatus
    created_at: datetime
    slot: InterviewSlotOut

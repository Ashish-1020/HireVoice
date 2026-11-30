"""Domain enumerations.

Stored as VARCHAR (``native_enum=False``) so adding a value later does not need
an ``ALTER TYPE`` migration; validation happens in Python.
"""

from __future__ import annotations

from enum import StrEnum

import sqlalchemy as sa


def enum_type(enum_cls: type[StrEnum], length: int = 40) -> sa.Enum:
    return sa.Enum(
        enum_cls,
        native_enum=False,
        length=length,
        values_callable=lambda e: [m.value for m in e],
        validate_strings=True,
    )


class UserRole(StrEnum):
    ADMIN = "admin"
    RECRUITER = "recruiter"
    VIEWER = "viewer"


class CampaignStatus(StrEnum):
    DRAFT = "draft"
    ACTIVE = "active"
    PAUSED = "paused"
    COMPLETED = "completed"
    ARCHIVED = "archived"


class AnswerType(StrEnum):
    TEXT = "text"
    NUMBER = "number"
    BOOLEAN = "boolean"
    CHOICE = "choice"
    DATE = "date"


class CampaignCandidateStatus(StrEnum):
    PENDING = "pending"
    QUEUED = "queued"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    CALLBACK_REQUESTED = "callback_requested"
    NO_ANSWER = "no_answer"
    OPTED_OUT = "opted_out"
    FAILED = "failed"


class ConsentType(StrEnum):
    CALLING = "calling"
    RECORDING = "recording"
    DATA_PROCESSING = "data_processing"


class ConsentStatus(StrEnum):
    GRANTED = "granted"
    REVOKED = "revoked"


class ConsentSource(StrEnum):
    CSV_UPLOAD = "csv_upload"
    WEB_FORM = "web_form"
    VERBAL_ON_CALL = "verbal_on_call"
    MANUAL = "manual"
    API = "api"


class TelephonyProvider(StrEnum):
    EXOTEL = "exotel"
    LIVEKIT_SIMULATION = "livekit_simulation"
    MOCK = "mock"


class CallDirection(StrEnum):
    OUTBOUND = "outbound"
    INBOUND = "inbound"


class CallStatus(StrEnum):
    """Telephony-level status reported by the provider."""

    QUEUED = "queued"
    INITIATED = "initiated"
    RINGING = "ringing"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    NO_ANSWER = "no_answer"
    BUSY = "busy"
    FAILED = "failed"
    CANCELED = "canceled"


class ConversationState(StrEnum):
    """Conversation workflow state (validated by the state machine, Phase 4)."""

    INITIALIZING = "INITIALIZING"
    CALLING = "CALLING"
    CONNECTED = "CONNECTED"
    INTRODUCTION = "INTRODUCTION"
    CONSENT_CONFIRMATION = "CONSENT_CONFIRMATION"
    JOB_EXPLANATION = "JOB_EXPLANATION"
    SCREENING = "SCREENING"
    AVAILABILITY_COLLECTION = "AVAILABILITY_COLLECTION"
    SLOT_SELECTION = "SLOT_SELECTION"
    BOOKING_CONFIRMATION = "BOOKING_CONFIRMATION"
    COMPLETED = "COMPLETED"
    CALLBACK_REQUESTED = "CALLBACK_REQUESTED"
    OPTED_OUT = "OPTED_OUT"
    FAILED = "FAILED"


class CallOutcome(StrEnum):
    INTERVIEW_BOOKED = "interview_booked"
    SCREENING_COMPLETED = "screening_completed"
    CALLBACK_REQUESTED = "callback_requested"
    NOT_INTERESTED = "not_interested"
    OPTED_OUT = "opted_out"
    WRONG_NUMBER = "wrong_number"
    INCOMPLETE = "incomplete"
    NO_ANSWER = "no_answer"
    FAILED = "failed"


class Speaker(StrEnum):
    AGENT = "agent"
    CANDIDATE = "candidate"
    SYSTEM = "system"


class AnswerConfidence(StrEnum):
    """Distinguishes what the candidate explicitly said from what was inferred."""

    CONFIRMED = "confirmed"
    INFERRED = "inferred"
    UNANSWERED = "unanswered"


class SlotStatus(StrEnum):
    OPEN = "open"
    FULL = "full"
    CANCELLED = "cancelled"


class BookingStatus(StrEnum):
    CONFIRMED = "confirmed"
    CANCELLED = "cancelled"
    RESCHEDULED = "rescheduled"


class CallbackStatus(StrEnum):
    PENDING = "pending"
    SCHEDULED = "scheduled"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


class NotificationKind(StrEnum):
    INTERVIEW_BOOKED = "interview_booked"
    INTERVIEW_CANCELLED = "interview_cancelled"


class RecipientRole(StrEnum):
    CANDIDATE = "candidate"
    INTERVIEWER = "interviewer"


class NotificationStatus(StrEnum):
    PENDING = "pending"      # queued, waiting to be sent (or retried)
    SENDING = "sending"      # claimed by a sender
    SENT = "sent"
    SKIPPED = "skipped"      # e.g. no email address on file
    FAILED = "failed"        # gave up after max attempts


class WebhookProcessingStatus(StrEnum):
    RECEIVED = "received"
    PROCESSED = "processed"
    IGNORED = "ignored"
    FAILED = "failed"

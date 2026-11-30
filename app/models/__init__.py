"""Import every model here so ``Base.metadata`` is complete for Alembic."""

from app.models.call import Call, CallTranscript, ScreeningAnswer
from app.models.campaign import AgentConfiguration, Campaign, ScreeningQuestion
from app.models.candidate import CampaignCandidate, Candidate, CandidateConsent
from app.models.interview import InterviewBooking, InterviewSlot
from app.models.notification import EmailNotification
from app.models.organization import Organization, User
from app.models.webhook import WebhookEvent

__all__ = [
    "AgentConfiguration",
    "Call",
    "CallTranscript",
    "Campaign",
    "CampaignCandidate",
    "Candidate",
    "CandidateConsent",
    "EmailNotification",
    "InterviewBooking",
    "InterviewSlot",
    "Organization",
    "ScreeningAnswer",
    "ScreeningQuestion",
    "User",
    "WebhookEvent",
]

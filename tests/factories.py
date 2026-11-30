"""Test data builders (commit to the DB; cleaned up via organization cascade)."""

from __future__ import annotations

import random
import uuid
from datetime import UTC, datetime, time, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    AgentConfiguration,
    Campaign,
    CampaignCandidate,
    Candidate,
    InterviewSlot,
    Organization,
    ScreeningQuestion,
)
from app.models.enums import AnswerType, CampaignStatus, ConsentSource, ConsentStatus, ConsentType
from app.services.consent_service import record_consent


def random_phone() -> str:
    return "+919" + "".join(random.choices("0123456789", k=9))


async def create_org(s: AsyncSession) -> Organization:
    o = Organization(name="Factory Org", slug=f"f-{uuid.uuid4().hex[:12]}")
    s.add(o)
    await s.commit()
    return o


async def create_campaign(s: AsyncSession, org_id: uuid.UUID, **overrides) -> Campaign:
    data = dict(
        organization_id=org_id,
        name="Python Developer Hiring",
        status=CampaignStatus.ACTIVE,
        company_name="Acme Payments",
        company_introduction="Acme Payments builds UPI infrastructure for Indian banks.",
        job_title="Backend Engineer (Python)",
        job_description="Design and build FastAPI services handling payment flows.",
        job_location="Bengaluru (hybrid)",
        compensation_info="INR 12-18 LPA depending on experience",
        required_skills=["python", "fastapi", "postgresql"],
        eligibility_requirements=["2+ years backend experience"],
        calling_window_start=time(0, 0),
        calling_window_end=time(23, 59),
        max_attempts_per_candidate=2,
        retry_interval_minutes=60,
    )
    data.update(overrides)
    c = Campaign(**data)
    c.agent_configuration = AgentConfiguration(agent_name="Asha")
    c.screening_questions = [
        ScreeningQuestion(question_key="experience_years", question_text="How many years of Python experience do you have?",
                          position=1, answer_type=AnswerType.NUMBER),
        ScreeningQuestion(question_key="notice_period", question_text="What is your notice period?", position=2),
        ScreeningQuestion(question_key="relocation", question_text="Are you open to relocating to Bengaluru?",
                          position=3, answer_type=AnswerType.BOOLEAN),
    ]
    s.add(c)
    await s.commit()
    return c


async def create_candidate(
    s: AsyncSession, org_id: uuid.UUID, *, campaign_id: uuid.UUID | None = None, consent: bool = True,
    recording_consent: bool = False, **overrides
) -> Candidate:
    c = Candidate(organization_id=org_id, full_name=overrides.pop("full_name", "Ravi Kumar"),
                  phone_number=overrides.pop("phone_number", random_phone()), **overrides)
    s.add(c)
    await s.flush()
    if consent:
        record_consent(s, c.id, ConsentType.CALLING, ConsentStatus.GRANTED, ConsentSource.WEB_FORM, evidence="test")
    if recording_consent:
        record_consent(s, c.id, ConsentType.RECORDING, ConsentStatus.GRANTED, ConsentSource.WEB_FORM, evidence="test")
    if campaign_id:
        s.add(CampaignCandidate(campaign_id=campaign_id, candidate_id=c.id))
    await s.commit()
    return c


async def create_call(
    s: AsyncSession, campaign: Campaign, candidate: Candidate, *, provider=None, state=None, status=None,
):
    from sqlalchemy import select

    from app.models import Call
    from app.models.enums import CallStatus, ConversationState, TelephonyProvider

    cc = (await s.execute(select(CampaignCandidate).where(CampaignCandidate.campaign_id == campaign.id,
                                                          CampaignCandidate.candidate_id == candidate.id))).scalar_one()
    cc.attempt_count += 1
    call = Call(organization_id=campaign.organization_id, campaign_id=campaign.id, candidate_id=candidate.id,
                campaign_candidate_id=cc.id, idempotency_key=f"test-{uuid.uuid4()}",
                provider=provider or TelephonyProvider.EXOTEL, provider_call_id=f"sid-{uuid.uuid4().hex[:12]}",
                to_number=candidate.phone_number, status=status or CallStatus.INITIATED,
                conversation_state=state or ConversationState.CALLING, attempt_number=cc.attempt_count)
    s.add(call)
    await s.commit()
    return call


async def create_slots(
    s: AsyncSession, campaign_id: uuid.UUID, count: int = 3, *, capacity: int = 1, start_in_days: int = 2
) -> list[InterviewSlot]:
    base = (datetime.now(UTC) + timedelta(days=start_in_days)).replace(hour=5, minute=0, second=0, microsecond=0)
    slots = [
        InterviewSlot(campaign_id=campaign_id, start_time=base + timedelta(hours=i),
                      end_time=base + timedelta(hours=i, minutes=45), capacity=capacity,
                      interviewer_name="Priya", location_or_link="https://meet.example.com/abc")
        for i in range(count)
    ]
    s.add_all(slots)
    await s.commit()
    return slots

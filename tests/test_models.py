"""Schema-level guarantees: relationships, defaults and DB constraints."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models import (
    AgentConfiguration,
    Call,
    CallTranscript,
    Campaign,
    CampaignCandidate,
    Candidate,
    CandidateConsent,
    InterviewBooking,
    InterviewSlot,
    Organization,
    ScreeningAnswer,
    ScreeningQuestion,
    User,
    WebhookEvent,
)
from app.models.enums import (
    AnswerConfidence,
    BookingStatus,
    CallStatus,
    ConsentSource,
    ConsentStatus,
    ConsentType,
    ConversationState,
    Speaker,
    TelephonyProvider,
)


async def expect_integrity_error(session: AsyncSession, obj: object) -> None:
    """Flush inside a savepoint so the outer test transaction stays usable."""
    with pytest.raises(IntegrityError):
        async with session.begin_nested():
            session.add(obj)
            await session.flush()


@pytest.fixture
async def org(db_session: AsyncSession) -> Organization:
    o = Organization(name="Acme Talent", slug=f"acme-{uuid.uuid4().hex[:8]}")
    db_session.add(o)
    await db_session.flush()
    return o


@pytest.fixture
async def campaign(db_session: AsyncSession, org: Organization) -> Campaign:
    c = Campaign(
        organization_id=org.id,
        name="Backend Hiring Q1",
        company_name="Acme",
        company_introduction="Acme builds payments software.",
        job_title="Python Developer",
        job_description="Build APIs with FastAPI.",
        job_location="Bengaluru",
        required_skills=["python", "fastapi"],
        agent_configuration=AgentConfiguration(agent_name="Asha"),
        screening_questions=[
            ScreeningQuestion(question_key="experience_years", question_text="How many years?", position=1),
            ScreeningQuestion(question_key="notice_period", question_text="Notice period?", position=2),
        ],
    )
    db_session.add(c)
    await db_session.flush()
    return c


@pytest.fixture
async def candidate(db_session: AsyncSession, org: Organization) -> Candidate:
    c = Candidate(organization_id=org.id, full_name="Ravi Kumar", phone_number="+919876543210")
    db_session.add(c)
    await db_session.flush()
    return c


async def test_campaign_with_config_and_questions(db_session: AsyncSession, campaign: Campaign) -> None:
    db_session.expunge_all()
    loaded = (
        await db_session.execute(
            select(Campaign)
            .where(Campaign.id == campaign.id)
            .options(selectinload(Campaign.screening_questions), selectinload(Campaign.agent_configuration))
        )
    ).scalar_one()
    assert [q.question_key for q in loaded.screening_questions] == ["experience_years", "notice_period"]
    assert loaded.agent_configuration is not None
    assert loaded.language == "en-IN"  # server default
    assert loaded.max_call_duration_seconds == 600
    assert loaded.recording_enabled is False


async def test_user_email_unique(db_session: AsyncSession, org: Organization) -> None:
    db_session.add(User(organization_id=org.id, email="a@x.com", full_name="A", hashed_password="h"))
    await db_session.flush()
    await expect_integrity_error(
        db_session, User(organization_id=org.id, email="a@x.com", full_name="B", hashed_password="h")
    )


async def test_candidate_phone_unique_per_org(
    db_session: AsyncSession, org: Organization, candidate: Candidate
) -> None:
    await expect_integrity_error(
        db_session, Candidate(organization_id=org.id, full_name="Dup", phone_number=candidate.phone_number)
    )
    # Same number in a different organization is allowed.
    other = Organization(name="Other", slug=f"other-{uuid.uuid4().hex[:8]}")
    db_session.add(other)
    await db_session.flush()
    db_session.add(Candidate(organization_id=other.id, full_name="Ok", phone_number=candidate.phone_number))
    await db_session.flush()


async def test_candidate_phone_must_be_e164(db_session: AsyncSession, org: Organization) -> None:
    await expect_integrity_error(
        db_session, Candidate(organization_id=org.id, full_name="Bad", phone_number="09876543210")
    )


async def test_candidate_enrolled_once_per_campaign(
    db_session: AsyncSession, campaign: Campaign, candidate: Candidate
) -> None:
    db_session.add(CampaignCandidate(campaign_id=campaign.id, candidate_id=candidate.id))
    await db_session.flush()
    await expect_integrity_error(
        db_session, CampaignCandidate(campaign_id=campaign.id, candidate_id=candidate.id)
    )


async def test_consent_record(db_session: AsyncSession, candidate: Candidate) -> None:
    consent = CandidateConsent(
        candidate_id=candidate.id,
        consent_type=ConsentType.CALLING,
        status=ConsentStatus.GRANTED,
        source=ConsentSource.WEB_FORM,
    )
    db_session.add(consent)
    await db_session.flush()
    await db_session.refresh(consent)
    assert consent.effective_at is not None


async def test_call_defaults_and_idempotency(
    db_session: AsyncSession, org: Organization, campaign: Campaign, candidate: Candidate
) -> None:
    def new_call(key: str) -> Call:
        return Call(
            organization_id=org.id,
            campaign_id=campaign.id,
            candidate_id=candidate.id,
            idempotency_key=key,
            provider=TelephonyProvider.MOCK,
            to_number=candidate.phone_number,
        )

    call = new_call("init-1")
    db_session.add(call)
    await db_session.flush()
    await db_session.refresh(call)
    assert call.conversation_state == ConversationState.INITIALIZING
    assert call.status == CallStatus.QUEUED
    assert call.state_context == {}

    await expect_integrity_error(db_session, new_call("init-1"))


async def test_transcript_sequence_unique_and_answers_separate(
    db_session: AsyncSession, org: Organization, campaign: Campaign, candidate: Candidate
) -> None:
    call = Call(
        organization_id=org.id,
        campaign_id=campaign.id,
        candidate_id=candidate.id,
        idempotency_key="t-1",
        provider=TelephonyProvider.MOCK,
        to_number=candidate.phone_number,
    )
    db_session.add(call)
    await db_session.flush()
    db_session.add(CallTranscript(call_id=call.id, sequence=1, speaker=Speaker.AGENT, text="Hello"))
    await db_session.flush()
    await expect_integrity_error(
        db_session, CallTranscript(call_id=call.id, sequence=1, speaker=Speaker.CANDIDATE, text="Hi")
    )

    q = campaign.screening_questions[0]
    db_session.add(
        ScreeningAnswer(
            campaign_id=campaign.id,
            candidate_id=candidate.id,
            question_id=q.id,
            call_id=call.id,
            answer_text="about four years",
            normalized_value=4,
            confidence=AnswerConfidence.CONFIRMED,
        )
    )
    await db_session.flush()
    await expect_integrity_error(
        db_session,
        ScreeningAnswer(
            campaign_id=campaign.id,
            candidate_id=candidate.id,
            question_id=q.id,
            confidence=AnswerConfidence.INFERRED,
        ),
    )


def _slot(campaign: Campaign, **kw) -> InterviewSlot:
    start = datetime(2030, 1, 6, 10, 0, tzinfo=UTC)
    defaults = {"campaign_id": campaign.id, "start_time": start, "end_time": start + timedelta(minutes=30)}
    return InterviewSlot(**(defaults | kw))


async def test_slot_cannot_be_overbooked_at_db_level(db_session: AsyncSession, campaign: Campaign) -> None:
    await expect_integrity_error(db_session, _slot(campaign, capacity=1, booked_count=2))


async def test_slot_end_after_start(db_session: AsyncSession, campaign: Campaign) -> None:
    start = datetime(2030, 1, 6, 10, 0, tzinfo=UTC)
    await expect_integrity_error(db_session, _slot(campaign, start_time=start, end_time=start))


async def test_one_confirmed_booking_per_candidate_per_campaign(
    db_session: AsyncSession, campaign: Campaign, candidate: Candidate
) -> None:
    slot_a = _slot(campaign, capacity=2)
    slot_b = _slot(campaign, start_time=datetime(2030, 1, 7, 10, tzinfo=UTC),
                   end_time=datetime(2030, 1, 7, 11, tzinfo=UTC))
    db_session.add_all([slot_a, slot_b])
    await db_session.flush()

    first = InterviewBooking(slot_id=slot_a.id, campaign_id=campaign.id, candidate_id=candidate.id)
    db_session.add(first)
    await db_session.flush()

    await expect_integrity_error(
        db_session, InterviewBooking(slot_id=slot_b.id, campaign_id=campaign.id, candidate_id=candidate.id)
    )

    # After cancelling, a new confirmed booking is allowed.
    first.status = BookingStatus.CANCELLED
    await db_session.flush()
    db_session.add(InterviewBooking(slot_id=slot_b.id, campaign_id=campaign.id, candidate_id=candidate.id))
    await db_session.flush()


async def test_duplicate_webhook_rejected(db_session: AsyncSession) -> None:
    def evt() -> WebhookEvent:
        return WebhookEvent(
            provider=TelephonyProvider.EXOTEL,
            event_type="status",
            idempotency_key="CallSid-123:completed",
            payload={"Status": "completed"},
        )

    db_session.add(evt())
    await db_session.flush()
    await expect_integrity_error(db_session, evt())


async def test_invalid_enum_value_rejected_in_python(db_session: AsyncSession, org: Organization) -> None:
    from sqlalchemy.exc import StatementError

    db_session.add(User(organization_id=org.id, email="r@x.com", full_name="R", hashed_password="h", role="god"))
    with pytest.raises((StatementError, LookupError)):
        async with db_session.begin_nested():
            await db_session.flush()

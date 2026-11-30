"""Create (or reuse) a demo organization, admin, campaign, slots and candidate.

    python scripts/seed_demo.py [--phone +91XXXXXXXXXX] [--name "Your Name"]

Prints the IDs and the admin login. Safe to run repeatedly.
Use your OWN phone number for testing: never real candidates with dev credentials.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import UTC, datetime, time, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import select  # noqa: E402

from app.core.security import hash_password  # noqa: E402
from app.database.session import dispose_engine, get_session_factory  # noqa: E402
from app.models import (  # noqa: E402
    AgentConfiguration,
    Campaign,
    CampaignCandidate,
    Candidate,
    InterviewSlot,
    Organization,
    ScreeningQuestion,
    User,
)
from app.models.enums import AnswerType, CampaignStatus, ConsentSource, ConsentStatus, ConsentType, UserRole  # noqa: E402
from app.services.consent_service import has_consent, record_consent  # noqa: E402
from app.utils.phone import normalize_phone  # noqa: E402

DEMO_SLUG = "hirevoice-demo"
DEMO_EMAIL = "admin@hirevoice-demo.local"
DEMO_PASSWORD = "demo-password-123"


async def seed(phone: str, name: str) -> dict:
    sf = get_session_factory()
    async with sf() as s:
        org = (await s.execute(select(Organization).where(Organization.slug == DEMO_SLUG))).scalar_one_or_none()
        if org is None:
            org = Organization(name="HireVoice Demo", slug=DEMO_SLUG)
            s.add(org)
            await s.flush()
            s.add(User(organization_id=org.id, email=DEMO_EMAIL, full_name="Demo Admin",
                       hashed_password=hash_password(DEMO_PASSWORD), role=UserRole.ADMIN))

        campaign = (await s.execute(select(Campaign).where(Campaign.organization_id == org.id))).scalars().first()
        if campaign is None:
            campaign = Campaign(
                organization_id=org.id, name="Demo: Python Backend Engineer", status=CampaignStatus.ACTIVE,
                company_name="Acme Payments",
                company_introduction="Acme Payments builds UPI and card payment infrastructure used by 40 Indian banks.",
                job_title="Backend Engineer (Python)",
                job_description="Build and run FastAPI microservices for payment processing; work with PostgreSQL, "
                                "Redis and Kafka; participate in on-call rotation once a month.",
                job_location="Bengaluru, hybrid (3 days in office)",
                compensation_info="INR 14-20 lakh per annum, depending on experience",
                required_skills=["Python", "FastAPI or Django", "PostgreSQL"],
                eligibility_requirements=["2+ years of backend development", "Can join within 60 days"],
                calling_window_start=time(9, 0), calling_window_end=time(20, 0),
                max_call_duration_seconds=480, max_attempts_per_candidate=3,
            )
            campaign.agent_configuration = AgentConfiguration(
                agent_name="Asha",
                personality="Friendly, upbeat and professional Indian recruiter. Concise.",
                speaking_instructions="Use simple English. Confirm numbers back to the candidate.",
            )
            campaign.screening_questions = [
                ScreeningQuestion(question_key="python_experience_years", position=1, answer_type=AnswerType.NUMBER,
                                  question_text="How many years of hands-on Python experience do you have?",
                                  follow_up_hint="If vague, ask how many years in professional roles."),
                ScreeningQuestion(question_key="current_ctc_lpa", position=2, answer_type=AnswerType.NUMBER,
                                  question_text="What is your current annual CTC, in lakhs?", is_required=False),
                ScreeningQuestion(question_key="notice_period_days", position=3, answer_type=AnswerType.NUMBER,
                                  question_text="What is your notice period?",
                                  follow_up_hint="Convert months to days; ask if it is negotiable."),
                ScreeningQuestion(question_key="open_to_bengaluru_hybrid", position=4, answer_type=AnswerType.BOOLEAN,
                                  question_text="Are you comfortable working from Bengaluru three days a week?"),
            ]
            s.add(campaign)
            await s.flush()

        future_slots = (await s.execute(select(InterviewSlot).where(
            InterviewSlot.campaign_id == campaign.id, InterviewSlot.start_time > datetime.now(UTC)))).scalars().all()
        if len(future_slots) < 4:
            base = datetime.now(UTC).replace(hour=5, minute=0, second=0, microsecond=0)  # 10:30 IST
            for day in range(1, 6):
                for hour in (0, 3, 6):
                    st = base + timedelta(days=day, hours=hour)
                    s.add(InterviewSlot(campaign_id=campaign.id, start_time=st, end_time=st + timedelta(minutes=45),
                                        interviewer_name="Priya Raman", location_or_link="Google Meet (link sent by email)"))

        phone = normalize_phone(phone)
        cand = (await s.execute(select(Candidate).where(Candidate.organization_id == org.id,
                                                         Candidate.phone_number == phone))).scalar_one_or_none()
        if cand is None:
            cand = Candidate(organization_id=org.id, full_name=name, phone_number=phone, current_location="Pune",
                             current_company="Infosys", skills=["python", "django"])
            s.add(cand)
            await s.flush()
        if not await has_consent(s, cand.id, ConsentType.CALLING):
            record_consent(s, cand.id, ConsentType.CALLING, ConsentStatus.GRANTED, ConsentSource.MANUAL,
                           evidence="seed_demo.py (tester's own number)")
        link = (await s.execute(select(CampaignCandidate).where(CampaignCandidate.campaign_id == campaign.id,
                                                                CampaignCandidate.candidate_id == cand.id))).scalar_one_or_none()
        if link is None:
            s.add(CampaignCandidate(campaign_id=campaign.id, candidate_id=cand.id))
        await s.commit()
        return {"organization_id": str(org.id), "campaign_id": str(campaign.id), "candidate_id": str(cand.id),
                "admin_email": DEMO_EMAIL, "admin_password": DEMO_PASSWORD}


async def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--phone", default="+919999900001", help="YOUR phone number (E.164 or 10-digit Indian)")
    p.add_argument("--name", default="Test Candidate")
    a = p.parse_args()
    try:
        print(json.dumps(await seed(a.phone, a.name), indent=2))
    finally:
        await dispose_engine()


if __name__ == "__main__":
    asyncio.run(main())

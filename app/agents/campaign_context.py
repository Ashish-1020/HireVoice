"""Everything the agent needs about one call, loaded from the DB when the call starts."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.errors import NotFoundError
from app.models import AgentConfiguration, Call, Campaign, Candidate, ScreeningAnswer, ScreeningQuestion
from app.models.enums import AnswerType, ConversationState


@dataclass(frozen=True)
class QuestionContext:
    id: uuid.UUID
    key: str
    text: str
    answer_type: AnswerType
    choices: list[str] | None
    is_required: bool
    follow_up_hint: str | None


@dataclass
class CallContext:
    call_id: uuid.UUID
    organization_id: uuid.UUID
    campaign_id: uuid.UUID
    candidate_id: uuid.UUID
    state: ConversationState
    # candidate
    candidate_name: str
    # campaign facts (the ONLY facts the agent may state)
    company_name: str
    company_introduction: str
    job_title: str
    job_description: str
    job_location: str | None
    compensation_info: str | None
    required_skills: list[str]
    eligibility_requirements: list[str]
    min_experience_years: Decimal | None
    language: str
    timezone: str
    max_call_duration_seconds: int
    recording: bool
    # agent persona
    agent_name: str
    personality: str | None
    speaking_instructions: str | None
    voice: str
    llm_model: str
    temperature: float
    silence_timeout_seconds: int
    questions: list[QuestionContext] = field(default_factory=list)
    answered_question_keys: set[str] = field(default_factory=set)
    attempt_number: int = 1
    book_only_if_qualified: bool = True

    def transcription_vocabulary(self) -> list[str]:
        """Words the speech-to-text should expect (company, role, skills, names)."""
        words = [self.company_name, self.job_title, self.agent_name, self.candidate_name, *self.required_skills]
        return list(dict.fromkeys(w.strip() for w in words if w and w.strip()))

    @property
    def candidate_first_name(self) -> str:
        return self.candidate_name.split()[0] if self.candidate_name else ""

    @property
    def is_resumed(self) -> bool:
        return bool(self.answered_question_keys)

    def question_by_key(self, key: str) -> QuestionContext | None:
        return next((q for q in self.questions if q.key == key), None)

    def facts(self) -> dict:
        return {
            "company_name": self.company_name,
            "company_introduction": self.company_introduction,
            "job_title": self.job_title,
            "job_description": self.job_description,
            "job_location": self.job_location or "NOT PROVIDED",
            "compensation": self.compensation_info or "NOT PROVIDED - do not guess; say the recruiter will share it",
            "required_skills": self.required_skills,
            "eligibility_requirements": self.eligibility_requirements,
            "minimum_experience_years": float(self.min_experience_years) if self.min_experience_years is not None else None,
        }


async def load_call_context(session: AsyncSession, call_id: uuid.UUID) -> CallContext:
    call = await session.get(Call, call_id)
    if call is None:
        raise NotFoundError("call not found")
    campaign = await session.get(Campaign, call.campaign_id)
    candidate = await session.get(Candidate, call.candidate_id)
    cfg = (
        await session.execute(select(AgentConfiguration).where(AgentConfiguration.campaign_id == campaign.id))
    ).scalar_one_or_none()
    questions = (
        await session.execute(
            select(ScreeningQuestion)
            .where(ScreeningQuestion.campaign_id == campaign.id, ScreeningQuestion.is_active.is_(True))
            .order_by(ScreeningQuestion.position)
        )
    ).scalars().all()
    answered = (
        await session.execute(
            select(ScreeningQuestion.question_key)
            .join(ScreeningAnswer, ScreeningAnswer.question_id == ScreeningQuestion.id)
            .where(ScreeningAnswer.campaign_id == campaign.id, ScreeningAnswer.candidate_id == candidate.id)
        )
    ).scalars().all()
    s = get_settings()
    return CallContext(
        call_id=call.id,
        organization_id=call.organization_id,
        campaign_id=campaign.id,
        candidate_id=candidate.id,
        state=call.conversation_state,
        candidate_name=candidate.full_name,
        company_name=campaign.company_name,
        company_introduction=campaign.company_introduction,
        job_title=campaign.job_title,
        job_description=campaign.job_description,
        job_location=campaign.job_location,
        compensation_info=campaign.compensation_info,
        required_skills=list(campaign.required_skills or []),
        eligibility_requirements=list(campaign.eligibility_requirements or []),
        min_experience_years=campaign.min_experience_years,
        language=campaign.language,
        timezone=campaign.timezone,
        max_call_duration_seconds=campaign.max_call_duration_seconds,
        recording=call.recording_consent,
        agent_name=cfg.agent_name if cfg else "Asha",
        personality=cfg.personality if cfg else None,
        speaking_instructions=cfg.speaking_instructions if cfg else None,
        voice=(cfg.voice if cfg and cfg.voice else s.openai_realtime_voice),
        llm_model=(cfg.llm_model if cfg and cfg.llm_model else s.openai_realtime_model),
        temperature=float(cfg.temperature) if cfg else 0.8,
        silence_timeout_seconds=cfg.silence_timeout_seconds if cfg else 10,
        questions=[
            QuestionContext(id=q.id, key=q.question_key, text=q.question_text, answer_type=q.answer_type,
                            choices=q.choices, is_required=q.is_required, follow_up_hint=q.follow_up_hint)
            for q in questions
        ],
        answered_question_keys=set(answered),
        attempt_number=call.attempt_number,
        book_only_if_qualified=campaign.book_only_if_qualified,
    )

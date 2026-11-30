"""Structured call summaries built from the database (never LLM-invented).

Recruiters see exactly what was confirmed, inferred or left unanswered. No
hiring decision is made here: there is deliberately no score or rejection.
"""

from __future__ import annotations

import uuid
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models import (
    Call,
    Campaign,
    CampaignCandidate,
    Candidate,
    InterviewBooking,
    ScreeningAnswer,
    ScreeningQuestion,
)
from app.models.enums import AnswerConfidence, BookingStatus


async def build_structured_summary(session: AsyncSession, call: Call) -> dict[str, Any]:
    campaign = await session.get(Campaign, call.campaign_id)
    candidate = await session.get(Candidate, call.candidate_id)
    questions = (
        await session.execute(
            select(ScreeningQuestion)
            .where(ScreeningQuestion.campaign_id == call.campaign_id, ScreeningQuestion.is_active.is_(True))
            .order_by(ScreeningQuestion.position)
        )
    ).scalars().all()
    answers = {
        a.question_id: a
        for a in (
            await session.execute(
                select(ScreeningAnswer).where(
                    ScreeningAnswer.campaign_id == call.campaign_id,
                    ScreeningAnswer.candidate_id == call.candidate_id,
                )
            )
        ).scalars()
    }

    answered, inferred, unanswered = [], [], []
    for q in questions:
        a = answers.get(q.id)
        entry = {
            "question_key": q.question_key,
            "question_text": q.question_text,
            "answer": a.answer_text if a else None,
            "normalized_value": a.normalized_value if a else None,
            "confidence": a.confidence.value if a else AnswerConfidence.UNANSWERED.value,
            "is_required": q.is_required,
            "captured_on_this_call": bool(a and a.call_id == call.id),
        }
        if a is None or a.confidence == AnswerConfidence.UNANSWERED:
            unanswered.append(entry)
        elif a.confidence == AnswerConfidence.INFERRED:
            inferred.append(entry)
        else:
            answered.append(entry)

    booking = (
        await session.execute(
            select(InterviewBooking)
            .options(selectinload(InterviewBooking.slot))
            .where(
                InterviewBooking.campaign_id == call.campaign_id,
                InterviewBooking.candidate_id == call.candidate_id,
                InterviewBooking.status == BookingStatus.CONFIRMED,
            )
        )
    ).scalar_one_or_none()
    cc = (
        await session.execute(
            select(CampaignCandidate).where(
                CampaignCandidate.campaign_id == call.campaign_id,
                CampaignCandidate.candidate_id == call.candidate_id,
            )
        )
    ).scalar_one_or_none()

    tz = ZoneInfo(campaign.timezone) if campaign else None
    from app.services.screening_rules import evaluate_candidate
    qualification = await evaluate_candidate(session, call.campaign_id, call.candidate_id, call.id)
    return {
        # HR's screening criteria applied to this candidate's answers (None if no rules are set)
        "qualification": qualification.as_dict() if qualification.has_rules else None,
        "candidate": {"id": str(call.candidate_id), "name": candidate.full_name if candidate else None},
        "campaign": {"id": str(call.campaign_id), "job_title": campaign.job_title if campaign else None},
        "outcome": call.outcome.value if call.outcome else None,
        "final_state": call.conversation_state.value,
        "confirmed_answers": answered,
        "inferred_answers": inferred,
        "unanswered_questions": unanswered,
        "required_questions_missing": [e["question_key"] for e in unanswered if e["is_required"]],
        "interview_booking": (
            {
                "booking_id": str(booking.id),
                "slot_id": str(booking.slot_id),
                "start_time": booking.slot.start_time.astimezone(tz).isoformat() if tz else booking.slot.start_time.isoformat(),
                "interviewer": booking.slot.interviewer_name,
            }
            if booking
            else None
        ),
        "callback_requested_for": cc.callback_time.isoformat() if cc and cc.callback_time else None,
        "opted_out": bool(candidate and candidate.opted_out),
        "duration_seconds": call.duration_seconds,
        "avg_response_latency_ms": call.avg_response_latency_ms,
        "note": "For recruiter review only. HireVoice does not make hiring decisions.",
    }


def fallback_summary_text(structured: dict[str, Any]) -> str:
    """Plain-text summary used when the agent could not write one (e.g. dropped call)."""
    parts = [f"Call ended in state {structured['final_state']}"]
    if structured["outcome"]:
        parts.append(f"outcome {structured['outcome']}")
    n_conf, n_inf = len(structured["confirmed_answers"]), len(structured["inferred_answers"])
    parts.append(f"{n_conf} confirmed and {n_inf} inferred screening answers")
    if structured["required_questions_missing"]:
        parts.append("missing: " + ", ".join(structured["required_questions_missing"]))
    if structured["interview_booking"]:
        parts.append(f"interview booked for {structured['interview_booking']['start_time']}")
    if structured["callback_requested_for"]:
        parts.append(f"callback requested for {structured['callback_requested_for']}")
    return "; ".join(parts) + "."


async def get_call_with_org(session: AsyncSession, organization_id: uuid.UUID, call_id: uuid.UUID) -> Call | None:
    return (
        await session.execute(select(Call).where(Call.id == call_id, Call.organization_id == organization_id))
    ).scalar_one_or_none()

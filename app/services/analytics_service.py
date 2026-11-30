"""Campaign analytics: funnel counts, outcomes, booking rate, latency."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Call, CampaignCandidate, InterviewBooking, InterviewSlot, ScreeningAnswer, ScreeningQuestion
from app.models.enums import AnswerConfidence, BookingStatus, CallStatus


async def campaign_analytics(session: AsyncSession, campaign_id: uuid.UUID) -> dict[str, Any]:
    by_status = dict((await session.execute(
        select(CampaignCandidate.status, func.count()).where(CampaignCandidate.campaign_id == campaign_id)
        .group_by(CampaignCandidate.status))).all())
    total_candidates = sum(by_status.values())

    call_stats = (await session.execute(
        select(func.count(), func.count(Call.answered_at), func.avg(Call.duration_seconds),
               func.avg(Call.avg_response_latency_ms), func.max(Call.p95_response_latency_ms))
        .where(Call.campaign_id == campaign_id))).one()
    total_calls, answered_calls, avg_duration, avg_latency, worst_p95 = call_stats
    by_outcome = {str(k.value if k else "pending"): v for k, v in (await session.execute(
        select(Call.outcome, func.count()).where(Call.campaign_id == campaign_id).group_by(Call.outcome))).all()}
    by_call_status = {k.value: v for k, v in (await session.execute(
        select(Call.status, func.count()).where(Call.campaign_id == campaign_id).group_by(Call.status))).all()}

    bookings = (await session.execute(
        select(func.count()).select_from(InterviewBooking)
        .where(InterviewBooking.campaign_id == campaign_id, InterviewBooking.status == BookingStatus.CONFIRMED)
    )).scalar_one()
    slots = (await session.execute(
        select(func.count(), func.coalesce(func.sum(InterviewSlot.capacity), 0),
               func.coalesce(func.sum(InterviewSlot.booked_count), 0))
        .where(InterviewSlot.campaign_id == campaign_id))).one()

    answers_by_question = [
        {"question_key": key, "answers": int(total), "confirmed": int(confirmed)}
        for key, total, confirmed in (await session.execute(
            select(ScreeningQuestion.question_key, func.count(ScreeningAnswer.id),
                   func.count(ScreeningAnswer.id).filter(ScreeningAnswer.confidence == AnswerConfidence.CONFIRMED))
            .outerjoin(ScreeningAnswer, ScreeningAnswer.question_id == ScreeningQuestion.id)
            .where(ScreeningQuestion.campaign_id == campaign_id)
            .group_by(ScreeningQuestion.question_key, ScreeningQuestion.position)
            .order_by(ScreeningQuestion.position))).all()
    ]

    def rate(a: int, b: int) -> float | None:
        return round(a / b, 4) if b else None

    reached = total_calls - sum(by_call_status.get(s.value, 0) for s in (CallStatus.NO_ANSWER, CallStatus.BUSY))
    return {
        "campaign_id": str(campaign_id),
        "candidates": {"total": total_candidates, "by_status": {k.value: v for k, v in by_status.items()}},
        "calls": {
            "total": total_calls,
            "answered": answered_calls,
            "by_status": by_call_status,
            "by_outcome": by_outcome,
            "answer_rate": rate(answered_calls, total_calls),
            "avg_duration_seconds": round(float(avg_duration), 1) if avg_duration is not None else None,
            "avg_response_latency_ms": round(float(avg_latency)) if avg_latency is not None else None,
            "worst_p95_response_latency_ms": worst_p95,
            "reached_estimate": reached,
        },
        "interviews": {
            "booked": bookings,
            "booking_rate_per_candidate": rate(bookings, total_candidates),
            "booking_rate_per_answered_call": rate(bookings, answered_calls),
            "slots_total": slots[0], "seats_total": int(slots[1]), "seats_booked": int(slots[2]),
        },
        "screening": {"answers_by_question": answers_by_question},
    }

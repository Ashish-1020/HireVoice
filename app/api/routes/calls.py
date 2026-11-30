from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Header, HTTPException, Response, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import CurrentUser, DbSession, reader, writer
from app.models import Call, CallTranscript
from app.schemas.call import CallInitiateRequest, CallOut, CallSummaryOut, TranscriptOut
from app.services import call_service
from app.services.summary_service import build_structured_summary, get_call_with_org
from app.telephony.provider_interface import TelephonyProvider, get_telephony_provider

router = APIRouter(prefix="/calls", tags=["calls"])


async def _call_or_404(session: AsyncSession, user: CurrentUser, call_id: uuid.UUID) -> Call:
    call = await get_call_with_org(session, user.organization_id, call_id)
    if call is None:
        raise HTTPException(status_code=404, detail="call not found")
    return call


@router.post("/initiate", response_model=CallOut)
async def initiate_call(
    req: CallInitiateRequest,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", min_length=8, max_length=128),
    user: CurrentUser = writer,
    session: AsyncSession = DbSession,
    provider: TelephonyProvider = Depends(get_telephony_provider),
):
    """Place an outbound screening call.

    Checks: campaign active, candidate consent, not opted out, calling hours,
    enrollment, retry policy. Send an ``Idempotency-Key`` header (or body field)
    so a retried request never dials the candidate twice.
    """
    key = idempotency_key or req.idempotency_key or f"auto-{uuid.uuid4()}"
    call, created = await call_service.initiate_call(
        session, user.organization_id, req.campaign_id, req.candidate_id, key, provider
    )
    response.status_code = status.HTTP_201_CREATED if created else status.HTTP_200_OK
    return call


@router.get("/{call_id}", response_model=CallOut)
async def get_call(call_id: uuid.UUID, user: CurrentUser = reader, session: AsyncSession = DbSession):
    return await _call_or_404(session, user, call_id)


@router.get("/{call_id}/transcript", response_model=TranscriptOut)
async def get_transcript(call_id: uuid.UUID, user: CurrentUser = reader, session: AsyncSession = DbSession):
    await _call_or_404(session, user, call_id)
    lines = (await session.execute(
        select(CallTranscript).where(CallTranscript.call_id == call_id).order_by(CallTranscript.sequence)
    )).scalars().all()
    return TranscriptOut(call_id=call_id, lines=lines)


@router.get("/{call_id}/summary", response_model=CallSummaryOut)
async def get_summary(call_id: uuid.UUID, user: CurrentUser = reader, session: AsyncSession = DbSession):
    call = await _call_or_404(session, user, call_id)
    structured = call.structured_summary or await build_structured_summary(session, call)
    return CallSummaryOut(call_id=call.id, candidate_id=call.candidate_id, campaign_id=call.campaign_id,
                          outcome=call.outcome, conversation_state=call.conversation_state,
                          summary=call.summary, structured=structured)

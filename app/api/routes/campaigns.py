from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import CurrentUser, DbSession, reader, writer
from app.database.session import get_session_factory
from app.models.enums import CampaignCandidateStatus, CampaignStatus
from app.schemas.call import CampaignBookingItem, CampaignCallItem
from app.schemas.campaign import (
    CampaignCreate,
    CampaignDetailOut,
    CampaignOut,
    CampaignUpdate,
    ScreeningQuestionIn,
    ScreeningQuestionOut,
    ScreeningQuestionUpdate,
)
from app.schemas.candidate import CampaignCandidateOut, StartCallsRequest
from app.schemas.common import Page
from app.services import campaign_ops_service, campaign_service, candidate_service
from app.telephony.provider_interface import TelephonyProvider, get_telephony_provider

router = APIRouter(prefix="/campaigns", tags=["campaigns"])


@router.post("", response_model=CampaignDetailOut, status_code=status.HTTP_201_CREATED)
async def create_campaign(req: CampaignCreate, user: CurrentUser = writer, session: AsyncSession = DbSession):
    return await campaign_service.create_campaign(session, user.organization_id, user.id, req)


@router.get("", response_model=Page[CampaignOut])
async def list_campaigns(
    status_filter: CampaignStatus | None = Query(default=None, alias="status"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    user: CurrentUser = reader,
    session: AsyncSession = DbSession,
):
    items, total = await campaign_service.list_campaigns(
        session, user.organization_id, status=status_filter, limit=limit, offset=offset
    )
    return Page(items=items, total=total, limit=limit, offset=offset)


@router.get("/{campaign_id}", response_model=CampaignDetailOut)
async def get_campaign(campaign_id: uuid.UUID, user: CurrentUser = reader, session: AsyncSession = DbSession):
    return await campaign_service.get_campaign(session, user.organization_id, campaign_id, with_details=True)


@router.patch("/{campaign_id}", response_model=CampaignDetailOut)
async def update_campaign(
    campaign_id: uuid.UUID, req: CampaignUpdate, user: CurrentUser = writer, session: AsyncSession = DbSession
):
    return await campaign_service.update_campaign(session, user.organization_id, campaign_id, req)


@router.post(
    "/{campaign_id}/screening-questions", response_model=ScreeningQuestionOut, status_code=status.HTTP_201_CREATED
)
async def add_question(
    campaign_id: uuid.UUID, req: ScreeningQuestionIn, user: CurrentUser = writer, session: AsyncSession = DbSession
):
    return await campaign_service.add_screening_question(session, user.organization_id, campaign_id, req)


@router.patch("/{campaign_id}/screening-questions/{question_id}", response_model=ScreeningQuestionOut)
async def update_question(
    campaign_id: uuid.UUID, question_id: uuid.UUID, req: ScreeningQuestionUpdate,
    user: CurrentUser = writer, session: AsyncSession = DbSession,
):
    """Edit wording, required flag, or the qualifying rule HR uses for the screening round."""
    return await campaign_service.update_screening_question(session, user.organization_id, campaign_id, question_id, req)


@router.get("/{campaign_id}/candidates", response_model=Page[CampaignCandidateOut])
async def list_campaign_candidates(
    campaign_id: uuid.UUID,
    status_filter: CampaignCandidateStatus | None = Query(default=None, alias="status"),
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    user: CurrentUser = reader,
    session: AsyncSession = DbSession,
):
    items, total = await candidate_service.list_campaign_candidates(
        session, user.organization_id, campaign_id, status=status_filter, limit=limit, offset=offset
    )
    enriched = await campaign_ops_service.enrich_campaign_candidates(session, campaign_id, items)
    return Page(items=enriched, total=total, limit=limit, offset=offset)


@router.post("/{campaign_id}/start-calls")
async def start_calls(
    campaign_id: uuid.UUID,
    req: StartCallsRequest,
    user: CurrentUser = writer,
    provider: TelephonyProvider = Depends(get_telephony_provider),
) -> dict:
    """Call every eligible candidate (or the given ones) now, up to `limit` per click.

    Same safeguards as a single call (consent, opt-out, calling hours, retry policy,
    test-number allowlist). Each candidate attempt has its own idempotency key, so
    repeated clicks never dial anyone twice. There is no background auto-dialer.
    """
    return await campaign_ops_service.start_campaign_calls(
        get_session_factory(), user.organization_id, campaign_id, provider,
        candidate_ids=req.candidate_ids, limit=req.limit,
    )


@router.get("/{campaign_id}/calls", response_model=Page[CampaignCallItem])
async def list_calls(
    campaign_id: uuid.UUID,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    user: CurrentUser = reader,
    session: AsyncSession = DbSession,
):
    items, total = await campaign_ops_service.list_campaign_calls(
        session, user.organization_id, campaign_id, limit=limit, offset=offset)
    return Page(items=items, total=total, limit=limit, offset=offset)


@router.get("/{campaign_id}/bookings", response_model=list[CampaignBookingItem])
async def list_bookings(campaign_id: uuid.UUID, user: CurrentUser = reader, session: AsyncSession = DbSession):
    return await campaign_ops_service.list_campaign_bookings(session, user.organization_id, campaign_id)

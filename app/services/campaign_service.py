from __future__ import annotations

import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.errors import ConflictError, NotFoundError
from app.models import AgentConfiguration, Campaign, ScreeningQuestion
from app.models.enums import CampaignStatus
from app.schemas.campaign import CampaignCreate, CampaignUpdate, ScreeningQuestionIn, ScreeningQuestionUpdate
from app.services.screening_rules import validate_rule


async def create_campaign(
    session: AsyncSession, organization_id: uuid.UUID, user_id: uuid.UUID | None, req: CampaignCreate
) -> Campaign:
    data = req.model_dump(exclude={"agent_configuration", "screening_questions"})
    campaign = Campaign(organization_id=organization_id, created_by_user_id=user_id, **data)
    campaign.agent_configuration = AgentConfiguration(**req.agent_configuration.model_dump())
    campaign.screening_questions = [
        ScreeningQuestion(**q.model_dump(exclude={"position"}), position=q.position if q.position is not None else i)
        for i, q in enumerate(req.screening_questions, start=1)
    ]
    session.add(campaign)
    await session.commit()
    return await get_campaign(session, organization_id, campaign.id, with_details=True)


async def get_campaign(
    session: AsyncSession, organization_id: uuid.UUID, campaign_id: uuid.UUID, *, with_details: bool = False
) -> Campaign:
    stmt = select(Campaign).where(Campaign.id == campaign_id, Campaign.organization_id == organization_id)
    if with_details:
        stmt = stmt.options(
            selectinload(Campaign.agent_configuration), selectinload(Campaign.screening_questions)
        ).execution_options(populate_existing=True)
    campaign = (await session.execute(stmt)).scalar_one_or_none()
    if campaign is None:
        raise NotFoundError("campaign not found")
    return campaign


async def list_campaigns(
    session: AsyncSession,
    organization_id: uuid.UUID,
    *,
    status: CampaignStatus | None,
    limit: int,
    offset: int,
) -> tuple[list[Campaign], int]:
    where = [Campaign.organization_id == organization_id]
    if status is not None:
        where.append(Campaign.status == status)
    total = (await session.execute(select(func.count()).select_from(Campaign).where(*where))).scalar_one()
    rows = (
        await session.execute(
            select(Campaign).where(*where).order_by(Campaign.created_at.desc()).limit(limit).offset(offset)
        )
    ).scalars().all()
    return list(rows), total


async def update_campaign(
    session: AsyncSession, organization_id: uuid.UUID, campaign_id: uuid.UUID, req: CampaignUpdate
) -> Campaign:
    campaign = await get_campaign(session, organization_id, campaign_id)
    changes = req.model_dump(exclude_unset=True)
    for k, v in changes.items():
        setattr(campaign, k, v)
    if campaign.calling_window_start >= campaign.calling_window_end:
        raise ConflictError("calling_window_start must be before calling_window_end")
    await session.commit()
    return await get_campaign(session, organization_id, campaign_id, with_details=True)


async def add_screening_question(
    session: AsyncSession, organization_id: uuid.UUID, campaign_id: uuid.UUID, req: ScreeningQuestionIn
) -> ScreeningQuestion:
    campaign = await get_campaign(session, organization_id, campaign_id, with_details=True)
    if any(q.question_key == req.question_key for q in campaign.screening_questions):
        raise ConflictError(f"question_key '{req.question_key}' already exists in this campaign")
    position = req.position if req.position is not None else len(campaign.screening_questions) + 1
    q = ScreeningQuestion(campaign_id=campaign.id, **req.model_dump(exclude={"position"}), position=position)
    session.add(q)
    await session.commit()
    return q


async def update_screening_question(
    session: AsyncSession, organization_id: uuid.UUID, campaign_id: uuid.UUID, question_id: uuid.UUID,
    req: ScreeningQuestionUpdate,
) -> ScreeningQuestion:
    await get_campaign(session, organization_id, campaign_id)
    q = await session.get(ScreeningQuestion, question_id)
    if q is None or q.campaign_id != campaign_id:
        raise NotFoundError("question not found")
    changes = req.model_dump(exclude_unset=True)
    if "qualifying_rule" in changes:
        try:
            changes["qualifying_rule"] = validate_rule(q.answer_type, changes["qualifying_rule"], q.choices)
        except ValueError as exc:
            raise ConflictError(str(exc), code="invalid_rule") from exc
    for k, v in changes.items():
        setattr(q, k, v)
    await session.commit()
    return q

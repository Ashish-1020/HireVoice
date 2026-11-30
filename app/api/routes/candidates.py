from __future__ import annotations

import uuid

from fastapi import APIRouter, File, Form, HTTPException, Response, UploadFile, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import CurrentUser, DbSession, admin, reader, writer
from app.models import CandidateConsent
from app.schemas.candidate import CandidateCreate, CandidateOut, ConsentCreate, ConsentOut, CsvUploadResult
from app.services import candidate_service
from app.services.candidate_service import MAX_CSV_BYTES
from app.services.consent_service import record_consent

router = APIRouter(prefix="/candidates", tags=["candidates"])


@router.post("", response_model=CandidateOut)
async def create_candidate(
    req: CandidateCreate, response: Response, user: CurrentUser = writer, session: AsyncSession = DbSession
):
    """Creates the candidate (or returns the existing one with the same phone number)."""
    candidate, created = await candidate_service.create_candidate(session, user.organization_id, user.id, req)
    response.status_code = status.HTTP_201_CREATED if created else status.HTTP_200_OK
    return candidate


@router.post("/upload", response_model=CsvUploadResult)
async def upload_candidates(
    file: UploadFile = File(..., description="UTF-8 CSV"),
    campaign_id: uuid.UUID | None = Form(default=None),
    user: CurrentUser = writer,
    session: AsyncSession = DbSession,
):
    if file.filename and not file.filename.lower().endswith(".csv"):
        raise HTTPException(status_code=400, detail="file must be a .csv")
    content = await file.read(MAX_CSV_BYTES + 1)
    try:
        return await candidate_service.upload_csv(
            session, user.organization_id, user.id, content, file.filename or "upload.csv", campaign_id
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/{candidate_id}", response_model=CandidateOut)
async def get_candidate(candidate_id: uuid.UUID, user: CurrentUser = reader, session: AsyncSession = DbSession):
    return await candidate_service.get_candidate(session, user.organization_id, candidate_id)


@router.post("/{candidate_id}/consents", response_model=ConsentOut, status_code=status.HTTP_201_CREATED)
async def add_consent(
    candidate_id: uuid.UUID, req: ConsentCreate, user: CurrentUser = writer, session: AsyncSession = DbSession
):
    await candidate_service.get_candidate(session, user.organization_id, candidate_id)
    consent = record_consent(
        session, candidate_id, req.consent_type, req.status, req.source,
        evidence=req.evidence, recorded_by_user_id=user.id, expires_at=req.expires_at,
    )
    await session.commit()
    return consent


@router.get("/{candidate_id}/consents", response_model=list[ConsentOut])
async def list_consents(candidate_id: uuid.UUID, user: CurrentUser = reader, session: AsyncSession = DbSession):
    await candidate_service.get_candidate(session, user.organization_id, candidate_id)
    rows = await session.execute(
        select(CandidateConsent)
        .where(CandidateConsent.candidate_id == candidate_id)
        .order_by(CandidateConsent.effective_at.desc())
    )
    return rows.scalars().all()


@router.delete("/{candidate_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_candidate_data(candidate_id: uuid.UUID, user: CurrentUser = admin, session: AsyncSession = DbSession):
    """Erase the candidate's personal data (transcripts, answers, contact details)."""
    await candidate_service.anonymize_candidate(session, user.organization_id, candidate_id)

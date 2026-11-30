from __future__ import annotations

import csv
import io
import uuid
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation

from pydantic import EmailStr, TypeAdapter, ValidationError
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.errors import NotFoundError
from app.models import (
    Call,
    CallTranscript,
    CampaignCandidate,
    Candidate,
    ScreeningAnswer,
)
from app.models.enums import CampaignCandidateStatus, ConsentSource, ConsentStatus, ConsentType
from app.schemas.candidate import CandidateCreate, CsvRowError, CsvUploadResult
from app.services.campaign_service import get_campaign
from app.services.consent_service import record_consent
from app.utils.phone import normalize_phone

MAX_CSV_BYTES = 2 * 1024 * 1024
MAX_CSV_ROWS = 5000
REQUIRED_COLUMNS = {"full_name", "phone_number"}
TRUTHY = {"yes", "y", "true", "1", "granted"}
FALSY = {"", "no", "n", "false", "0"}
_email = TypeAdapter(EmailStr)


async def get_candidate(session: AsyncSession, organization_id: uuid.UUID, candidate_id: uuid.UUID) -> Candidate:
    c = (
        await session.execute(
            select(Candidate).where(Candidate.id == candidate_id, Candidate.organization_id == organization_id)
        )
    ).scalar_one_or_none()
    if c is None:
        raise NotFoundError("candidate not found")
    return c


async def _find_by_phone(session: AsyncSession, organization_id: uuid.UUID, phone: str) -> Candidate | None:
    return (
        await session.execute(
            select(Candidate).where(Candidate.organization_id == organization_id, Candidate.phone_number == phone)
        )
    ).scalar_one_or_none()


async def enroll(session: AsyncSession, campaign_id: uuid.UUID, candidate_id: uuid.UUID) -> bool:
    """Enroll candidate in campaign. Returns False if already enrolled."""
    exists = (
        await session.execute(
            select(CampaignCandidate.id).where(
                CampaignCandidate.campaign_id == campaign_id, CampaignCandidate.candidate_id == candidate_id
            )
        )
    ).scalar_one_or_none()
    if exists:
        return False
    session.add(CampaignCandidate(campaign_id=campaign_id, candidate_id=candidate_id))
    return True


async def create_candidate(
    session: AsyncSession, organization_id: uuid.UUID, user_id: uuid.UUID | None, req: CandidateCreate
) -> tuple[Candidate, bool]:
    """Create (or reuse by phone) a candidate. Returns (candidate, created)."""
    if req.campaign_id:
        await get_campaign(session, organization_id, req.campaign_id)

    candidate = await _find_by_phone(session, organization_id, req.phone_number)
    created = candidate is None
    if created:
        candidate = Candidate(
            organization_id=organization_id,
            **req.model_dump(
                exclude={"campaign_id", "calling_consent", "recording_consent", "consent_source", "consent_evidence"}
            ),
        )
        session.add(candidate)
        await session.flush()

    for wanted, ctype in ((req.calling_consent, ConsentType.CALLING), (req.recording_consent, ConsentType.RECORDING)):
        if wanted:
            record_consent(
                session, candidate.id, ctype, ConsentStatus.GRANTED, req.consent_source,
                evidence=req.consent_evidence, recorded_by_user_id=user_id,
            )
    if req.campaign_id:
        await enroll(session, req.campaign_id, candidate.id)
    await session.commit()
    return candidate, created


def _flag(value: str | None, column: str) -> bool:
    v = (value or "").strip().lower()
    if v in TRUTHY:
        return True
    if v in FALSY:
        return False
    raise ValueError(f"{column} must be yes/no")


async def upload_csv(
    session: AsyncSession,
    organization_id: uuid.UUID,
    user_id: uuid.UUID | None,
    content: bytes,
    filename: str,
    campaign_id: uuid.UUID | None,
) -> CsvUploadResult:
    """Validate every row first; rows with errors are reported and skipped.

    Columns: full_name*, phone_number*, email, current_location, current_company,
    total_experience_years, skills (separated by ';'), external_ref,
    consent_calling (yes/no), consent_recording (yes/no).
    """
    if campaign_id:
        await get_campaign(session, organization_id, campaign_id)
    if len(content) > MAX_CSV_BYTES:
        raise ValueError(f"file too large (max {MAX_CSV_BYTES // 1024} KB)")
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError("file must be UTF-8 encoded CSV") from exc

    reader = csv.DictReader(io.StringIO(text))
    headers = {h.strip().lower() for h in (reader.fieldnames or []) if h}
    missing = REQUIRED_COLUMNS - headers
    if missing:
        raise ValueError(f"missing required column(s): {', '.join(sorted(missing))}")

    result = CsvUploadResult(total_rows=0, created=0, existing=0, enrolled=0, consents_recorded=0, errors=[])
    seen_phones: set[str] = set()

    for line_no, raw in enumerate(reader, start=2):  # header is line 1
        result.total_rows += 1
        if result.total_rows > MAX_CSV_ROWS:
            raise ValueError(f"too many rows (max {MAX_CSV_ROWS})")
        row = {(k or "").strip().lower(): (v or "").strip() for k, v in raw.items() if k}
        try:
            name = row.get("full_name", "")
            if not name:
                raise ValueError("full_name is required")
            if len(name) > 200:
                raise ValueError("full_name too long")
            phone = normalize_phone(row.get("phone_number", ""))
            if phone in seen_phones:
                raise ValueError("duplicate phone_number within file")
            email = row.get("email") or None
            if email:
                try:
                    email = str(_email.validate_python(email))
                except ValidationError as exc:
                    raise ValueError("invalid email") from exc
            exp_raw = row.get("total_experience_years") or None
            experience = None
            if exp_raw:
                try:
                    experience = Decimal(exp_raw)
                except InvalidOperation as exc:
                    raise ValueError("total_experience_years must be a number") from exc
                if not (0 <= experience <= 60):
                    raise ValueError("total_experience_years must be between 0 and 60")
            consent_calling = _flag(row.get("consent_calling"), "consent_calling")
            consent_recording = _flag(row.get("consent_recording"), "consent_recording")
        except ValueError as exc:
            result.errors.append(CsvRowError(row=line_no, error=str(exc)))
            continue

        seen_phones.add(phone)
        candidate = await _find_by_phone(session, organization_id, phone)
        if candidate is None:
            candidate = Candidate(
                organization_id=organization_id,
                full_name=name,
                phone_number=phone,
                email=email,
                current_location=row.get("current_location") or None,
                current_company=row.get("current_company") or None,
                total_experience_years=experience,
                skills=[s.strip() for s in row.get("skills", "").split(";") if s.strip()],
                external_ref=row.get("external_ref") or None,
            )
            session.add(candidate)
            await session.flush()
            result.created += 1
        else:
            result.existing += 1

        evidence = f"csv:{filename}:line{line_no}"
        for wanted, ctype in ((consent_calling, ConsentType.CALLING), (consent_recording, ConsentType.RECORDING)):
            if wanted:
                record_consent(session, candidate.id, ctype, ConsentStatus.GRANTED, ConsentSource.CSV_UPLOAD,
                               evidence=evidence, recorded_by_user_id=user_id)
                result.consents_recorded += 1
        if campaign_id and await enroll(session, campaign_id, candidate.id):
            result.enrolled += 1

    await session.commit()
    return result


async def list_campaign_candidates(
    session: AsyncSession,
    organization_id: uuid.UUID,
    campaign_id: uuid.UUID,
    *,
    status: CampaignCandidateStatus | None,
    limit: int,
    offset: int,
) -> tuple[list[CampaignCandidate], int]:
    await get_campaign(session, organization_id, campaign_id)
    where = [CampaignCandidate.campaign_id == campaign_id]
    if status:
        where.append(CampaignCandidate.status == status)
    total = (
        await session.execute(select(func.count()).select_from(CampaignCandidate).where(*where))
    ).scalar_one()
    rows = (
        await session.execute(
            select(CampaignCandidate)
            .where(*where)
            .options(selectinload(CampaignCandidate.candidate))
            .order_by(CampaignCandidate.created_at)
            .limit(limit)
            .offset(offset)
        )
    ).scalars().all()
    return list(rows), total


async def anonymize_candidate(session: AsyncSession, organization_id: uuid.UUID, candidate_id: uuid.UUID) -> None:
    """Right-to-erasure: remove personal data but keep anonymous aggregate rows
    (call counts, outcomes) so campaign analytics stay correct."""
    candidate = await get_candidate(session, organization_id, candidate_id)
    call_ids = select(Call.id).where(Call.candidate_id == candidate.id).scalar_subquery()
    await session.execute(delete(CallTranscript).where(CallTranscript.call_id.in_(call_ids)))
    await session.execute(
        update(ScreeningAnswer)
        .where(ScreeningAnswer.candidate_id == candidate.id)
        .values(answer_text=None, normalized_value=None)
    )
    await session.execute(
        update(Call)
        .where(Call.candidate_id == candidate.id)
        .values(summary=None, structured_summary=None, recording_url=None, to_number="+10000000000",
                state_context={})
    )
    candidate.full_name = "[deleted]"
    candidate.phone_number = f"+1999{str(candidate.id.int)[-11:]}"  # unique, valid, non-dialable placeholder
    candidate.email = None
    candidate.current_location = None
    candidate.current_company = None
    candidate.skills = []
    candidate.notes = None
    candidate.external_ref = None
    candidate.opted_out = True  # never call again
    candidate.opted_out_at = candidate.opted_out_at or datetime.now(UTC)
    candidate.anonymized_at = datetime.now(UTC)
    await session.commit()

"""Consent is an append-only audit trail; the newest record per type wins."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import PolicyViolation
from app.models import Candidate, CandidateConsent
from app.models.enums import ConsentSource, ConsentStatus, ConsentType


def record_consent(
    session: AsyncSession,
    candidate_id: uuid.UUID,
    consent_type: ConsentType,
    status: ConsentStatus,
    source: ConsentSource,
    *,
    evidence: str | None = None,
    recorded_by_user_id: uuid.UUID | None = None,
    expires_at: datetime | None = None,
) -> CandidateConsent:
    consent = CandidateConsent(
        candidate_id=candidate_id,
        consent_type=consent_type,
        status=status,
        source=source,
        evidence=evidence,
        recorded_by_user_id=recorded_by_user_id,
        expires_at=expires_at,
        effective_at=datetime.now(UTC),
    )
    session.add(consent)
    return consent


async def latest_consent(
    session: AsyncSession, candidate_id: uuid.UUID, consent_type: ConsentType
) -> CandidateConsent | None:
    return (
        await session.execute(
            select(CandidateConsent)
            .where(CandidateConsent.candidate_id == candidate_id, CandidateConsent.consent_type == consent_type)
            .order_by(CandidateConsent.effective_at.desc(), CandidateConsent.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


async def has_consent(
    session: AsyncSession, candidate_id: uuid.UUID, consent_type: ConsentType, *, at: datetime | None = None
) -> bool:
    c = await latest_consent(session, candidate_id, consent_type)
    if c is None or c.status != ConsentStatus.GRANTED:
        return False
    at = at or datetime.now(UTC)
    return c.expires_at is None or c.expires_at > at


async def assert_can_call(session: AsyncSession, candidate: Candidate) -> None:
    """Raise PolicyViolation unless this candidate may be called right now."""
    if candidate.anonymized_at is not None:
        raise PolicyViolation("candidate data has been deleted", code="candidate_deleted")
    if candidate.opted_out:
        raise PolicyViolation("candidate has opted out of recruitment calls", code="opted_out")
    if not await has_consent(session, candidate.id, ConsentType.CALLING):
        raise PolicyViolation("no valid calling consent on record for this candidate", code="no_consent")

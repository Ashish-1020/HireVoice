"""Consent verification and calling-hour restrictions."""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta

import pytest

from app.core.config import get_settings
from app.core.errors import PolicyViolation
from app.models import Campaign
from app.models.enums import ConsentSource, ConsentStatus, ConsentType
from app.services.calling_policy import is_within_calling_hours
from app.services.consent_service import assert_can_call, has_consent, record_consent
from tests.factories import create_candidate


async def test_consent_lifecycle(session_factory, org) -> None:
    async with session_factory() as s:
        cand = await create_candidate(s, org.id, consent=False)
        assert not await has_consent(s, cand.id, ConsentType.CALLING)
        with pytest.raises(PolicyViolation) as e:
            await assert_can_call(s, cand)
        assert e.value.code == "no_consent"

        record_consent(s, cand.id, ConsentType.CALLING, ConsentStatus.GRANTED, ConsentSource.MANUAL)
        await s.commit()
        assert await has_consent(s, cand.id, ConsentType.CALLING)
        await assert_can_call(s, cand)

        # Recording consent is independent of calling consent.
        assert not await has_consent(s, cand.id, ConsentType.RECORDING)

        # Latest record wins: revocation blocks calls.
        record_consent(s, cand.id, ConsentType.CALLING, ConsentStatus.REVOKED, ConsentSource.MANUAL)
        await s.commit()
        assert not await has_consent(s, cand.id, ConsentType.CALLING)


async def test_expired_consent_is_invalid(session_factory, org) -> None:
    async with session_factory() as s:
        cand = await create_candidate(s, org.id, consent=False)
        record_consent(s, cand.id, ConsentType.CALLING, ConsentStatus.GRANTED, ConsentSource.MANUAL,
                       expires_at=datetime.now(UTC) - timedelta(days=1))
        await s.commit()
        assert not await has_consent(s, cand.id, ConsentType.CALLING)


async def test_opted_out_candidate_cannot_be_called(session_factory, org) -> None:
    async with session_factory() as s:
        cand = await create_candidate(s, org.id, consent=True, opted_out=True)
        with pytest.raises(PolicyViolation) as e:
            await assert_can_call(s, cand)
        assert e.value.code == "opted_out"


def test_calling_hours_use_campaign_timezone(monkeypatch) -> None:
    s = get_settings()
    monkeypatch.setattr(s, "calling_hours_start", time(9, 0))
    monkeypatch.setattr(s, "calling_hours_end", time(20, 0))
    camp = Campaign(timezone="Asia/Kolkata", calling_window_start=time(10, 0), calling_window_end=time(18, 0))
    # 05:00 UTC = 10:30 IST -> allowed
    assert is_within_calling_hours(camp, datetime(2030, 1, 7, 5, 0, tzinfo=UTC))
    # 03:00 UTC = 08:30 IST -> before both windows
    assert not is_within_calling_hours(camp, datetime(2030, 1, 7, 3, 0, tzinfo=UTC))
    # 13:00 UTC = 18:30 IST -> inside global window but after campaign window
    assert not is_within_calling_hours(camp, datetime(2030, 1, 7, 13, 0, tzinfo=UTC))

"""Calling-hour restrictions: a call may start only inside BOTH the global
window (settings) and the campaign's window, in the campaign's timezone."""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from app.core.config import get_settings
from app.core.errors import PolicyViolation
from app.models import Campaign


def is_within_calling_hours(campaign: Campaign, now: datetime | None = None) -> bool:
    s = get_settings()
    now = now or datetime.now(UTC)
    local = now.astimezone(ZoneInfo(campaign.timezone)).time()
    start = max(s.calling_hours_start, campaign.calling_window_start)
    end = min(s.calling_hours_end, campaign.calling_window_end)
    return start <= local < end


def assert_within_calling_hours(campaign: Campaign, now: datetime | None = None) -> None:
    if not is_within_calling_hours(campaign, now):
        s = get_settings()
        start = max(s.calling_hours_start, campaign.calling_window_start)
        end = min(s.calling_hours_end, campaign.calling_window_end)
        raise PolicyViolation(
            f"outside permitted calling hours ({start:%H:%M}-{end:%H:%M} {campaign.timezone})",
            code="outside_calling_hours",
        )

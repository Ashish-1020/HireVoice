"""Background maintenance worker.

    python -m app.workers.maintenance            # loop forever (docker compose service "worker")
    python -m app.workers.maintenance --once     # single pass (cron)

Jobs:
* recover_stale_calls: close calls stuck mid-conversation (crash, lost stream)
* purge_expired_data: enforce each organization's data_retention_days by
  deleting transcripts and anonymising answers/summaries of old calls.

There is deliberately NO automatic redialing: retries only happen when a
recruiter (or your own scheduler) calls POST /calls/initiate, which enforces
the campaign's retry policy, consent and calling hours.
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, select, update

from app.core.config import get_settings
from app.core.logging import configure_logging, get_logger
from app.database.session import dispose_engine, get_session_factory
from app.models import Call, CallTranscript, Organization, ScreeningAnswer
from app.services.call_service import recover_stale_calls
from app.services.notification_service import dispatch_pending

log = get_logger("hirevoice.worker")
INTERVAL_SECONDS = 60
EMAIL_INTERVAL_SECONDS = 15


async def purge_expired_data(session, now: datetime | None = None) -> int:
    now = now or datetime.now(UTC)
    purged = 0
    for org_id, days in (await session.execute(select(Organization.id, Organization.data_retention_days))).all():
        cutoff = now - timedelta(days=days)
        old_calls = select(Call.id).where(Call.organization_id == org_id, Call.created_at < cutoff).scalar_subquery()
        res = await session.execute(delete(CallTranscript).where(CallTranscript.call_id.in_(old_calls)))
        purged += res.rowcount or 0
        await session.execute(update(ScreeningAnswer).where(ScreeningAnswer.call_id.in_(old_calls))
                              .values(answer_text=None))
        await session.execute(update(Call).where(Call.id.in_(old_calls), Call.summary.is_not(None))
                              .values(summary="[purged by retention policy]", recording_url=None))
    await session.commit()
    return purged


async def run_once() -> None:
    sf = get_session_factory()
    async with sf() as s:
        recovered = await recover_stale_calls(s)
    async with sf() as s:
        purged = await purge_expired_data(s)
    if recovered or purged:
        log.info("maintenance pass", extra={"recovered_calls": len(recovered), "purged_transcript_lines": purged})


async def send_due_emails() -> None:
    """Interview confirmation/cancellation emails: retries + anything the fast path missed."""
    await dispatch_pending(get_session_factory())


async def main() -> None:
    s = get_settings()
    configure_logging(s.log_level)
    p = argparse.ArgumentParser()
    p.add_argument("--once", action="store_true")
    once = p.parse_args().once
    log.info("worker started", extra={"email_provider": s.email_provider, "maintenance_every_s": INTERVAL_SECONDS,
                                      "email_check_every_s": EMAIL_INTERVAL_SECONDS})
    try:
        ticks = 0
        while True:
            try:
                await send_due_emails()
            except Exception:  # noqa: BLE001
                log.exception("email pass failed")
            if ticks % (INTERVAL_SECONDS // EMAIL_INTERVAL_SECONDS) == 0:
                try:
                    await run_once()
                except Exception:  # noqa: BLE001
                    log.exception("maintenance pass failed")
            if once:
                break
            ticks += 1
            await asyncio.sleep(EMAIL_INTERVAL_SECONDS)
    finally:
        await dispose_engine()


if __name__ == "__main__":
    asyncio.run(main())

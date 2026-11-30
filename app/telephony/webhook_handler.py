"""Exotel StatusCallback processing — idempotent and monotonic.

Source: https://docs.exotel.com/exotel-agentstream/statuscallback
  Event callbacks carry CallSid, EventType (ringing|answered|terminal), Status,
  ConversationDuration (terminal), RecordingUrl (terminal, if recorded),
  CustomField, Legs... Exotel retries on 429/5xx/timeouts, so the same event
  can arrive more than once: we dedupe on (CallSid, EventType, Status).
  Default callbacks (no StatusCallbackEvents) carry CallSid, Status,
  RecordingUrl, DateUpdated.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.models import Call, WebhookEvent
from app.models.enums import CallStatus, TelephonyProvider, WebhookProcessingStatus
from app.models.enums import ConversationState as S
from app.services import call_service
from app.telephony.exotel_client import map_exotel_status

log = get_logger(__name__)

# Telephony status may only move forward; a late "ringing" never undoes "completed".
_RANK = {CallStatus.QUEUED: 0, CallStatus.INITIATED: 1, CallStatus.RINGING: 2, CallStatus.IN_PROGRESS: 3,
         CallStatus.COMPLETED: 4, CallStatus.NO_ANSWER: 4, CallStatus.BUSY: 4, CallStatus.FAILED: 4,
         CallStatus.CANCELED: 4}
_PRE_CONVERSATION = (S.INITIALIZING, S.CALLING, S.CONNECTED)


def _int(v: Any) -> int | None:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


async def process_exotel_callback(
    session: AsyncSession, payload: dict[str, Any], *, call_id: uuid.UUID | None, token_valid: bool, endpoint: str
) -> str:
    """Returns 'processed' | 'duplicate' | 'ignored'."""
    call_sid = str(payload.get("CallSid") or "")
    event_type = str(payload.get("EventType") or endpoint)
    status_raw = str(payload.get("Status") or "")
    idem = f"{call_sid}:{event_type}:{status_raw}".lower()

    ins = (
        pg_insert(WebhookEvent)
        .values(id=uuid.uuid4(), provider=TelephonyProvider.EXOTEL, event_type=event_type, idempotency_key=idem,
                provider_call_id=call_sid or None, payload=payload, signature_valid=token_valid,
                processing_status=WebhookProcessingStatus.RECEIVED)
        .on_conflict_do_nothing(constraint="uq_webhook_events_provider_idempotency_key")
        .returning(WebhookEvent.id)
    )
    event_id = (await session.execute(ins)).scalar_one_or_none()
    await session.commit()
    if event_id is None:
        prior = (await session.execute(
            select(WebhookEvent).where(WebhookEvent.provider == TelephonyProvider.EXOTEL,
                                       WebhookEvent.idempotency_key == idem).with_for_update())).scalar_one()
        if prior.processing_status != WebhookProcessingStatus.FAILED:
            await session.commit()
            log.info("duplicate webhook ignored", extra={"idempotency_key": idem})
            return "duplicate"
        # Previous attempt failed: the provider's retry gets processed again.
        prior.processing_status = WebhookProcessingStatus.RECEIVED
        prior.error = None
        event_id = prior.id
        await session.commit()

    event = await session.get(WebhookEvent, event_id)
    try:
        call = None
        if call_id is not None:
            call = await session.get(Call, call_id, with_for_update=True)
        if call is None and call_sid:
            call = (await session.execute(
                select(Call).where(Call.provider == TelephonyProvider.EXOTEL, Call.provider_call_id == call_sid)
                .with_for_update())).scalar_one_or_none()
        if call is None:
            event.processing_status = WebhookProcessingStatus.IGNORED
            event.error = "no matching call"
            event.processed_at = datetime.now(UTC)
            await session.commit()
            return "ignored"

        event.call_id = call.id
        if call_sid and not call.provider_call_id:
            call.provider_call_id = call_sid

        new_status = CallStatus.IN_PROGRESS if event_type.lower() == "answered" else map_exotel_status(status_raw)
        if new_status and _RANK[new_status] >= _RANK[call.status]:
            call.status = new_status
        if event_type.lower() == "answered":
            call.answered_at = call.answered_at or datetime.now(UTC)

        terminal = new_status is not None and _RANK[new_status] == 4
        if terminal:
            call.ended_at = call.ended_at or datetime.now(UTC)
            duration = _int(payload.get("ConversationDuration") or payload.get("Duration"))
            if duration is not None:
                call.duration_seconds = duration
            if payload.get("RecordingUrl") and call.recording_consent:
                call.recording_url = str(payload["RecordingUrl"])
            if new_status != CallStatus.COMPLETED and not call.failure_reason:
                call.failure_reason = f"telephony status: {new_status.value}"

        event.processing_status = WebhookProcessingStatus.PROCESSED
        event.processed_at = datetime.now(UTC)
        await session.commit()

        # Never reached a conversation (no answer / busy / failed): close it out.
        # Live conversations are finalized by the media bridge when the stream stops.
        if terminal and call.conversation_state in _PRE_CONVERSATION and call.outcome is None:
            await call_service.finalize_incomplete_call(session, call.id, f"call {new_status.value}")
        return "processed"
    except Exception as exc:
        await session.rollback()
        event = await session.get(WebhookEvent, event_id)
        event.processing_status = WebhookProcessingStatus.FAILED
        event.error = repr(exc)[:2000]
        await session.commit()
        raise

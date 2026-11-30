"""Exotel StatusCallback endpoints.

Exotel documents no signature on callbacks, so authenticity comes from the
per-call HMAC token we put in the StatusCallback URL when placing the call.
Requests without a valid token are rejected. Handlers are idempotent because
Exotel retries on 429/5xx/timeouts.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import DbSession
from app.core.logging import get_logger
from app.core.metrics import WEBHOOKS
from app.core.security import verify_call_url_token
from app.telephony.webhook_handler import process_exotel_callback

router = APIRouter(prefix="/webhooks/exotel", tags=["webhooks"])
log = get_logger(__name__)

MAX_BODY = 64 * 1024


async def _payload(request: Request) -> dict[str, Any]:
    body = await request.body()
    if len(body) > MAX_BODY:
        raise HTTPException(status_code=413, detail="payload too large")
    ctype = request.headers.get("content-type", "")
    if "application/json" in ctype:
        try:
            data = json.loads(body or b"{}")
        except json.JSONDecodeError as exc:
            raise HTTPException(status_code=400, detail="invalid JSON") from exc
        if not isinstance(data, dict):
            raise HTTPException(status_code=400, detail="expected a JSON object")
        return data
    form = await request.form()  # multipart/form-data (Exotel default) or urlencoded
    return {k: v for k, v in form.items() if isinstance(v, str)}


async def _handle(request: Request, session: AsyncSession, call_id: uuid.UUID | None, token: str | None,
                  endpoint: str) -> dict[str, str]:
    if call_id is None or not verify_call_url_token(call_id, "status", token):
        WEBHOOKS.labels("exotel", "rejected").inc()
        log.warning("rejected exotel webhook with invalid token", extra={"path": request.url.path})
        raise HTTPException(status_code=401, detail="invalid callback token")
    payload = await _payload(request)
    try:
        result = await process_exotel_callback(session, payload, call_id=call_id, token_valid=True,
                                               endpoint=endpoint)
    except Exception:
        WEBHOOKS.labels("exotel", "error").inc()
        raise  # 5xx -> Exotel retries; the stored event is reprocessed
    WEBHOOKS.labels("exotel", result).inc()
    return {"status": result}


@router.post("/status")
async def exotel_status(request: Request, call_id: uuid.UUID | None = Query(default=None),
                        token: str | None = Query(default=None), session: AsyncSession = DbSession):
    """Default (end-of-call) StatusCallback: CallSid, Status, RecordingUrl, DateUpdated."""
    return await _handle(request, session, call_id, token, "status")


@router.post("/events")
async def exotel_events(request: Request, call_id: uuid.UUID | None = Query(default=None),
                        token: str | None = Query(default=None), session: AsyncSession = DbSession):
    """Event StatusCallbacks (ringing / answered / terminal) from the Connect Voice AI API."""
    return await _handle(request, session, call_id, token, "event")

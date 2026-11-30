"""Exotel "Connect Voice AI" outbound call API.

Source: https://docs.exotel.com/exotel-agentstream/connect-voice-ai-api
  POST https://{subdomain}/v1/Accounts/{AccountSid}/Calls/connect
  HTTP Basic auth (API key : API token), multipart form fields:
    From (number to call, E.164), CallerId (your ExoPhone),
    StreamUrl (ws:// or wss://, <= 600 chars), StreamType=bidirectional,
    Record, TimeLimit, CustomField (<= 128 chars), StatusCallback,
    StatusCallbackEvents[] (ringing/answered/terminal), StatusCallbackContentType.
  Response JSON: {"Call": {"Sid": ..., "Status": ..., ...}}
The feature must be enabled on the Exotel account (contact Exotel support).
"""

from __future__ import annotations

import re
from typing import Any

import httpx

from app.core.config import get_settings
from app.core.errors import ProviderError
from app.core.logging import get_logger
from app.models.enums import CallStatus
from app.models.enums import TelephonyProvider as ProviderName
from app.telephony.provider_interface import OutboundCallRequest, OutboundCallResult

log = get_logger(__name__)

EXOTEL_STATUS_MAP: dict[str, CallStatus] = {
    "queued": CallStatus.QUEUED,
    "ringing": CallStatus.RINGING,
    "in-progress": CallStatus.IN_PROGRESS,
    "completed": CallStatus.COMPLETED,
    "failed": CallStatus.FAILED,
    "busy": CallStatus.BUSY,
    "no-answer": CallStatus.NO_ANSWER,
    "canceled": CallStatus.CANCELED,
}

MAX_STREAM_URL = 600
MAX_CUSTOM_FIELD = 128


def map_exotel_status(raw: str | None) -> CallStatus | None:
    return EXOTEL_STATUS_MAP.get((raw or "").strip().lower())


class ExotelClient:
    name = ProviderName.EXOTEL

    def __init__(self, *, account_sid: str, api_key: str, api_token: str, subdomain: str, caller_id: str,
                 transport: httpx.AsyncBaseTransport | None = None, timeout: float = 15.0) -> None:
        self.account_sid = account_sid
        self._auth = (api_key, api_token)
        self.base_url = f"https://{subdomain}/v1/Accounts/{account_sid}"
        self.caller_id = caller_id
        self._transport = transport
        self._timeout = timeout

    @classmethod
    def from_settings(cls) -> ExotelClient:
        s = get_settings()
        missing = [n for n, v in (("EXOTEL_ACCOUNT_SID", s.exotel_account_sid), ("EXOTEL_API_KEY", s.exotel_api_key),
                                  ("EXOTEL_API_TOKEN", s.exotel_api_token), ("EXOTEL_CALLER_ID", s.exotel_caller_id))
                   if not v or (hasattr(v, "get_secret_value") and not v.get_secret_value())]
        if missing:
            raise ProviderError(f"Exotel is not configured: missing {', '.join(missing)}")
        return cls(account_sid=s.exotel_account_sid, api_key=s.exotel_api_key.get_secret_value(),
                   api_token=s.exotel_api_token.get_secret_value(), subdomain=s.exotel_subdomain,
                   caller_id=s.exotel_caller_id)

    def build_form(self, req: OutboundCallRequest) -> list[tuple[str, str]]:
        if len(req.stream_url) > MAX_STREAM_URL:
            raise ProviderError("StreamUrl exceeds Exotel's 600 character limit")
        fields: list[tuple[str, str]] = [
            ("From", req.to_number),
            ("CallerId", self.caller_id),
            ("StreamUrl", req.stream_url),
            ("StreamType", "bidirectional"),
            ("Record", "true" if req.record else "false"),
            ("TimeLimit", str(req.time_limit_seconds)),
            ("StatusCallback", req.status_callback_url),
            ("StatusCallbackContentType", "application/json"),
        ]
        fields += [("StatusCallbackEvents[]", ev) for ev in ("ringing", "answered", "terminal")]
        if req.custom_field:
            fields.append(("CustomField", req.custom_field[:MAX_CUSTOM_FIELD]))
        return fields

    async def initiate_call(self, req: OutboundCallRequest) -> OutboundCallResult:
        # multipart/form-data, as in Exotel's curl -F examples
        files = [(k, (None, v)) for k, v in self.build_form(req)]
        url = f"{self.base_url}/Calls/connect"
        async with httpx.AsyncClient(auth=self._auth, timeout=self._timeout, transport=self._transport) as client:
            try:
                resp = await client.post(url, files=files, headers={"Accept": "application/json"})
            except httpx.ConnectError as exc:
                # Request never reached Exotel -> safe to retry once. Never retry
                # after a timeout/response: that could dial the candidate twice.
                log.warning("exotel connect error, retrying once", extra={"error": repr(exc)})
                try:
                    resp = await client.post(url, files=files, headers={"Accept": "application/json"})
                except httpx.HTTPError as exc2:
                    raise ProviderError(f"could not reach Exotel: {exc2!r}") from exc2
            except httpx.HTTPError as exc:
                raise ProviderError(f"Exotel request failed: {exc!r}") from exc

        if resp.status_code >= 400:
            raise ProviderError(f"Exotel returned HTTP {resp.status_code}: {self._error_message(resp)}")
        sid, status_raw, raw = self._parse(resp)
        if not sid:
            raise ProviderError("Exotel response did not include a call Sid")
        return OutboundCallResult(provider_call_id=sid, status=map_exotel_status(status_raw) or CallStatus.INITIATED,
                                  raw=raw)

    @staticmethod
    def _parse(resp: httpx.Response) -> tuple[str | None, str | None, dict[str, Any]]:
        try:
            body = resp.json()
            call = body.get("Call", body) if isinstance(body, dict) else {}
            return call.get("Sid"), call.get("Status"), body
        except ValueError:
            # Exotel's flow API answers in XML (<TwilioResponse>); handle it defensively.
            text = resp.text
            sid = re.search(r"<Sid>([^<]+)</Sid>", text)
            status = re.search(r"<Status>([^<]+)</Status>", text)
            return (sid.group(1) if sid else None, status.group(1) if status else None, {"xml": text[:2000]})

    @staticmethod
    def _error_message(resp: httpx.Response) -> str:
        try:
            body = resp.json()
            rest = body.get("RestException", body) if isinstance(body, dict) else {}
            return str(rest.get("Message") or rest)[:500]
        except ValueError:
            m = re.search(r"<Message>([^<]+)</Message>", resp.text)
            return m.group(1) if m else resp.text[:500]

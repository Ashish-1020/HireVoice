"""Provider-independent telephony contract.

Adding another provider (Twilio, Plivo, ...) means implementing
``TelephonyProvider`` + a media-stream adapter; nothing in the agent, state
machine or services changes.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any, Protocol
from urllib.parse import urlencode, urlparse

from app.core.config import get_settings
from app.core.errors import ProviderError
from app.core.security import call_url_token
from app.models.enums import CallStatus
from app.models.enums import TelephonyProvider as ProviderName


@dataclass(frozen=True)
class OutboundCallRequest:
    call_id: uuid.UUID
    to_number: str              # E.164
    record: bool
    time_limit_seconds: int
    stream_url: str             # wss:// URL of our media WebSocket
    status_callback_url: str    # https:// URL for status webhooks
    custom_field: str | None = None


@dataclass(frozen=True)
class OutboundCallResult:
    provider_call_id: str
    status: CallStatus
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class CallUrls:
    stream_url: str
    status_callback_url: str


class TelephonyProvider(Protocol):
    name: ProviderName

    async def initiate_call(self, req: OutboundCallRequest) -> OutboundCallResult: ...


def build_call_urls(call_id: uuid.UUID) -> CallUrls:
    """URLs we hand to the provider. Each carries an HMAC token bound to the
    call id, because Exotel does not sign its callbacks or stream connections."""
    s = get_settings()
    if not s.public_base_url and s.telephony_provider != "mock":
        raise ProviderError("PUBLIC_BASE_URL is not configured (Exotel must be able to reach this server)")
    base = (s.public_base_url or "http://localhost:8000").rstrip("/")
    parsed = urlparse(base)
    ws_scheme = "wss" if parsed.scheme == "https" else "ws"
    prefix = s.api_v1_prefix
    stream_q = urlencode({
        "call_id": str(call_id),
        "token": call_url_token(call_id, "stream"),
        "sample-rate": s.exotel_stream_sample_rate,   # documented Exotel query parameter
    })
    status_q = urlencode({"call_id": str(call_id), "token": call_url_token(call_id, "status")})
    return CallUrls(
        stream_url=f"{ws_scheme}://{parsed.netloc}{parsed.path}{prefix}/voice/exotel/stream?{stream_q}",
        status_callback_url=f"{base}{prefix}/webhooks/exotel/events?{status_q}",
    )


_reachability_cache: dict[str, float] = {}
REACHABILITY_TTL_SECONDS = 60


async def verify_public_url() -> None:
    """Real calls only: confirm PUBLIC_BASE_URL really routes to THIS server.

    Otherwise the candidate's phone rings and Exotel can't open the audio stream,
    so the candidate hears silence. Checked at most once a minute.
    """
    import time

    import httpx

    s = get_settings()
    if s.telephony_provider == "mock":
        return
    base = (s.public_base_url or "").rstrip("/")
    if not base:
        raise ProviderError("PUBLIC_BASE_URL is not configured (Exotel must be able to reach this server)")
    if time.monotonic() - _reachability_cache.get(base, -1e9) < REACHABILITY_TTL_SECONDS:
        return
    try:
        async with httpx.AsyncClient(timeout=8, follow_redirects=False) as client:
            r = await client.get(f"{base}/health")
        ok = r.status_code == 200 and r.json().get("app") == s.app_name
    except Exception:  # noqa: BLE001 - any failure means "not reachable"
        ok = False
    if not ok:
        raise ProviderError(
            f"PUBLIC_BASE_URL ({base}) does not reach this HireVoice server. Start your tunnel and set "
            "PUBLIC_BASE_URL to the address it prints (e.g. https://xxxx.trycloudflare.com), then restart the API."
        )
    _reachability_cache[base] = time.monotonic()


class MockTelephonyProvider:
    """Never dials. Records requests so tests and demos can inspect them."""

    name = ProviderName.MOCK

    def __init__(self, *, fail_with: str | None = None) -> None:
        self.requests: list[OutboundCallRequest] = []
        self.fail_with = fail_with

    async def initiate_call(self, req: OutboundCallRequest) -> OutboundCallResult:
        self.requests.append(req)
        if self.fail_with:
            raise ProviderError(self.fail_with)
        return OutboundCallResult(provider_call_id=f"mock-{req.call_id.hex[:16]}", status=CallStatus.INITIATED)


_mock_singleton = MockTelephonyProvider()


def get_telephony_provider() -> TelephonyProvider:
    """FastAPI dependency (override in tests)."""
    s = get_settings()
    if s.telephony_provider == "exotel":
        from app.telephony.exotel_client import ExotelClient

        return ExotelClient.from_settings()
    return _mock_singleton

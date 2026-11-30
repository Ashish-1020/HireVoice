"""Exotel AgentStream WebSocket endpoint (bidirectional audio).

Authentication: every StreamUrl we give Exotel carries ``call_id`` and an HMAC
``token``. Exotel documents that StreamUrl query parameters are delivered to the
bot as ``start.custom_parameters``; the upgrade URL itself may not keep them
intact. So we check the URL first and, if that fails, accept the socket and
verify the same values from the ``start`` event before any audio is exchanged.
Nothing is streamed and no AI session is opened for an unverified connection.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Mapping

from fastapi import APIRouter, WebSocket

from app.agents.state_machine import is_terminal
from app.core.logging import get_logger
from app.core.security import verify_call_url_token
from app.database.session import get_session_factory
from app.models import Call, Campaign
from app.models.enums import TelephonyProvider
from app.services.stream_registry import acquire_stream, release_stream
from app.voice.realtime_client import OpenAIRealtimeClient
from app.voice.websocket_handler import ExotelCallBridge

router = APIRouter(prefix="/voice", tags=["voice"])
log = get_logger(__name__)

START_AUTH_TIMEOUT_S = 10


def realtime_factory(ctx):
    return OpenAIRealtimeClient(model=ctx.llm_model)


def _normalize(params: Mapping[str, str]) -> dict[str, str]:
    """Tolerate re-encoded URLs, e.g. '&amp;token=' arriving as key 'amp;token'."""
    return {str(k).replace("amp;", "").strip(): str(v).strip() for k, v in params.items()}


def _verified_call_id(params: Mapping[str, str]) -> uuid.UUID | None:
    p = _normalize(params)
    try:
        call_id = uuid.UUID(p.get("call_id", ""))
    except ValueError:
        return None
    return call_id if verify_call_url_token(call_id, "stream", p.get("token")) else None


class _ReplaySocket:
    """Hands already-read frames (connected/start) to the bridge before live ones."""

    def __init__(self, ws: WebSocket, buffered: list[str]) -> None:
        self._ws = ws
        self._buffered = buffered

    async def receive_text(self) -> str:
        if self._buffered:
            return self._buffered.pop(0)
        return await self._ws.receive_text()

    async def send_text(self, data: str) -> None:
        await self._ws.send_text(data)

    async def close(self, code: int = 1000) -> None:
        await self._ws.close(code)


async def _verify_from_start(websocket: WebSocket) -> tuple[uuid.UUID | None, list[str]]:
    """Read frames until Exotel's start event; verify call_id/token from custom_parameters."""
    buffered: list[str] = []
    try:
        async with asyncio.timeout(START_AUTH_TIMEOUT_S):
            while True:
                text = await websocket.receive_text()
                buffered.append(text)
                try:
                    msg = json.loads(text)
                except json.JSONDecodeError:
                    continue
                if str(msg.get("event", "")).lower() == "start":
                    custom = (msg.get("start") or {}).get("custom_parameters") or {}
                    call_id = _verified_call_id(custom)
                    if call_id is None:
                        log.warning("stream start event without valid token",
                                    extra={"custom_parameter_keys": sorted(_normalize(custom))})
                    return call_id, buffered
    except Exception:  # timeout, disconnect
        return None, buffered


@router.websocket("/exotel/stream")
async def exotel_stream(websocket: WebSocket) -> None:
    """Exotel connects here (StreamUrl). Query: call_id, token, sample-rate."""
    call_id = _verified_call_id(websocket.query_params)
    buffered: list[str] = []
    if call_id is None:
        # Diagnostics only: parameter NAMES, never values.
        log.info("stream URL token missing or altered; verifying from the start event",
                 extra={"query_keys": sorted(websocket.query_params.keys())})
        await websocket.accept()
        call_id, buffered = await _verify_from_start(websocket)
        if call_id is None:
            log.warning("rejected stream connection with invalid token")
            await websocket.close(code=1008)
            return
        accepted = True
    else:
        accepted = False

    sf = get_session_factory()
    async with sf() as s:
        call = await s.get(Call, call_id)
        if call is None or call.provider != TelephonyProvider.EXOTEL or is_terminal(call.conversation_state):
            log.warning("stream for unknown or finished call rejected", extra={"call_id": str(call_id)})
            await websocket.close(code=1008)
            return
        max_duration = (await s.get(Campaign, call.campaign_id)).max_call_duration_seconds

    # At most one live stream per call, across all API replicas.
    if not await acquire_stream(call_id, ttl_seconds=max_duration + 120):
        log.warning("duplicate stream for call rejected", extra={"call_id": str(call_id)})
        await websocket.close(code=1008)
        return
    bridges = websocket.app.state.active_bridges
    socket = _ReplaySocket(websocket, buffered)
    bridge = ExotelCallBridge(socket, call_id=call_id, session_factory=sf,
                              realtime_factory=websocket.app.state.realtime_factory)
    bridges.add(bridge)
    try:
        if not accepted:
            await websocket.accept()
        await bridge.run()
    finally:
        bridges.discard(bridge)
        await release_stream(call_id)

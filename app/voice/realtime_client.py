"""OpenAI Realtime API (GA) WebSocket client — ChatGPT speech-to-speech.

Source: https://developers.openai.com/api/docs/guides/realtime-websocket and the
client/server event references.
  URL:     wss://api.openai.com/v1/realtime?model=gpt-realtime
  Header:  Authorization: Bearer <key>
  Session: {"type": "session.update", "session": {"type": "realtime", "instructions",
            "audio": {"input": {"format": {"type": "audio/pcm", "rate": 24000},
                                "turn_detection": {...}, "transcription": {...},
                                "noise_reduction": {...}},
                      "output": {"format": {...}, "voice": "marin"}},
            "tools": [{"type": "function", "name", "description", "parameters"}],
            "tool_choice": "auto"}}
  PCM must be 24 kHz, 16-bit, mono.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any, Protocol

from app.core.config import get_settings
from app.core.logging import get_logger

log = get_logger(__name__)

REALTIME_SAMPLE_RATE = 24_000


class RealtimeClient(Protocol):
    """What the phone bridge needs from a speech-to-speech model. A mock
    implementation drives the tests, so no money is spent."""

    async def connect(self, session_config: dict[str, Any]) -> None: ...
    async def send(self, event: dict[str, Any]) -> None: ...
    def events(self) -> AsyncIterator[dict[str, Any]]: ...
    async def close(self) -> None: ...


def transcription_config(language: str | None = None, vocabulary: list[str] | None = None) -> dict[str, Any]:
    """Input transcription: pin the language (else noisy Indian-English audio gets transcribed
    in Hindi/Urdu script) and prime it with role vocabulary (Kotlin, Jetpack Compose, ...)."""
    cfg: dict[str, Any] = {"model": get_settings().openai_transcription_model}
    if language:
        cfg["language"] = language.split("-")[0].lower()  # "en-IN" -> "en" (ISO-639-1)
    words = [w for w in (vocabulary or []) if w][:40]
    if words:
        cfg["prompt"] = "Job screening phone call. Terms that may come up: " + ", ".join(words) + "."
    return cfg


def build_session_config(*, instructions: str, voice: str, tools: list[dict[str, Any]],
                         silence_ms: int | None = None, turn_detection: str | None = None,
                         language: str | None = None, vocabulary: list[str] | None = None) -> dict[str, Any]:
    s = get_settings()
    td_type = turn_detection or s.openai_turn_detection
    if td_type == "semantic_vad":
        td: dict[str, Any] = {"type": "semantic_vad", "eagerness": "auto",
                              "create_response": True, "interrupt_response": True}
    else:
        td = {"type": "server_vad", "threshold": 0.5, "prefix_padding_ms": 300,
              "silence_duration_ms": silence_ms or s.openai_vad_silence_ms,
              "create_response": True, "interrupt_response": True}
    pcm = {"type": "audio/pcm", "rate": REALTIME_SAMPLE_RATE}
    return {
        "type": "realtime",
        "output_modalities": ["audio"],
        "instructions": instructions,
        "audio": {
            "input": {
                "format": pcm,
                "turn_detection": td,
                "transcription": transcription_config(language, vocabulary),
                "noise_reduction": {"type": "near_field"},
            },
            "output": {"format": pcm, "voice": voice},
        },
        "tools": tools,
        "tool_choice": "auto",
    }


class OpenAIRealtimeClient:
    def __init__(self, *, model: str | None = None, api_key: str | None = None, url: str | None = None) -> None:
        s = get_settings()
        self.model = model or s.openai_realtime_model
        key = api_key or (s.openai_api_key.get_secret_value() if s.openai_api_key else "")
        if not key:
            raise RuntimeError("OPENAI_API_KEY is not configured")
        self._key = key
        self._url = f"{url or s.openai_realtime_url}?model={self.model}"
        self._ws = None
        self._send_lock = asyncio.Lock()

    async def connect(self, session_config: dict[str, Any]) -> None:
        from websockets.asyncio.client import connect

        self._ws = await connect(self._url, additional_headers={"Authorization": f"Bearer {self._key}"},
                                 max_size=16 * 1024 * 1024, ping_interval=20, ping_timeout=20, open_timeout=10)
        await self.send({"type": "session.update", "session": session_config})

    async def send(self, event: dict[str, Any]) -> None:
        if self._ws is None:
            raise RuntimeError("realtime client not connected")
        async with self._send_lock:
            await self._ws.send(json.dumps(event))

    async def events(self) -> AsyncIterator[dict[str, Any]]:
        if self._ws is None:
            raise RuntimeError("realtime client not connected")
        async for raw in self._ws:
            try:
                yield json.loads(raw)
            except json.JSONDecodeError:
                log.warning("non-JSON realtime frame ignored")

    async def close(self) -> None:
        if self._ws is not None:
            try:
                await self._ws.close()
            finally:
                self._ws = None

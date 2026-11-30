"""Exotel AgentStream (bidirectional Voicebot) WebSocket protocol.

Source: https://developer.exotel.com/docs/agentstream/websocket-protocol and
https://docs.exotel.com/exotel-agentstream/voicebot-applet

Exotel -> us (JSON text frames):
  {"event": "connected"}
  {"event": "start", "sequence_number": "1", "stream_sid": "...",
   "start": {"stream_sid", "call_sid", "account_sid", "from", "to",
             "custom_parameters": {...}, "media_format": {"encoding": "audio/x-raw",
             "sample_rate": "8000", "bit_rate": "16"}}}
  {"event": "media", "sequence_number": "3", "stream_sid": "...",
   "media": {"chunk": "2", "timestamp": "200", "payload": "<base64 PCM16LE mono>"}}
  {"event": "dtmf", ..., "dtmf": {"digit": "5", "duration": "100"}}
  {"event": "mark", ..., "mark": {"name": "..."}}      (our audio finished playing)
  {"event": "stop", ..., "stop": {"call_sid", "account_sid", "reason": "stopped"|"callended"}}

us -> Exotel:
  {"event": "media", "stream_sid": "...", "media": {"payload": "<base64>"}}
  {"event": "mark",  "stream_sid": "...", "mark": {"name": "..."}}
  {"event": "clear", "stream_sid": "..."}              (drop queued audio: barge-in)

Notes from the docs: numeric fields arrive as strings in some examples and as
numbers in others, so we coerce defensively. To end the stream the bot closes
the WebSocket (there is no bot-sent stop event).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from app.voice.audio_processor import b64decode, b64encode


@dataclass
class StartInfo:
    stream_sid: str
    call_sid: str | None
    account_sid: str | None
    from_number: str | None
    to_number: str | None
    sample_rate: int
    encoding: str
    custom_parameters: dict[str, str] = field(default_factory=dict)


@dataclass
class ExotelEvent:
    event: str
    raw: dict[str, Any]
    stream_sid: str | None = None
    sequence_number: int | None = None
    start: StartInfo | None = None
    audio: bytes | None = None
    timestamp_ms: int | None = None
    mark_name: str | None = None
    dtmf_digit: str | None = None
    stop_reason: str | None = None


def _int(v: Any, default: int | None = None) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def parse_message(text: str, default_sample_rate: int = 8000) -> ExotelEvent:
    """Parse one Exotel frame. Raises ValueError on malformed JSON."""
    msg = json.loads(text)
    if not isinstance(msg, dict) or "event" not in msg:
        raise ValueError("not an Exotel event")
    ev = ExotelEvent(event=str(msg["event"]).lower(), raw=msg, stream_sid=msg.get("stream_sid") or msg.get("streamSid"),
                     sequence_number=_int(msg.get("sequence_number")))
    if ev.event == "start":
        st = msg.get("start") or {}
        fmt = st.get("media_format") or {}
        ev.stream_sid = ev.stream_sid or st.get("stream_sid")
        ev.start = StartInfo(
            stream_sid=ev.stream_sid or "",
            call_sid=st.get("call_sid"),
            account_sid=st.get("account_sid"),
            from_number=st.get("from"),
            to_number=st.get("to"),
            sample_rate=_int(fmt.get("sample_rate"), default_sample_rate) or default_sample_rate,
            encoding=str(fmt.get("encoding") or "audio/x-raw"),
            custom_parameters={str(k): str(v) for k, v in (st.get("custom_parameters") or {}).items()},
        )
    elif ev.event == "media":
        media = msg.get("media") or {}
        payload = media.get("payload")
        ev.audio = b64decode(payload) if payload else b""
        ev.timestamp_ms = _int(media.get("timestamp"))
    elif ev.event == "mark":
        ev.mark_name = (msg.get("mark") or {}).get("name")
    elif ev.event == "dtmf":
        ev.dtmf_digit = str((msg.get("dtmf") or {}).get("digit") or "")
    elif ev.event == "stop":
        ev.stop_reason = (msg.get("stop") or {}).get("reason")
    return ev


def media_message(stream_sid: str, pcm: bytes) -> str:
    return json.dumps({"event": "media", "stream_sid": stream_sid, "media": {"payload": b64encode(pcm)}})


def mark_message(stream_sid: str, name: str) -> str:
    return json.dumps({"event": "mark", "stream_sid": stream_sid, "mark": {"name": name}})


def clear_message(stream_sid: str) -> str:
    return json.dumps({"event": "clear", "stream_sid": stream_sid})

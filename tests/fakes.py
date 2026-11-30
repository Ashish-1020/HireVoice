"""Mock telephony socket and mock speech-to-speech model.

FakeExotelSocket speaks the documented AgentStream protocol; FakeRealtime
emits documented OpenAI Realtime GA server events from a script. Together
they drive the real ExotelCallBridge end to end without any network or cost.
"""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import Callable
from typing import Any


def pcm_silence(ms: int, rate: int) -> bytes:
    return b"\x01\x00" * (rate * ms // 1000)


class FakeExotelSocket:
    def __init__(self, *, sample_rate: int = 8000, ack_marks: bool = True, call_sid: str = "CA123") -> None:
        self.inbound: asyncio.Queue[str | None] = asyncio.Queue()
        self.sent: list[dict[str, Any]] = []
        self.closed = False
        self.ack_marks = ack_marks
        self.sample_rate = sample_rate
        self._seq = 0
        self.call_sid = call_sid

    # -- what the bridge calls
    async def receive_text(self) -> str:
        item = await self.inbound.get()
        if item is None:
            raise ConnectionError("socket closed")
        return item

    async def send_text(self, data: str) -> None:
        msg = json.loads(data)
        self.sent.append(msg)
        if msg["event"] == "mark" and self.ack_marks:
            self.push({"event": "mark", "stream_sid": "MZ1", "mark": {"name": msg["mark"]["name"]}})

    async def close(self, code: int = 1000) -> None:
        if not self.closed:
            self.closed = True
            self.inbound.put_nowait(None)

    # -- test helpers (Exotel -> bridge)
    def push(self, msg: dict[str, Any]) -> None:
        self._seq += 1
        msg.setdefault("sequence_number", str(self._seq))
        self.inbound.put_nowait(json.dumps(msg))

    def connect_and_start(self) -> None:
        self.inbound.put_nowait(json.dumps({"event": "connected"}))
        self.push({"event": "start", "stream_sid": "MZ1", "start": {
            "stream_sid": "MZ1", "call_sid": self.call_sid, "account_sid": "acme", "from": "+919800000000",
            "to": "+918000000000", "custom_parameters": {},
            "media_format": {"encoding": "audio/x-raw", "sample_rate": str(self.sample_rate), "bit_rate": "16"}}})

    def media(self, ms: int = 100) -> None:
        self.push({"event": "media", "stream_sid": "MZ1", "media": {
            "chunk": str(self._seq), "timestamp": str(self._seq * ms),
            "payload": base64.b64encode(pcm_silence(ms, self.sample_rate)).decode()}})

    def stop(self, reason: str = "callended") -> None:
        self.push({"event": "stop", "stream_sid": "MZ1", "stop": {"call_sid": self.call_sid, "account_sid": "acme",
                                                                  "reason": reason}})

    def of(self, event: str) -> list[dict[str, Any]]:
        return [m for m in self.sent if m["event"] == event]


class Say:
    def __init__(self, text: str, candidate_reply: str | None = None, *, audio_ms: int = 300) -> None:
        self.text, self.candidate_reply, self.audio_ms = text, candidate_reply, audio_ms


class Tool:
    def __init__(self, name: str, args: dict[str, Any] | Callable[[list[dict]], dict[str, Any]]) -> None:
        self.name, self.args = name, args


class FakeRealtime:
    """Plays a script. Each response.create (or a simulated candidate turn,
    like server VAD would) runs the next step."""

    def __init__(self, script: list, *, on_exhausted: str = "idle", drop_after_step: int | None = None) -> None:
        self.script = list(script)
        self.sent: list[dict[str, Any]] = []
        self.tool_outputs: list[dict[str, Any]] = []
        self.session_config: dict[str, Any] | None = None
        self._q: asyncio.Queue[dict | None] = asyncio.Queue()
        self._n = 0
        self._step = 0
        self.drop_after_step = drop_after_step
        self.closed = False
        self._tasks: set[asyncio.Task] = set()

    async def connect(self, session_config: dict[str, Any]) -> None:
        self.session_config = session_config

    async def send(self, event: dict[str, Any]) -> None:
        self.sent.append(event)
        t = event["type"]
        if t == "response.create":
            self._run_next()
        elif t == "conversation.item.create" and event["item"]["type"] == "function_call_output":
            self.tool_outputs.append(json.loads(event["item"]["output"]))

    async def events(self):
        while True:
            ev = await self._q.get()
            if ev is None:
                return
            yield ev

    async def close(self) -> None:
        self.closed = True
        self._q.put_nowait(None)

    # ---------------------------------------------------------------- script engine
    def sent_types(self) -> list[str]:
        return [e["type"] for e in self.sent]

    def _id(self, prefix: str) -> str:
        self._n += 1
        return f"{prefix}_{self._n}"

    def _run_next(self) -> None:
        if not self.script:
            return
        step = self.script.pop(0)
        self._step += 1
        task = asyncio.create_task(self._play(step, self._step))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _play(self, step, index: int) -> None:
        resp, item = self._id("resp"), self._id("item")
        emit = self._q.put_nowait
        emit({"type": "response.created", "response": {"id": resp, "status": "in_progress"}})
        if isinstance(step, Say):
            pcm = pcm_silence(step.audio_ms, 24000)
            for i in range(0, len(pcm), 4800):
                emit({"type": "response.output_audio.delta", "response_id": resp, "item_id": item,
                      "output_index": 0, "content_index": 0, "delta": base64.b64encode(pcm[i:i + 4800]).decode()})
            emit({"type": "response.output_audio.done", "response_id": resp, "item_id": item})
            emit({"type": "response.output_audio_transcript.done", "response_id": resp, "item_id": item,
                  "transcript": step.text})
            emit({"type": "response.done", "response": {"id": resp, "status": "completed", "output": [
                {"type": "message", "id": item, "role": "assistant", "status": "completed"}]}})
            if self.drop_after_step == index:
                await asyncio.sleep(0.05)
                self._q.put_nowait(None)  # simulate the model connection dropping
                return
            if step.candidate_reply is not None:
                await asyncio.sleep(0.05)  # let playback marks round-trip
                user_item = self._id("item")
                emit({"type": "input_audio_buffer.speech_started", "audio_start_ms": 0, "item_id": user_item})
                emit({"type": "input_audio_buffer.speech_stopped", "audio_end_ms": 800, "item_id": user_item})
                emit({"type": "conversation.item.input_audio_transcription.completed", "item_id": user_item,
                      "content_index": 0, "transcript": step.candidate_reply})
                self._run_next()  # server VAD auto-creates the next response
        else:
            args = step.args(self.tool_outputs) if callable(step.args) else step.args
            emit({"type": "response.done", "response": {"id": resp, "status": "completed", "output": [
                {"type": "function_call", "id": item, "name": step.name, "call_id": self._id("call"),
                 "arguments": json.dumps(args), "status": "completed"}]}})

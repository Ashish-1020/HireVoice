"""MODE B: real phone calls. Bridges an Exotel AgentStream WebSocket to the
OpenAI Realtime API.

    candidate's phone ──PSTN── Exotel ──WSS (PCM16 8/16/24k)── ExotelCallBridge ──WSS (PCM16 24k)── OpenAI Realtime
                                                                     │
                                                         RecruiterToolkit ── PostgreSQL

Responsibilities:
* audio in: Exotel media -> resample -> input_audio_buffer.append (streamed;
  the model's server-side VAD detects turns, no waiting for full transcripts)
* audio out: response.output_audio.delta -> resample -> 100 ms Exotel chunks,
  each followed by a mark so we know what was actually played
* barge-in: speech_started -> Exotel "clear" + response.cancel +
  conversation.item.truncate (model forgets the unheard part)
* tools: function calls in response.done -> RecruiterToolkit -> outputs
* silence prompts, max-duration wrap-up, latency metrics, transcripts
* Realtime connection drop -> reconnect with conversation context
* any exit path -> call finalized (completed or safely marked incomplete)
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import Callable
from typing import Any, Protocol

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agents.campaign_context import CallContext, load_call_context
from app.agents.prompts import (
    RECONNECTED_INSTRUCTION,
    STILL_THERE_INSTRUCTION,
    WRAP_UP_INSTRUCTION,
    build_instructions,
    for_turn,
    greeting_instruction,
)
from app.agents.tools import TOOL_SPECS, RecruiterToolkit
from app.core.config import get_settings
from app.core.logging import call_id_ctx, get_logger
from app.core.metrics import ACTIVE_STREAMS, AGENT_RESPONSE_LATENCY, BARGE_INS, GREETING_LATENCY, REALTIME_RECONNECTS
from app.models.enums import Speaker
from app.services import call_service
from app.voice.audio_processor import (
    LatencyTracker,
    OutboundAudioBuffer,
    PlaybackTracker,
    b64decode,
    b64encode,
    pcm_duration_ms,
)
from app.voice.audio_resampler import StreamingResampler
from app.voice.exotel_adapter import ExotelEvent, StartInfo, clear_message, mark_message, media_message, parse_message
from app.voice.realtime_client import REALTIME_SAMPLE_RATE, RealtimeClient, build_session_config

log = get_logger(__name__)

START_TIMEOUT_S = 15
HANGUP_DRAIN_TIMEOUT_S = 8
WRAP_UP_LEAD_S = 45
MAX_SILENCE_PROMPTS = 2


class SocketLike(Protocol):
    async def receive_text(self) -> str: ...
    async def send_text(self, data: str) -> None: ...
    async def close(self, code: int = 1000) -> None: ...


class StreamEnded(Exception):
    pass


class ExotelCallBridge:
    def __init__(
        self,
        ws: SocketLike,
        *,
        call_id: uuid.UUID,
        session_factory: async_sessionmaker[AsyncSession],
        realtime_factory: Callable[[CallContext], RealtimeClient],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.ws = ws
        self.call_id = call_id
        self.sf = session_factory
        self.realtime_factory = realtime_factory
        self.clock = clock
        s = get_settings()
        self.reconnect_attempts = s.openai_realtime_reconnect_attempts
        self.default_rate = s.exotel_stream_sample_rate

        self.ctx: CallContext | None = None
        self.toolkit: RecruiterToolkit | None = None
        self.rt: RealtimeClient | None = None
        self.stream_sid: str = ""
        self.start_info: StartInfo | None = None

        self.latency = LatencyTracker()
        self.playback = PlaybackTracker()
        self.outbuf: OutboundAudioBuffer | None = None
        self.res_in: StreamingResampler | None = None
        self.res_out: StreamingResampler | None = None

        self.active_response_id: str | None = None
        self.response_has_audio = False
        self.current_audio_item: str | None = None
        self.suppressed_items: set[str] = set()
        self.interrupted_items: set[str] = set()

        self.transcript: list[tuple[str, str]] = []   # for reconnection context
        self._seq = 0
        self._item_seq: dict[str, int] = {}
        self._db_lock = asyncio.Lock()
        self._bg: set[asyncio.Task] = set()

        self.started_at = 0.0
        self.last_activity = 0.0
        self.silence_prompts = 0
        self.wrap_up_sent = False
        self.hangup_reason: str | None = None
        self._hangup = asyncio.Event()
        self.end_reason = "stream ended"
        self.stats = {"media_in": 0, "media_out": 0, "barge_ins": 0, "tool_calls": 0, "reconnects": 0}

    # ================================================================== lifecycle
    async def run(self) -> None:
        call_id_ctx.set(str(self.call_id))
        ACTIVE_STREAMS.inc()
        try:
            # Latency optimisation: load the campaign context and open the model
            # connection WHILE Exotel is still sending connected/start, so the
            # greeting can begin the moment the media stream starts.
            async with self.sf() as s:
                self.ctx = await load_call_context(s, self.call_id)
            self.toolkit = RecruiterToolkit(self.sf, self.ctx)
            opening = asyncio.create_task(self._open_realtime())
            try:
                await self._await_start()
            except BaseException:
                opening.cancel()
                await asyncio.gather(opening, return_exceptions=True)
                raise
            await self._setup()
            await opening
            await self.rt.send({"type": "response.create",
                               "response": {"instructions": for_turn(self.ctx, greeting_instruction(self.ctx))}})
            await self._main_loop()
        except StreamEnded as exc:
            self.end_reason = str(exc) or self.end_reason
        except Exception as exc:  # noqa: BLE001
            log.exception("bridge error")
            self.end_reason = f"bridge error: {exc!r}"
        finally:
            ACTIVE_STREAMS.dec()
            await self._finalize()

    def request_hangup(self, reason: str) -> None:
        """External stop (e.g. server shutdown). The call is finalized normally."""
        self.hangup_reason = reason
        self._hangup.set()

    async def _await_start(self) -> None:
        deadline = self.clock() + START_TIMEOUT_S
        while True:
            remaining = deadline - self.clock()
            if remaining <= 0:
                raise StreamEnded("no start event from Exotel")
            ev = await self._recv(timeout=remaining)
            if ev.event == "connected":
                continue
            if ev.event == "start" and ev.start:
                self.start_info = ev.start
                self.stream_sid = ev.start.stream_sid
                return
            if ev.event == "stop":
                raise StreamEnded(f"stopped before start ({ev.stop_reason})")

    async def _setup(self) -> None:
        async with self.sf() as s:
            await call_service.mark_call_connected(s, self.call_id)
            if self.start_info and self.start_info.call_sid:
                await call_service.update_state_context(s, self.call_id, exotel_stream_sid=self.stream_sid,
                                                        exotel_call_sid=self.start_info.call_sid)
            self._seq = await call_service.next_transcript_sequence(s, self.call_id) - 1
        rate = self.start_info.sample_rate if self.start_info else self.default_rate
        self.res_in = StreamingResampler(rate, REALTIME_SAMPLE_RATE)
        self.res_out = StreamingResampler(REALTIME_SAMPLE_RATE, rate)
        self.outbuf = OutboundAudioBuffer(rate)
        self.started_at = self.last_activity = self.clock()
        log.info("call stream started", extra={"sample_rate": rate, "stream_sid": self.stream_sid})

    async def _open_realtime(self) -> None:
        assert self.ctx
        self.rt = self.realtime_factory(self.ctx)
        config = build_session_config(instructions=build_instructions(self.ctx), voice=self.ctx.voice,
                                      tools=TOOL_SPECS, language=self.ctx.language,
                                      vocabulary=self.ctx.transcription_vocabulary())
        await self.rt.connect(config)

    async def _connect_realtime(self, first_instruction: str) -> None:
        await self._open_realtime()
        await self.rt.send({"type": "response.create", "response": {"instructions": for_turn(self.ctx, first_instruction)}})

    async def _main_loop(self) -> None:
        exotel = asyncio.create_task(self._exotel_loop(), name="exotel")
        model = asyncio.create_task(self._realtime_loop(), name="realtime")
        watchdog = asyncio.create_task(self._watchdog(), name="watchdog")
        hangup = asyncio.create_task(self._hangup.wait(), name="hangup")
        tasks = {exotel, model, watchdog, hangup}
        try:
            while True:
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                if hangup in done:
                    self.end_reason = self.hangup_reason or "agent ended call"
                    return
                if exotel in done:
                    exc = exotel.exception()
                    if exc and not isinstance(exc, StreamEnded):
                        raise exc
                    self.end_reason = str(exc) if exc else "exotel stream closed"
                    return
                if model in done:
                    # Model connection dropped mid-call: try to recover.
                    if not await self._reconnect_realtime(model.exception()):
                        self.end_reason = "AI connection lost"
                        return
                    tasks.discard(model)
                    model = asyncio.create_task(self._realtime_loop(), name="realtime")
                    tasks.add(model)
                if watchdog in done:
                    watchdog.result()
                    self.end_reason = self.hangup_reason or "watchdog"
                    return
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _reconnect_realtime(self, exc: BaseException | None) -> bool:
        log.warning("realtime connection lost", extra={"error": repr(exc)})
        if self.rt:
            try:
                await self.rt.close()
            except Exception as exc:  # noqa: BLE001
                log.debug("close failed", extra={"error": repr(exc)})
        self._reset_output()
        history = "\n".join(f"{who}: {text}" for who, text in self.transcript[-30:]) or "(nothing yet)"
        for attempt in range(1, self.reconnect_attempts + 1):
            try:
                await asyncio.sleep(0.5 * attempt)
                async with self.sf() as s:  # refresh answered questions/state
                    self.ctx = await load_call_context(s, self.call_id)
                self.toolkit.ctx = self.ctx
                await self._connect_realtime(RECONNECTED_INSTRUCTION.format(transcript=history))
                self.stats["reconnects"] += 1
                REALTIME_RECONNECTS.labels("success").inc()
                log.info("realtime reconnected", extra={"attempt": attempt})
                return True
            except Exception as e:  # noqa: BLE001
                log.warning("realtime reconnect failed", extra={"attempt": attempt, "error": repr(e)})
        REALTIME_RECONNECTS.labels("failed").inc()
        return False

    async def _finalize(self) -> None:
        for t in list(self._bg):
            await asyncio.gather(t, return_exceptions=True)
        if self.rt:
            try:
                await self.rt.close()
            except Exception as exc:  # noqa: BLE001
                log.debug("close failed", extra={"error": repr(exc)})
        try:
            await self.ws.close(1000)
        except Exception as exc:  # noqa: BLE001
            log.debug("close failed", extra={"error": repr(exc)})
        try:
            async with self.sf() as s:
                await call_service.record_call_metrics(
                    s, self.call_id, self.latency.samples,
                    {**self.stats, "end_reason": self.end_reason,
                     "stream_seconds": round(self.clock() - self.started_at, 1) if self.started_at else 0},
                )
                if not (self.toolkit and self.toolkit.completed_outcome):
                    await call_service.finalize_incomplete_call(s, self.call_id, self.end_reason)
        except Exception:  # noqa: BLE001
            log.exception("failed to finalize call")
        log.info("call stream closed", extra={"reason": self.end_reason, **self.stats})

    # ================================================================== Exotel side
    async def _recv(self, timeout: float | None = None) -> ExotelEvent:
        try:
            text = await asyncio.wait_for(self.ws.receive_text(), timeout) if timeout else await self.ws.receive_text()
        except TimeoutError as exc:
            raise StreamEnded("timed out waiting for Exotel") from exc
        except Exception as exc:  # WebSocketDisconnect, connection closed
            raise StreamEnded("exotel disconnected") from exc
        try:
            return parse_message(text, self.default_rate)
        except (ValueError, json.JSONDecodeError):
            log.warning("malformed Exotel frame ignored")
            return ExotelEvent(event="invalid", raw={})

    async def _exotel_loop(self) -> None:
        while True:
            ev = await self._recv()
            if ev.event == "media" and ev.audio:
                self.stats["media_in"] += 1
                pcm = self.res_in.process(ev.audio)
                if pcm and self.rt:
                    await self.rt.send({"type": "input_audio_buffer.append", "audio": b64encode(pcm)})
            elif ev.event == "mark" and ev.mark_name:
                self.playback.acked(ev.mark_name)
            elif ev.event == "dtmf":
                log.info("dtmf received", extra={"digit": ev.dtmf_digit})
            elif ev.event == "stop":
                raise StreamEnded(f"exotel stop ({ev.stop_reason})")

    async def _send_audio(self, pcm24k: bytes, item_id: str | None, *, flush: bool = False) -> None:
        pcm = self.res_out.process(pcm24k) if pcm24k else b""
        chunks = self.outbuf.push(pcm) if pcm else []
        if flush:
            chunks += self.outbuf.flush()
        for chunk in chunks:
            mark = self.playback.sent(item_id, pcm_duration_ms(len(chunk), self.outbuf.sample_rate))
            await self.ws.send_text(media_message(self.stream_sid, chunk))
            await self.ws.send_text(mark_message(self.stream_sid, mark))
            self.stats["media_out"] += 1
            self.last_activity = self.clock()

    def _reset_output(self) -> None:
        if self.outbuf:
            self.outbuf.clear()
        self.playback.clear()
        self.active_response_id = None
        self.current_audio_item = None

    # ================================================================== model side
    async def _realtime_loop(self) -> None:
        async for ev in self.rt.events():
            await self._handle_model_event(ev)
        raise ConnectionError("realtime stream ended")

    async def _handle_model_event(self, ev: dict[str, Any]) -> None:
        t = ev.get("type", "")
        if t == "response.created":
            self.active_response_id = (ev.get("response") or {}).get("id")
            self.response_has_audio = False
        elif t == "response.output_audio.delta":
            item_id = ev.get("item_id")
            if item_id in self.suppressed_items:
                return
            if not self.response_has_audio:
                self.response_has_audio = True
                now = self.clock()
                if "greeting_latency_ms" not in self.stats and self.started_at:
                    self.stats["greeting_latency_ms"] = round((now - self.started_at) * 1000)
                    GREETING_LATENCY.observe(now - self.started_at)
                ms = self.latency.agent_audio_started(now)
                if ms is not None:
                    AGENT_RESPONSE_LATENCY.observe(ms / 1000)
                    log.info("response latency", extra={"latency_ms": round(ms)})
            self.current_audio_item = item_id
            await self._send_audio(b64decode(ev.get("delta", "")), item_id)
        elif t == "response.output_audio.done":
            if ev.get("item_id") not in self.suppressed_items:
                await self._send_audio(b"", ev.get("item_id"), flush=True)
        elif t == "response.output_audio_transcript.done":
            item_id = ev.get("item_id")
            self._save_line(Speaker.AGENT, ev.get("transcript", ""), interrupted=item_id in self.interrupted_items,
                            item_id=item_id)
        elif t == "conversation.item.input_audio_transcription.completed":
            self._save_line(Speaker.CANDIDATE, ev.get("transcript", ""))
        elif t == "input_audio_buffer.speech_started":
            self.latency.candidate_started()
            self.last_activity = self.clock()
            self.silence_prompts = 0
            await self._barge_in()
        elif t == "input_audio_buffer.speech_stopped":
            self.latency.candidate_stopped(self.clock())
            self.last_activity = self.clock()
        elif t == "response.done":
            await self._on_response_done(ev.get("response") or {})
        elif t == "error":
            err = ev.get("error") or {}
            # Cancelling an already-finished response is expected during barge-in races.
            level = log.debug if "cancel" in str(err.get("code", "")) else log.warning
            level("realtime error event", extra={"code": err.get("code"), "message": err.get("message")})

    async def _barge_in(self) -> None:
        """Candidate started talking: stop agent audio immediately."""
        item = self.current_audio_item
        playing = self.playback.is_playing or (self.outbuf and len(self.outbuf) > 0)
        if self.active_response_id and self.rt:
            await self.rt.send({"type": "response.cancel"})
        if not playing or not item:
            return
        self.stats["barge_ins"] += 1
        BARGE_INS.inc()
        await self.ws.send_text(clear_message(self.stream_sid))
        played = self.playback.played_ms(item)
        self.outbuf.clear()
        self.playback.clear()
        self.suppressed_items.add(item)
        self.interrupted_items.add(item)
        if self.rt:
            await self.rt.send({"type": "conversation.item.truncate", "item_id": item, "content_index": 0,
                                "audio_end_ms": played})
        self.current_audio_item = None
        # Generation usually finishes before playback, so the agent line may
        # already be saved; flag it as interrupted.
        self._spawn(self._flag_interrupted(item))
        log.info("barge-in", extra={"item_id": item, "played_ms": played})

    async def _flag_interrupted(self, item_id: str) -> None:
        async with self._db_lock:
            seq = self._item_seq.get(item_id)
            if seq is not None:
                async with self.sf() as s:
                    await call_service.mark_transcript_interrupted(s, self.call_id, seq)

    async def _on_response_done(self, response: dict[str, Any]) -> None:
        self.active_response_id = None
        calls = [o for o in response.get("output", []) if o.get("type") == "function_call"]
        if response.get("status") == "cancelled":
            calls = [c for c in calls if c.get("status") == "completed"]
        if calls:
            for c in calls:
                self.stats["tool_calls"] += 1
                result = await self.toolkit.dispatch(c.get("name", ""), c.get("arguments") or "{}")
                await self.rt.send({"type": "conversation.item.create", "item": {
                    "type": "function_call_output", "call_id": c.get("call_id"),
                    "output": json.dumps(result, default=str)}})
            await self.rt.send({"type": "response.create"})
            return
        if self.toolkit.hangup_requested:
            # Goodbye spoken (no more tool calls). Let it finish playing, then hang up.
            self._spawn(self._hang_up_after_playback("call completed"))

    async def _hang_up_after_playback(self, reason: str) -> None:
        deadline = self.clock() + HANGUP_DRAIN_TIMEOUT_S
        while self.playback.is_playing and self.clock() < deadline:
            await asyncio.sleep(0.1)
        self.hangup_reason = reason
        self._hangup.set()

    # ================================================================== watchdog
    async def _watchdog(self) -> None:
        silence_limit = float(self.ctx.silence_timeout_seconds)
        max_duration = float(self.ctx.max_call_duration_seconds)
        while True:
            await asyncio.sleep(0.5)
            now = self.clock()
            elapsed = now - self.started_at
            if elapsed >= max_duration:
                self.hangup_reason = "max call duration reached"
                self._hangup.set()
                return
            if not self.wrap_up_sent and elapsed >= max_duration - WRAP_UP_LEAD_S and self.active_response_id is None:
                self.wrap_up_sent = True
                await self.rt.send({"type": "response.create",
                                    "response": {"instructions": for_turn(self.ctx, WRAP_UP_INSTRUCTION)}})
                continue
            agent_busy = self.active_response_id is not None or self.playback.is_playing
            if agent_busy or self.toolkit.hangup_requested:
                continue
            if now - self.last_activity >= silence_limit:
                self.silence_prompts += 1
                self.last_activity = now
                if self.silence_prompts > MAX_SILENCE_PROMPTS:
                    self.hangup_reason = "candidate silent"
                    self._hangup.set()
                    return
                await self.rt.send({"type": "response.create",
                                    "response": {"instructions": for_turn(self.ctx, STILL_THERE_INSTRUCTION)}})

    # ================================================================== transcripts
    def _save_line(self, speaker: Speaker, text: str, *, interrupted: bool = False, item_id: str | None = None) -> None:
        text = (text or "").strip()
        if not text:
            return
        self.transcript.append(("Candidate" if speaker == Speaker.CANDIDATE else "Agent", text))
        offset = int((self.clock() - self.started_at) * 1000) if self.started_at else None

        async def write() -> None:
            async with self._db_lock:  # keeps sequence numbers ordered
                self._seq += 1
                if item_id:
                    self._item_seq[item_id] = self._seq
                async with self.sf() as s:
                    await call_service.append_transcript(s, self.call_id, self._seq, speaker, text,
                                                         offset_ms=offset, interrupted=interrupted)

        self._spawn(write())

    def _spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._bg.add(task)
        task.add_done_callback(self._bg.discard)

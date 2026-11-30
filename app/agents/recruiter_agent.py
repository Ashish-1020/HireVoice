"""HireVoice recruiter agent — MODE A: local simulation with LiveKit Agents.

Talk to the agent through your microphone and speakers, no phone call:

    python scripts/simulate_call.py --demo          # seeds demo data, then runs console mode
    # or, with an existing call record:
    HIREVOICE_CALL_ID=<uuid> python -m app.agents.recruiter_agent console

Other LiveKit CLI modes also work (``dev`` / ``start``); then pass the call id
as job metadata: ``{"call_id": "<uuid>"}``.

The same RecruiterToolkit, state machine and prompts are used by the Exotel
phone bridge (MODE B), so behaviour is identical on real calls.
"""

import asyncio
import json
import os
import time
import uuid

from dotenv import load_dotenv

load_dotenv()

from livekit import agents  # noqa: E402
from livekit.agents import (  # noqa: E402
    Agent,
    AgentServer,
    AgentSession,
    AgentStateChangedEvent,
    CloseEvent,
    ConversationItemAddedEvent,
    JobContext,
    UserStateChangedEvent,
)

from app.agents.campaign_context import load_call_context  # noqa: E402
from app.agents.prompts import (  # noqa: E402
    STILL_THERE_INSTRUCTION,
    WRAP_UP_INSTRUCTION,
    build_instructions,
    for_turn,
    greeting_instruction,
)
from app.agents.tools import RecruiterToolkit  # noqa: E402
from app.core.logging import call_id_ctx, configure_logging, get_logger  # noqa: E402
from app.database.session import get_session_factory  # noqa: E402
from app.models.enums import Speaker  # noqa: E402
from app.services import call_service  # noqa: E402
from app.voice.audio_processor import LatencyTracker  # noqa: E402
from app.voice.livekit_adapter import build_livekit_tools, build_realtime_model  # noqa: E402

log = get_logger("hirevoice.agent")
server = AgentServer()


def _call_id_from(ctx: JobContext) -> uuid.UUID:
    meta = (ctx.job.metadata or "").strip()
    if meta:
        try:
            return uuid.UUID(json.loads(meta)["call_id"])
        except (ValueError, KeyError, TypeError):
            pass
    env = os.environ.get("HIREVOICE_CALL_ID")
    if not env:
        raise RuntimeError("No call id: set HIREVOICE_CALL_ID or pass job metadata {\"call_id\": ...}")
    return uuid.UUID(env)


class RecruiterAgent(Agent):
    def __init__(self, instructions: str, tools) -> None:
        super().__init__(instructions=instructions, tools=tools)


@server.rtc_session(agent_name="hirevoice-recruiter")
async def entrypoint(ctx: JobContext) -> None:
    configure_logging(os.environ.get("LOG_LEVEL", "INFO"))
    call_id = _call_id_from(ctx)
    call_id_ctx.set(str(call_id))
    sf = get_session_factory()

    async with sf() as s:
        await call_service.mark_call_connected(s, call_id)
        call_ctx = await load_call_context(s, call_id)
        seq = await call_service.next_transcript_sequence(s, call_id)

    toolkit = RecruiterToolkit(sf, call_ctx)
    latency = LatencyTracker()
    state = {"seq": seq, "away_prompts": 0, "closing": False}
    pending: set[asyncio.Task] = set()

    def spawn(coro) -> None:
        t = asyncio.create_task(coro)
        pending.add(t)
        t.add_done_callback(pending.discard)

    session = AgentSession(
        llm=build_realtime_model(call_ctx),
        user_away_timeout=float(call_ctx.silence_timeout_seconds),
    )

    async def save_line(speaker: Speaker, text: str, interrupted: bool) -> None:
        state["seq"] += 1
        async with sf() as s:
            await call_service.append_transcript(s, call_id, state["seq"], speaker, text, interrupted=interrupted)

    async def hang_up(reason: str) -> None:
        if state["closing"]:
            return
        state["closing"] = True
        log.info("ending session", extra={"reason": reason})
        session.shutdown(drain=True)

    @session.on("conversation_item_added")
    def _on_item(ev: ConversationItemAddedEvent) -> None:
        item = ev.item
        text = getattr(item, "text_content", None)
        role = getattr(item, "role", None)
        if text and role in ("user", "assistant"):
            spawn(save_line(Speaker.CANDIDATE if role == "user" else Speaker.AGENT, text,
                            bool(getattr(item, "interrupted", False))))

    @session.on("user_state_changed")
    def _on_user(ev: UserStateChangedEvent) -> None:
        if ev.new_state == "speaking":
            latency.candidate_started()
            state["away_prompts"] = 0
        elif ev.old_state == "speaking" and ev.new_state == "listening":
            latency.candidate_stopped()
        elif ev.new_state == "away" and not state["closing"]:
            state["away_prompts"] += 1
            if state["away_prompts"] <= 2:
                session.generate_reply(instructions=for_turn(call_ctx, STILL_THERE_INSTRUCTION))
            else:
                spawn(hang_up("silence timeout"))

    @session.on("agent_state_changed")
    def _on_agent(ev: AgentStateChangedEvent) -> None:
        if ev.new_state == "speaking":
            ms = latency.agent_audio_started()
            if ms is not None:
                log.info("response latency", extra={"latency_ms": round(ms)})
        # After complete_call the agent says goodbye; hang up once it finishes.
        if toolkit.hangup_requested and ev.old_state == "speaking" and ev.new_state in ("listening", "idle"):
            spawn(hang_up("call completed"))

    async def on_close() -> None:
        for t in list(pending):
            await asyncio.gather(t, return_exceptions=True)
        async with sf() as s:
            await call_service.record_call_metrics(s, call_id, latency.samples, {"mode": "livekit_simulation"})
            if not toolkit.completed_outcome:
                await call_service.finalize_incomplete_call(s, call_id, "session closed before complete_call")
        log.info("session closed", extra={"latency_samples": len(latency.samples)})

    closed = asyncio.Event()

    @session.on("close")
    def _on_close(ev: CloseEvent) -> None:
        async def _run() -> None:
            try:
                await on_close()
            finally:
                closed.set()
        asyncio.create_task(_run())

    async def _await_finalize() -> None:
        try:
            await asyncio.wait_for(closed.wait(), timeout=8)
        except TimeoutError:
            await on_close()

    ctx.add_shutdown_callback(_await_finalize)

    async def duration_guard() -> None:
        await asyncio.sleep(max(30, call_ctx.max_call_duration_seconds - 45))
        if not state["closing"]:
            session.generate_reply(instructions=for_turn(call_ctx, WRAP_UP_INSTRUCTION))
        await asyncio.sleep(45)
        await hang_up("max call duration")

    agent = RecruiterAgent(build_instructions(call_ctx), build_livekit_tools(toolkit))
    await session.start(room=ctx.room, agent=agent)
    spawn(duration_guard())
    t0 = time.monotonic()
    await session.generate_reply(instructions=for_turn(call_ctx, greeting_instruction(call_ctx)))
    log.info("greeting sent", extra={"ms": round((time.monotonic() - t0) * 1000)})


if __name__ == "__main__":
    agents.cli.run_app(server)

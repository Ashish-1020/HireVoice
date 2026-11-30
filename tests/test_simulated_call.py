"""Integration: a complete simulated recruitment phone call through the real
ExotelCallBridge (AgentStream protocol) with a scripted speech model."""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import select

from app.models import Call, CallTranscript, CampaignCandidate, InterviewBooking, ScreeningAnswer
from app.models.enums import CallOutcome, CampaignCandidateStatus, Speaker
from app.models.enums import ConversationState as S
from app.voice.audio_processor import EXOTEL_CHUNK_MULTIPLE, EXOTEL_MIN_CHUNK, b64decode
from app.voice.websocket_handler import ExotelCallBridge
from tests.factories import create_call, create_campaign, create_candidate, create_slots
from tests.fakes import FakeExotelSocket, FakeRealtime, Say, Tool


@pytest.fixture
async def call(session_factory, org):
    async with session_factory() as s:
        campaign = await create_campaign(s, org.id)
        cand = await create_candidate(s, org.id, campaign_id=campaign.id)
        await create_slots(s, campaign.id, 3)
        return await create_call(s, campaign, cand)


def first_slot(outputs):
    return {"slot_id": outputs[-1]["slots"][0]["slot_id"], "candidate_confirmed": True}


HAPPY_PATH = [
    Say("Hi, this is Asha, an AI recruitment assistant from Acme Payments. Am I speaking with Ravi?",
        "Yes, this is Ravi. I have a few minutes."),
    Tool("confirm_identity_and_consent", {"is_correct_person": True, "agreed_to_continue": True}),
    Say("Great! It's a backend Python role in Bengaluru. How many years of Python experience do you have?",
        "Around four years."),
    Tool("save_screening_answer", {"question_key": "experience_years", "answer": "around four years",
                                   "confidence": "confirmed", "normalized_value": 4}),
    Say("Thanks. What is your notice period?", "Thirty days."),
    Tool("save_screening_answer", {"question_key": "notice_period", "answer": "30 days", "confidence": "confirmed",
                                   "normalized_value": "30 days"}),
    Say("Are you open to relocating to Bengaluru?", "Yes, I am."),
    Tool("save_screening_answer", {"question_key": "relocation", "answer": "yes", "confidence": "confirmed",
                                   "normalized_value": "yes"}),
    Tool("get_available_interview_slots", {}),
    Say("I have a few interview times. Does the first one work?", "Yes, the first one."),
    Tool("book_interview", first_slot),
    Tool("complete_call", {"outcome": "interview_booked",
                           "summary": "Ravi has ~4 years Python, 30-day notice, open to relocation. Interview booked."}),
    Say("You're all set. Thank you, Ravi, goodbye!"),
]


async def run_bridge(sf, call, socket, factory, timeout=15):
    bridge = ExotelCallBridge(socket, call_id=call.id, session_factory=sf, realtime_factory=factory)
    await asyncio.wait_for(bridge.run(), timeout)
    return bridge


async def test_complete_simulated_recruitment_call(session_factory, call) -> None:
    sock = FakeExotelSocket(sample_rate=8000)
    model = FakeRealtime(HAPPY_PATH)
    sock.connect_and_start()
    for _ in range(5):
        sock.media()

    bridge = await run_bridge(session_factory, call, sock, lambda ctx: model)

    # --- model session was configured from the campaign
    cfg = model.session_config
    assert cfg["type"] == "realtime" and cfg["audio"]["input"]["format"] == {"type": "audio/pcm", "rate": 24000}
    assert cfg["audio"]["input"]["turn_detection"]["interrupt_response"] is True
    assert "Acme Payments" in cfg["instructions"] and len(cfg["tools"]) == 9
    # --- inbound audio streamed to the model (resampled 8k -> 24k = 3x bytes)
    appends = [e for e in model.sent if e["type"] == "input_audio_buffer.append"]
    total_in = sum(len(b64decode(a["audio"])) for a in appends)
    assert len(appends) == 5 and abs(total_in - 5 * 3 * 1600) <= 12
    # --- outbound audio follows Exotel's framing rules, each chunk followed by a mark
    media = sock.of("media")
    assert media and all(len(b64decode(m["media"]["payload"])) % EXOTEL_CHUNK_MULTIPLE == 0 for m in media)
    assert all(len(b64decode(m["media"]["payload"])) >= EXOTEL_MIN_CHUNK for m in media)
    assert all(m["stream_sid"] == "MZ1" for m in media) and len(sock.of("mark")) == len(media)
    # --- every tool succeeded, the agent hung up by closing the socket
    assert all(o["success"] for o in model.tool_outputs), model.tool_outputs
    assert sock.closed and bridge.end_reason == "call completed"
    assert bridge.stats["tool_calls"] == 7

    async with session_factory() as s:
        c = await s.get(Call, call.id)
        assert c.conversation_state == S.COMPLETED and c.outcome == CallOutcome.INTERVIEW_BOOKED
        assert c.summary.startswith("Ravi has ~4 years")
        assert c.answered_at is not None and c.state_context["exotel_call_sid"] == "CA123"
        history = [h["to"] for h in c.state_context["history"]]
        assert history == ["CONNECTED", "INTRODUCTION", "CONSENT_CONFIRMATION", "JOB_EXPLANATION", "SCREENING",
                           "AVAILABILITY_COLLECTION", "SLOT_SELECTION", "BOOKING_CONFIRMATION", "COMPLETED"]
        assert c.avg_response_latency_ms is not None and c.metrics["end_reason"] == "call completed"
        answers = (await s.execute(select(ScreeningAnswer).where(ScreeningAnswer.call_id == call.id))).scalars().all()
        assert len(answers) == 3
        assert (await s.execute(select(InterviewBooking).where(InterviewBooking.call_id == call.id))).scalar_one()
        lines = (await s.execute(select(CallTranscript).where(CallTranscript.call_id == call.id)
                                 .order_by(CallTranscript.sequence))).scalars().all()
        assert [ln.sequence for ln in lines] == list(range(1, len(lines) + 1))
        assert lines[0].speaker == Speaker.AGENT and "AI recruitment assistant" in lines[0].text
        assert any(ln.speaker == Speaker.CANDIDATE and "four years" in ln.text for ln in lines)
        cc = await s.get(CampaignCandidate, c.campaign_candidate_id)
        assert cc.status == CampaignCandidateStatus.COMPLETED and cc.screening_result["interview_booking"]


async def test_barge_in_clears_audio_and_truncates(session_factory, call) -> None:
    sock = FakeExotelSocket(sample_rate=24000, ack_marks=False)  # nothing has played yet
    model = FakeRealtime([Say("Hello, this is Asha, an AI recruitment assistant calling from Acme...",
                              "Sorry, who is this?", audio_ms=2000)])
    sock.connect_and_start()

    async def hang_up_after_barge_in():
        # Wait for the condition (not a fixed timer) so the test is robust under load.
        for _ in range(250):
            if sock.of("clear"):
                break
            await asyncio.sleep(0.02)
        await asyncio.sleep(0.05)
        sock.stop("callended")

    asyncio.create_task(hang_up_after_barge_in())
    bridge = await run_bridge(session_factory, call, sock, lambda ctx: model)

    assert bridge.stats["barge_ins"] == 1
    assert len(sock.of("clear")) == 1
    trunc = [e for e in model.sent if e["type"] == "conversation.item.truncate"]
    assert trunc and trunc[0]["audio_end_ms"] == 0 and trunc[0]["content_index"] == 0
    async with session_factory() as s:
        lines = (await s.execute(select(CallTranscript).where(CallTranscript.call_id == call.id))).scalars().all()
        assert any(ln.speaker == Speaker.AGENT and ln.interrupted for ln in lines)


async def test_candidate_hangs_up_mid_screening(session_factory, call) -> None:
    sock = FakeExotelSocket()
    model = FakeRealtime([
        Say("Hi, I'm Asha, an AI recruitment assistant from Acme. Is this Ravi?", "Yes."),
        Tool("confirm_identity_and_consent", {"is_correct_person": True, "agreed_to_continue": True}),
        Say("How many years of Python?", "Five."),
        Tool("save_screening_answer", {"question_key": "experience_years", "answer": "five",
                                       "confidence": "confirmed", "normalized_value": 5}),
        Say("And your notice period?"),
    ])
    sock.connect_and_start()

    async def hang_up_when_screening():
        while len(model.tool_outputs) < 2:
            await asyncio.sleep(0.02)
        await asyncio.sleep(0.1)
        sock.stop("callended")

    asyncio.create_task(hang_up_when_screening())
    bridge = await run_bridge(session_factory, call, sock, lambda ctx: model)
    assert "callended" in bridge.end_reason

    async with session_factory() as s:
        c = await s.get(Call, call.id)
        assert c.outcome == CallOutcome.INCOMPLETE and c.conversation_state == S.FAILED
        assert c.state_context["last_live_state"] == "SCREENING"
        cc = await s.get(CampaignCandidate, c.campaign_candidate_id)
        assert cc.status == CampaignCandidateStatus.PENDING and cc.next_attempt_at is not None
        assert (await s.execute(select(ScreeningAnswer).where(ScreeningAnswer.call_id == call.id))).scalar_one()


async def test_model_connection_drop_reconnects(session_factory, call) -> None:
    sock = FakeExotelSocket()
    first = FakeRealtime([Say("Hi, I'm Asha, an AI recruitment assistant from Acme.")], drop_after_step=1)
    second = FakeRealtime([
        Say("Sorry about that. Am I speaking with Ravi?", "No, wrong number."),
        Tool("confirm_identity_and_consent", {"is_correct_person": False, "agreed_to_continue": False}),
        Say("Apologies for the confusion. Goodbye."),
    ])
    models = iter([first, second])
    sock.connect_and_start()
    bridge = await run_bridge(session_factory, call, sock, lambda ctx: next(models))

    assert bridge.stats["reconnects"] == 1
    resume = [e for e in second.sent if e["type"] == "response.create"][0]
    assert "technical interruption" in resume["response"]["instructions"]
    assert "AI recruitment assistant" in resume["response"]["instructions"]  # transcript carried over
    async with session_factory() as s:
        c = await s.get(Call, call.id)
        assert c.outcome == CallOutcome.WRONG_NUMBER


async def test_no_start_event_is_handled(session_factory, call, monkeypatch) -> None:
    from app.voice import websocket_handler
    monkeypatch.setattr(websocket_handler, "START_TIMEOUT_S", 0.3)
    sock = FakeExotelSocket()
    await run_bridge(session_factory, call, sock, lambda ctx: FakeRealtime([]))
    async with session_factory() as s:
        c = await s.get(Call, call.id)
        assert c.conversation_state == S.FAILED and c.outcome == CallOutcome.FAILED


def test_stream_endpoint_rejects_bad_token() -> None:
    from starlette.testclient import TestClient
    from starlette.websockets import WebSocketDisconnect

    from app.main import app
    with TestClient(app) as tc:
        with pytest.raises(WebSocketDisconnect):
            with tc.websocket_connect("/api/v1/voice/exotel/stream?call_id=00000000-0000-0000-0000-000000000000"
                                      "&token=forged") as ws:
                ws.receive_text()

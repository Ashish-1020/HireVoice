"""Audio framing, resampling, Exotel protocol parsing and the Exotel REST client."""

from __future__ import annotations

import json
import uuid

import httpx
import numpy as np
import pytest

from app.core.errors import ProviderError
from app.models.enums import CallStatus
from app.telephony.exotel_client import ExotelClient, map_exotel_status
from app.telephony.provider_interface import OutboundCallRequest, build_call_urls
from app.voice.audio_processor import (
    EXOTEL_CHUNK_MULTIPLE,
    EXOTEL_MIN_CHUNK,
    LatencyTracker,
    OutboundAudioBuffer,
    PlaybackTracker,
    chunk_bytes_for,
)
from app.voice.audio_resampler import StreamingResampler
from app.voice.exotel_adapter import clear_message, mark_message, media_message, parse_message


@pytest.mark.parametrize("rate,expected", [(8000, 3200), (16000, 3200), (24000, 4800)])
def test_chunk_sizes_follow_exotel_rules(rate: int, expected: int) -> None:
    assert chunk_bytes_for(rate) == expected
    assert expected % EXOTEL_CHUNK_MULTIPLE == 0 and expected >= EXOTEL_MIN_CHUNK


def test_outbound_buffer_chunks_and_pads() -> None:
    buf = OutboundAudioBuffer(8000)
    out = buf.push(b"\x01" * 7000)
    assert [len(c) for c in out] == [3200, 3200] and len(buf) == 600
    tail = buf.flush()
    assert len(tail) == 1 and len(tail[0]) == 3200 and tail[0].endswith(b"\x00" * 100)
    assert buf.flush() == []


def _sine(rate: int, ms: int, freq: float = 440.0) -> bytes:
    t = np.arange(int(rate * ms / 1000)) / rate
    return (np.sin(2 * np.pi * freq * t) * 8000).astype("<i2").tobytes()


@pytest.mark.parametrize("src,dst", [(8000, 24000), (24000, 8000), (16000, 24000), (24000, 16000)])
def test_streaming_resampler_length_and_continuity(src: int, dst: int) -> None:
    r = StreamingResampler(src, dst)
    pcm = _sine(src, 1000)
    step = src * 2 // 50  # 20 ms chunks
    out = b"".join(r.process(pcm[i:i + step]) for i in range(0, len(pcm), step))
    expected = dst  # 1 s of audio
    assert abs(len(out) // 2 - expected) <= 3
    y = np.frombuffer(out, dtype="<i2").astype(float)
    # Tone survives (amplitude close to input), no clicks between chunks.
    assert 6000 < np.abs(y[200:-200]).max() < 9000
    assert np.abs(np.diff(y[200:-200])).max() < 8000 * 2 * np.pi * 440 / dst * 1.5 + 50


def test_resampler_passthrough() -> None:
    r = StreamingResampler(24000, 24000)
    assert r.passthrough and r.process(b"\x01\x02") == b"\x01\x02"


def test_playback_tracker() -> None:
    p = PlaybackTracker()
    m1 = p.sent("item1", 200)
    m2 = p.sent("item1", 200)
    p.sent("item2", 100)
    assert p.is_playing and p.played_ms("item1") == 0
    p.acked(m2)  # acks are cumulative
    assert p.played_ms("item1") == 400 and p.is_playing
    assert m1 != m2


def test_latency_tracker() -> None:
    lt = LatencyTracker()
    assert lt.agent_audio_started(1.0) is None
    lt.candidate_stopped(10.0)
    assert lt.agent_audio_started(10.45) == pytest.approx(450)
    assert lt.samples == [pytest.approx(450)]


def test_parse_exotel_messages() -> None:
    start = parse_message(json.dumps({"event": "start", "sequence_number": "1", "stream_sid": "MZ1", "start": {
        "stream_sid": "MZ1", "call_sid": "CA1", "account_sid": "acc", "from": "+91", "to": "+91",
        "custom_parameters": {"call_id": "x"}, "media_format": {"encoding": "audio/x-raw", "sample_rate": "16000",
                                                                 "bit_rate": "16"}}}))
    assert start.start.sample_rate == 16000 and start.start.call_sid == "CA1" and start.sequence_number == 1
    media = parse_message('{"event":"media","sequence_number":3,"stream_sid":"MZ1",'
                          '"media":{"chunk":"2","timestamp":"200","payload":"AQI="}}')
    assert media.audio == b"\x01\x02" and media.timestamp_ms == 200
    assert parse_message('{"event":"mark","stream_sid":"MZ1","mark":{"name":"a1"}}').mark_name == "a1"
    assert parse_message('{"event":"stop","stream_sid":"MZ1","stop":{"reason":"callended"}}').stop_reason == "callended"
    assert parse_message('{"event":"dtmf","stream_sid":"MZ1","dtmf":{"digit":"5","duration":"100"}}').dtmf_digit == "5"
    with pytest.raises(ValueError):
        parse_message('{"no_event": 1}')


def test_build_exotel_messages() -> None:
    assert json.loads(media_message("MZ1", b"\x01\x02")) == {"event": "media", "stream_sid": "MZ1",
                                                              "media": {"payload": "AQI="}}
    assert json.loads(mark_message("MZ1", "a1")) == {"event": "mark", "stream_sid": "MZ1", "mark": {"name": "a1"}}
    assert json.loads(clear_message("MZ1")) == {"event": "clear", "stream_sid": "MZ1"}


def test_call_urls_are_signed() -> None:
    cid = uuid.uuid4()
    urls = build_call_urls(cid)
    assert urls.stream_url.startswith("wss://hirevoice.test/api/v1/voice/exotel/stream?")
    assert f"call_id={cid}" in urls.stream_url and "sample-rate=24000" in urls.stream_url
    assert urls.status_callback_url.startswith("https://hirevoice.test/api/v1/webhooks/exotel/events?")
    assert len(urls.stream_url) < 600


def _client(handler) -> ExotelClient:
    return ExotelClient(account_sid="acme1", api_key="KEY", api_token="TOKEN", subdomain="api.in.exotel.com",
                        caller_id="08047000000", transport=httpx.MockTransport(handler))


def _req() -> OutboundCallRequest:
    return OutboundCallRequest(call_id=uuid.uuid4(), to_number="+919876543210", record=False, time_limit_seconds=600,
                               stream_url="wss://h/s?call_id=1", status_callback_url="https://h/cb", custom_field="c1")


async def test_exotel_connect_request_format() -> None:
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers["authorization"]
        seen["body"] = request.content.decode()
        seen["ctype"] = request.headers["content-type"]
        return httpx.Response(200, json={"Call": {"Sid": "abc123", "Status": "in-progress"}})

    res = await _client(handler).initiate_call(_req())
    assert res.provider_call_id == "abc123" and res.status == CallStatus.IN_PROGRESS
    assert seen["url"] == "https://api.in.exotel.com/v1/Accounts/acme1/Calls/connect"
    assert seen["auth"].startswith("Basic ") and seen["ctype"].startswith("multipart/form-data")
    for field, value in [("From", "+919876543210"), ("CallerId", "08047000000"), ("StreamType", "bidirectional"),
                         ("StreamUrl", "wss://h/s?call_id=1"), ("StatusCallbackContentType", "application/json"),
                         ("TimeLimit", "600"), ("CustomField", "c1")]:
        assert f'name="{field}"\r\n\r\n{value}' in seen["body"]
    assert seen["body"].count('name="StatusCallbackEvents[]"') == 3


async def test_exotel_errors_become_provider_errors() -> None:
    client = _client(lambda r: httpx.Response(403, json={"RestException": {"Message": "Not enabled"}}))
    with pytest.raises(ProviderError, match="Not enabled"):
        await client.initiate_call(_req())
    xml = _client(lambda r: httpx.Response(200, text="<TwilioResponse><Call><Sid>x9</Sid><Status>queued</Status>"
                                                     "</Call></TwilioResponse>"))
    assert (await xml.initiate_call(_req())).provider_call_id == "x9"


def test_exotel_status_mapping() -> None:
    assert map_exotel_status("no-answer") == CallStatus.NO_ANSWER
    assert map_exotel_status("In-Progress") == CallStatus.IN_PROGRESS
    assert map_exotel_status("weird") is None


def test_exotel_from_settings_requires_credentials() -> None:
    with pytest.raises(ProviderError, match="not configured"):
        ExotelClient.from_settings()

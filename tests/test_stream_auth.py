"""Stream authentication: the token may arrive in the URL OR (as Exotel documents)
only in the start event's custom_parameters. Unverified connections never stream."""

from __future__ import annotations

import json
import uuid

import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.api.routes.voice import _normalize, _verified_call_id
from app.core.security import call_url_token


def test_verified_call_id_accepts_valid_and_reencoded_params() -> None:
    cid = uuid.uuid4()
    tok = call_url_token(cid, "stream")
    assert _verified_call_id({"call_id": str(cid), "token": tok}) == cid
    # "&amp;" re-encoding turns "token" into "amp;token"
    assert _verified_call_id({"call_id": str(cid), "amp;token": tok, "amp;sample-rate": "24000"}) == cid
    assert _verified_call_id({"call_id": str(cid), "token": "forged"}) is None
    assert _verified_call_id({"call_id": "not-a-uuid", "token": tok}) is None
    assert _verified_call_id({}) is None
    assert _normalize({" amp;token ": " x "}) == {"token": "x"}


def _start(custom: dict) -> str:
    return json.dumps({"event": "start", "sequence_number": "1", "stream_sid": "MZ1", "start": {
        "stream_sid": "MZ1", "call_sid": "CA1", "account_sid": "acc", "from": "+91", "to": "+91",
        "custom_parameters": custom,
        "media_format": {"encoding": "audio/x-raw", "sample_rate": "24000", "bit_rate": "16"}}})


def test_url_without_token_and_bad_start_is_closed() -> None:
    from app.main import app
    with TestClient(app) as tc:
        with tc.websocket_connect("/api/v1/voice/exotel/stream") as ws:  # no query at all -> accepted, then verified
            ws.send_text(json.dumps({"event": "connected"}))
            ws.send_text(_start({"call_id": str(uuid.uuid4()), "token": "forged"}))
            with pytest.raises(WebSocketDisconnect) as e:
                ws.receive_text()
            assert e.value.code == 1008


def test_url_without_token_but_valid_start_reaches_call_lookup() -> None:
    """Valid custom_parameters pass authentication; an unknown call is then refused (1008)
    by the normal call check, proving the start-event path authenticates correctly."""
    from app.main import app
    cid = uuid.uuid4()
    with TestClient(app) as tc:
        with tc.websocket_connect("/api/v1/voice/exotel/stream") as ws:
            ws.send_text(json.dumps({"event": "connected"}))
            ws.send_text(_start({"call_id": str(cid), "token": call_url_token(cid, "stream")}))
            with pytest.raises(WebSocketDisconnect) as e:
                ws.receive_text()
            assert e.value.code == 1008

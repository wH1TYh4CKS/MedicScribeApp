"""Adversarial WebSocket tests: a hostile or buggy client must never crash the
session, leave audio on disk, or leak a concurrency slot."""

import json

import pytest
from fastapi.testclient import TestClient

from medicscribe_server.config import settings
from medicscribe_server.main import app


@pytest.fixture
def tmp_audio_dir(tmp_path, monkeypatch):
    audio_dir = tmp_path / "audio"
    audio_dir.mkdir()
    monkeypatch.setattr(settings, "audio_dir", audio_dir)
    monkeypatch.setattr(settings, "asr_enabled", False)
    monkeypatch.setattr(app.state, "active_sessions", 0, raising=False)
    monkeypatch.setattr(app.state, "sessions_by_ip", {}, raising=False)
    yield audio_dir


def _drain(ws, limit: int = 5) -> list[dict]:
    got: list[dict] = []
    for _ in range(limit):
        try:
            got.append(json.loads(ws.receive_text()))
        except Exception:
            break
    return got


def test_stop_before_start_leaves_no_audio(tmp_audio_dir):
    client = TestClient(app)
    with client.websocket_connect("/ws/scribe") as ws:
        ws.send_text(json.dumps({"type": "stop"}))
        _drain(ws)
    assert list(tmp_audio_dir.iterdir()) == []
    assert app.state.active_sessions == 0


def test_repeated_stop_is_harmless(tmp_audio_dir):
    client = TestClient(app)
    with client.websocket_connect("/ws/scribe") as ws:
        ws.send_text(json.dumps({"type": "start", "session_id": "twice"}))
        assert json.loads(ws.receive_text())["type"] == "ack"
        ws.send_text(json.dumps({"type": "stop"}))
        ws.send_text(json.dumps({"type": "stop"}))
        got = _drain(ws)
    assert sum(1 for m in got if m["type"] == "audio_deleted") == 1, got
    assert not (tmp_audio_dir / "twice.wav").exists()
    assert app.state.active_sessions == 0


def test_binary_before_start_is_dropped(tmp_audio_dir):
    client = TestClient(app)
    with client.websocket_connect("/ws/scribe") as ws:
        ws.send_bytes(b"\x01\x02" * 800)
        ws.send_text(json.dumps({"type": "start", "session_id": "late-start"}))
        assert json.loads(ws.receive_text())["type"] == "ack"
        ws.send_text(json.dumps({"type": "stop"}))
        _drain(ws)
    assert list(tmp_audio_dir.iterdir()) == []


def test_oversized_text_frame_is_rejected_not_fatal(tmp_audio_dir):
    client = TestClient(app)
    junk = "x" * (2 * 1024 * 1024)
    with client.websocket_connect("/ws/scribe") as ws:
        ws.send_text(junk)
        err = json.loads(ws.receive_text())
        assert err["type"] == "error"
        assert err["code"] == "INVALID_MESSAGE"
        # The session still works after the bad frame.
        ws.send_text(json.dumps({"type": "start", "session_id": "after-junk"}))
        assert json.loads(ws.receive_text())["type"] == "ack"
        ws.send_text(json.dumps({"type": "stop"}))
        _drain(ws)
    assert list(tmp_audio_dir.iterdir()) == []


def test_rapid_reconnects_release_every_slot(tmp_audio_dir):
    client = TestClient(app)
    for i in range(25):
        with client.websocket_connect("/ws/scribe") as ws:
            ws.send_text(json.dumps({"type": "start", "session_id": f"rapid-{i}"}))
            assert json.loads(ws.receive_text())["type"] == "ack"
    assert app.state.active_sessions == 0
    assert app.state.sessions_by_ip == {}
    assert list(tmp_audio_dir.iterdir()) == []


def test_disconnect_mid_recording_deletes_wav(tmp_audio_dir):
    client = TestClient(app)
    with client.websocket_connect("/ws/scribe") as ws:
        ws.send_text(json.dumps({"type": "start", "session_id": "dropped"}))
        assert json.loads(ws.receive_text())["type"] == "ack"
        ws.send_bytes(b"\x00\x01" * 1600)
    assert not (tmp_audio_dir / "dropped.wav").exists()
    assert app.state.active_sessions == 0

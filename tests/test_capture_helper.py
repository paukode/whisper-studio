"""The capture-helper relay (server/capture_helper.py): a source install's page
reaches the helper program through one WebSocket, the same JSON lines both
ways. A stand-in helper (a shell script) replaces the Swift program."""

import json
import re
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from server import capture_helper


def _stand_in(tmp_path, body: str) -> str:
    path = tmp_path / "whisper-capture"
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)
    return str(path)


@pytest.fixture
def client(monkeypatch):
    monkeypatch.delenv("WHISPER_HOME", raising=False)
    # A macOS the helper runs on, whatever machine runs the tests.
    monkeypatch.setattr(capture_helper, "macos_version", lambda: capture_helper.HELPER_MIN_MACOS)
    app = FastAPI()
    app.include_router(capture_helper.router)
    return TestClient(app, headers={"origin": "http://127.0.0.1:41430"})


def test_status_is_available_with_an_executable_helper(client, tmp_path, monkeypatch):
    monkeypatch.setattr(capture_helper, "helper_path", lambda: _stand_in(tmp_path, "exit 0"))

    assert client.get("/api/capture-helper/status").json() == {"available": True}


def test_status_is_unavailable_without_a_helper(client, tmp_path, monkeypatch):
    monkeypatch.setattr(capture_helper, "helper_path", lambda: str(tmp_path / "missing"))

    assert client.get("/api/capture-helper/status").json() == {"available": False}


def test_status_is_unavailable_in_the_packaged_app(client, tmp_path, monkeypatch):
    """The app window has the native bridges; the relay is for browsers only."""
    monkeypatch.setattr(capture_helper, "helper_path", lambda: _stand_in(tmp_path, "exit 0"))
    monkeypatch.setenv("WHISPER_HOME", str(tmp_path))

    assert client.get("/api/capture-helper/status").json() == {"available": False}


def test_the_relay_passes_lines_both_ways(client, tmp_path, monkeypatch):
    """Each page message reaches the helper as one line, and each helper line
    reaches the page."""
    echo = 'while read -r line; do echo "{\\"channel\\":\\"audio\\",\\"event\\":\\"onEcho\\",\\"args\\":[$line]}"; done'
    monkeypatch.setattr(capture_helper, "helper_path", lambda: _stand_in(tmp_path, echo))

    with client.websocket_connect("/ws/capture-helper") as ws:
        ws.send_text(json.dumps({"channel": "audio", "cmd": "list"}))
        reply = json.loads(ws.receive_text())

    assert reply == {
        "channel": "audio",
        "event": "onEcho",
        "args": [{"channel": "audio", "cmd": "list"}],
    }


def test_a_helper_that_stops_is_reported_on_both_channels(client, tmp_path, monkeypatch):
    monkeypatch.setattr(capture_helper, "helper_path", lambda: _stand_in(tmp_path, "exit 3"))

    with client.websocket_connect("/ws/capture-helper") as ws:
        first = ws.receive_json()
        second = ws.receive_json()

    message = "The capture helper stopped (exit code 3)."
    assert first == {"channel": "audio", "event": "onError", "args": [message]}
    assert second == {"channel": "mic", "event": "onError", "args": [message]}


def test_a_missing_helper_is_an_error_not_a_silent_page(client, tmp_path, monkeypatch):
    monkeypatch.setattr(capture_helper, "helper_path", lambda: str(tmp_path / "missing"))

    with client.websocket_connect("/ws/capture-helper") as ws:
        first = ws.receive_json()

    assert first["event"] == "onError"
    assert "bash setup.sh" in first["args"][0]


def test_a_second_page_is_refused_while_one_is_connected(client, tmp_path, monkeypatch):
    """Two helpers would open the microphone twice."""
    monkeypatch.setattr(
        capture_helper, "helper_path", lambda: _stand_in(tmp_path, "cat >/dev/null")
    )

    with client.websocket_connect("/ws/capture-helper"):
        with client.websocket_connect("/ws/capture-helper") as second:
            refused = second.receive_json()
            assert second.receive_json()["channel"] == "mic"
            with pytest.raises(WebSocketDisconnect):
                second.receive_json()

    assert refused["event"] == "onError"
    assert "Another Whisper Studio page" in refused["args"][0]


def test_a_cross_site_page_is_refused(client, tmp_path, monkeypatch):
    monkeypatch.setattr(capture_helper, "helper_path", lambda: _stand_in(tmp_path, "cat"))

    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect(
            "/ws/capture-helper", headers={"origin": "https://evil.example"}
        ) as ws:
            ws.receive_text()


@pytest.mark.parametrize("origin", [None, ""])
def test_a_handshake_with_no_origin_is_refused(client, tmp_path, monkeypatch, origin):
    """Only pages use the relay, and pages always send an Origin."""
    monkeypatch.setattr(capture_helper, "helper_path", lambda: _stand_in(tmp_path, "cat"))
    client.headers.pop("origin")
    headers = {} if origin is None else {"origin": origin}

    with pytest.raises(WebSocketDisconnect) as refused:
        with client.websocket_connect("/ws/capture-helper", headers=headers) as ws:
            ws.receive_text()
    assert refused.value.code == 1008


# The helper is built for a newer macOS than the app's own floor.

MAJOR, MINOR = capture_helper.HELPER_MIN_MACOS


def test_the_minimum_macos_is_the_one_the_helper_is_built_for():
    script = Path(__file__).resolve().parents[1] / "macapp" / "helper" / "build_helper.sh"
    target = re.search(r"-target arm64-apple-macos(\d+)\.(\d+)", script.read_text())

    assert (int(target[1]), int(target[2])) == capture_helper.HELPER_MIN_MACOS
    assert MINOR > 0  # the cases below need a version under it on the same major


@pytest.mark.parametrize(
    ("macos", "available"),
    [
        ((MAJOR, MINOR - 1), False),
        ((MAJOR, MINOR), True),
        ((MAJOR, MINOR + 1), True),
        ((MAJOR - 1, MINOR + 5), False),
        ((MAJOR + 1, 0), True),
    ],
)
def test_status_follows_the_helpers_minimum_macos(client, tmp_path, monkeypatch, macos, available):
    monkeypatch.setattr(capture_helper, "helper_path", lambda: _stand_in(tmp_path, "exit 0"))
    monkeypatch.setattr(capture_helper, "macos_version", lambda: macos)

    assert client.get("/api/capture-helper/status").json() == {"available": available}


def test_the_relay_never_starts_a_helper_this_macos_cannot_run(client, tmp_path, monkeypatch):
    """A page that asks anyway gets the reason, and no helper process (so no
    device) is opened."""
    started = tmp_path / "started"
    helper = _stand_in(tmp_path, f"touch {started}\ncat >/dev/null")
    monkeypatch.setattr(capture_helper, "helper_path", lambda: helper)
    monkeypatch.setattr(capture_helper, "macos_version", lambda: (MAJOR, MINOR - 1))

    with client.websocket_connect("/ws/capture-helper") as ws:
        first = ws.receive_json()
        second = ws.receive_json()
        with pytest.raises(WebSocketDisconnect):
            ws.receive_json()

    assert (first["channel"], second["channel"]) == ("audio", "mic")
    assert first["event"] == "onError" and first["args"] == second["args"]
    assert f"macOS {MAJOR}.{MINOR}" in first["args"][0]
    assert "setup.sh" not in first["args"][0]  # a new setup run does not help
    assert not started.exists()


def test_the_helper_and_the_page_agree_on_the_ready_line():
    """The page offers native capture only after the helper's ready line, so
    a rename on one side alone would turn native capture off without a word."""
    root = Path(__file__).resolve().parents[1]
    swift = (root / "macapp" / "helper" / "main.swift").read_text()
    page = (root / "src" / "services" / "captureHelperBridge.ts").read_text()

    sent = re.search(r'^send\("(\w+)", "(\w+)", \[\]\)$', swift, re.M)
    assert sent, "the helper no longer writes a line when it starts"
    channel, event = sent.groups()
    assert f"message.channel === '{channel}' && message.event === '{event}'" in page
    # It is the first line: written before the helper reads a command.
    assert swift.index(sent[0]) < swift.index("readLine()")

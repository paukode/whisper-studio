"""Speaker labels follow the sentence (server/diarization/live.py).

Field logs: labelling a sentence before sending it held the transcript back
by the speaker model's load (3 to 4 s on the first sentence) and by every
handover check (about 2 s each), and while it ran the socket read no audio.
These drive the real /ws handler with a scripted engine and a scripted
speaker session: the sentence must reach the client before its label is
known, audio must keep flowing while labelling is stuck, and the label (or a
handover split) must still arrive, and arrive before a stop completes.
"""

import os
import threading
import time
import wave
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

import numpy as np
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import server.websocket as ws_mod
from server import diarization

_PCM = b"\x00\x00" * 1600


def _final(text: str) -> dict:
    return {"kind": "final", "text": text, "audio": np.zeros(16000, dtype=np.float32)}


class _Session:
    def __init__(self, script):
        self._script = script

    def process(self, raw_pcm):
        return self._script.pop(0) if self._script else []

    def finish(self):
        return []

    def close(self):
        pass


class _Backend:
    def __init__(self):
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="labels-asr")
        self.script: list[list[dict]] = []
        self.warmed = threading.Event()

    def is_loaded(self):
        return True

    def load(self):
        pass

    def warm(self):
        self.warmed.set()

    def create_session(self):
        session, self.script = _Session(self.script), []
        return session


class _Speakers:
    """A speaker session whose next label the test decides."""

    def __init__(self):
        self.label = "Speaker 1"
        self.assigned: list[int] = []
        self.expected: list = []
        self.dropped: list = []
        self.labels_after: list = []

    def fallback_label(self):
        return "Speaker 1"

    def assign(self, chunk_id, embedding, duration=None, text=""):
        self.assigned.append(chunk_id)
        return self.label

    def maybe_recluster(self):
        return {}

    def take_new_names(self):
        return {}

    def known_names(self):
        return {}

    def set_expected(self, count):
        self.expected.append(count)

    def start_labels_after(self, highest):
        self.labels_after.append(highest)


@dataclass
class _Span:
    text: str
    audio: np.ndarray
    embedding: np.ndarray | None = None
    overlap: bool = False


@pytest.fixture
def harness(monkeypatch):
    backend = _Backend()
    speakers = _Speakers()
    gate = threading.Event()
    gate.set()
    conf = {
        "transcription_backend": "streaming",
        "translate_mode": "off",
        "speaker_split_turns": False,
    }

    def embed(audio):
        gate.wait(10)
        return np.ones(4, dtype=np.float32)

    monkeypatch.setattr(ws_mod, "get_backend", lambda name: backend)
    monkeypatch.setattr(ws_mod, "config_value", lambda key, default=None: conf.get(key, default))
    monkeypatch.setattr(diarization, "embed", embed)
    monkeypatch.setattr(diarization, "get_session", lambda sid: speakers)
    monkeypatch.setattr(diarization, "drop_session", speakers.dropped.append)
    ws_mod._chunk_counters.clear()
    ws_mod._carryover.clear()
    app = FastAPI()
    app.include_router(ws_mod.router)
    with TestClient(
        app, base_url="http://localhost", headers={"origin": "http://127.0.0.1:41430"}
    ) as client:
        yield client, backend, speakers, gate, conf
    gate.set()
    ws_mod._chunk_counters.clear()
    ws_mod._carryover.clear()
    backend.executor.shutdown(wait=True)


def _until(ws, kind):
    frames = []
    while True:
        frame = ws.receive_json()
        frames.append(frame)
        if frame["type"] == kind:
            return frames


def test_a_sentence_is_sent_before_its_label_and_audio_keeps_flowing(harness):
    client, backend, speakers, gate, _ = harness
    gate.clear()  # the speaker model is "loading": labelling is stuck
    speakers.label = "Speaker 2"
    backend.script = [[_final("Good afternoon Marcin.")], [{"kind": "interim", "text": "I can't"}]]
    with client.websocket_connect("/ws?session_id=labels-1&take=t1") as ws:
        ws.send_bytes(_PCM)
        sent = _until(ws, "transcript")[-1]
        assert sent["text"] == "Good afternoon Marcin." and sent["speaker"] == "Speaker 1"
        # Labelling is still stuck, yet the next chunk of audio is read and
        # its draft comes back.
        ws.send_bytes(_PCM)
        assert _until(ws, "interim")[-1]["text"] == "I can't"
        gate.set()
        update = _until(ws, "speaker_update")[-1]
        assert update["updates"] == [{"chunk_id": sent["chunk_id"], "speaker": "Speaker 2"}]


def test_a_handover_inside_a_sent_sentence_arrives_as_a_split(harness, monkeypatch):
    client, backend, speakers, _, conf = harness
    conf["speaker_split_turns"] = True
    labels = iter(["Speaker 1", "Speaker 2"])
    monkeypatch.setattr(speakers, "assign", lambda cid, emb, dur=None, text="": next(labels))
    audio = np.zeros(8000, dtype=np.float32)
    monkeypatch.setattr(
        diarization.turns,
        "split_utterance",
        lambda a, w: [_Span("Right, my point.", audio), _Span("But wait.", audio, overlap=True)],
    )
    backend.script = [[_final("Right, my point. But wait.")]]
    with client.websocket_connect("/ws?session_id=labels-2&take=t2") as ws:
        ws.send_bytes(_PCM)
        sent = _until(ws, "transcript")[-1]
        split = _until(ws, "transcript_split")[-1]
    first = sent["chunk_id"]
    assert split["chunk_id"] == first
    assert split["parts"] == [
        {"chunk_id": first, "text": "Right, my point.", "speaker": "Speaker 1"},
        {"chunk_id": first + 1, "text": "But wait.", "speaker": "Speaker 2", "overlap": True},
    ]


def test_stop_waits_for_every_label(harness):
    client, backend, speakers, gate, _ = harness
    gate.clear()
    speakers.label = "Speaker 2"
    backend.script = [[_final("One.")]]
    with client.websocket_connect("/ws?session_id=labels-3&take=t3") as ws:
        ws.send_bytes(_PCM)
        _until(ws, "transcript")
        ws.send_json({"type": "stop"})
        threading.Timer(0.3, gate.set).start()
        frames = _until(ws, "session_ended")
    kinds = [f["type"] for f in frames]
    assert kinds.index("speaker_update") < kinds.index("session_ended")


def test_the_engine_is_warmed_when_a_recording_connects(harness):
    client, backend, *_ = harness
    with client.websocket_connect("/ws?session_id=labels-4&take=t4") as ws:
        ws.send_json({"type": "ping"})
        _until(ws, "pong")
    assert backend.warmed.wait(2)


def test_a_labelling_error_reaches_the_client_once(harness, monkeypatch):
    client, backend, speakers, _, _ = harness

    def broken_embed(audio):
        raise RuntimeError("Speaker ID model could not load")

    monkeypatch.setattr(diarization, "embed", broken_embed)
    backend.script = [[_final("One.")], [_final("Two.")]]
    with client.websocket_connect("/ws?session_id=labels-5&take=t5") as ws:
        ws.send_bytes(_PCM)
        ws.send_bytes(_PCM)
        ws.send_json({"type": "stop"})
        frames = _until(ws, "session_ended")
    errors = [f for f in frames if f["type"] == "speaker_error"]
    assert errors == [{"type": "speaker_error", "message": "Speaker ID model could not load"}]
    assert [f["speaker"] for f in frames if f["type"] == "transcript"] == ["Speaker 1"] * 2


def test_the_next_take_of_a_session_keeps_its_speakers(harness):
    """Field data: a session recorded in two takes showed the second take's
    first voice as "Speaker 1" again, an unrelated person under a label (and
    a name) the first take gave to somebody else. A stop must keep the
    session's speaker state and its chunk numbering."""
    client, backend, speakers, _, _ = harness
    backend.script = [[_final("One.")]]
    with client.websocket_connect("/ws?session_id=labels-takes&take=a") as ws:
        ws.send_bytes(_PCM)
        first = _until(ws, "transcript")[-1]["chunk_id"]
        ws.send_json({"type": "stop"})
        _until(ws, "session_ended")
    backend.script = [[_final("Two.")]]
    with client.websocket_connect("/ws?session_id=labels-takes&take=b") as ws:
        ws.send_bytes(_PCM)
        second = _until(ws, "transcript")[-1]["chunk_id"]
        ws.send_json({"type": "stop"})
        _until(ws, "session_ended")
    assert speakers.dropped == []
    # The second take's sentence is a new key in the same speaker memory.
    assert second > first
    assert speakers.assigned == [first, second]


def test_the_speaker_count_and_the_used_labels_reach_the_session(harness):
    """Automatic (0) is said too: the session keeps its count between takes,
    so a count that was only sent when above zero could never be undone."""
    client, _, speakers, _, _ = harness
    with client.websocket_connect("/ws?session_id=labels-count&take=a") as ws:
        ws.send_json({"type": "set_speakers", "count": 3, "labels_used": 4})
        ws.send_json({"type": "set_speakers", "count": 0})
        ws.send_json({"type": "ping"})
        _until(ws, "pong")
    assert speakers.expected == [3, None]
    assert speakers.labels_after == [4, None]


def test_a_voice_keeps_its_label_across_takes_and_a_restart(harness, monkeypatch):
    """The real speaker memory behind the socket: the same voice has the same
    label in the next take, and after a restart (the memory is gone) a voice
    is numbered after the labels the client says its transcript shows."""
    from server.diarization import speakers as speakers_mod

    client, backend, _, _, _ = harness
    voices = {1: np.array([1, 0, 0, 0], np.float32), 2: np.array([0, 1, 0, 0], np.float32)}
    monkeypatch.setattr(diarization, "embed", lambda audio: voices[int(audio[0])])
    monkeypatch.setattr(diarization, "get_session", speakers_mod.get_session)
    sid = "labels-real-memory"

    def say(voice: int) -> dict:
        return {"kind": "final", "text": "A whole sentence.", "audio": np.full(48000, voice)}

    def take(name: str, spoken: list[int], labels_used: int) -> list[str]:
        backend.script = [[say(v)] for v in spoken]
        labels: dict[int, str] = {}
        with client.websocket_connect(f"/ws?session_id={sid}&take={name}") as ws:
            ws.send_json({"type": "set_speakers", "count": 0, "labels_used": labels_used})
            for _ in spoken:
                ws.send_bytes(_PCM)
            ws.send_json({"type": "stop"})
            for frame in _until(ws, "session_ended"):
                if frame["type"] == "transcript":
                    labels[frame["chunk_id"]] = frame["speaker"]
                for update in frame.get("updates", []):
                    labels[update["chunk_id"]] = update["speaker"]
        return [labels[k] for k in sorted(labels)]

    try:
        assert take("a", [1, 2], 0) == ["Speaker 1", "Speaker 2"]
        # The second take opens with the second voice: still Speaker 2.
        assert take("b", [2, 1], 2) == ["Speaker 2", "Speaker 1"]
        # The server restarts: its memory and its chunk numbering are gone.
        speakers_mod.drop_session(sid)
        ws_mod._chunk_counters.clear()
        assert take("c", [2, 1], 2) == ["Speaker 3", "Speaker 4"]
    finally:
        speakers_mod.drop_session(sid)

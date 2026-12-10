"""Request snapshots: every model round's assembled request is reconstructable
from disk ("model-visible means logged"), best-effort, with bounded retention.
"""

import gzip
import json
import os
import time

import pytest

from server.chat import request_snapshots as snap


class _Adapter:
    provider = "anthropic"
    model_key = "opus5.0"
    model_id = "us.anthropic.claude-opus-5"

    def describe_request(self):
        return {"system_static": "STATIC", "system_dynamic": "DYN", "caching_on": True}


@pytest.fixture
def snap_root(tmp_path, monkeypatch):
    monkeypatch.setenv("WHISPER_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(snap, "_last_sweep", 0.0)
    return tmp_path


def _record(session="sess-1", round_num=0, tools=None, messages=None, **extra):
    snap.record_request_snapshot(
        session_id=session,
        round_num=round_num,
        adapter=_Adapter(),
        tools=tools if tools is not None else [{"name": "Read", "input_schema": {}}],
        messages=messages if messages is not None else [{"role": "user", "content": "hi"}],
        effort_label="high",
        **extra,
    )


def _only_snapshot(snap_root, session):
    [path] = list((snap_root / "sessions" / session / "requests").iterdir())
    with gzip.open(path, "rt") as f:
        return json.load(f)


def test_snapshot_records_the_ultracode_switch_apart_from_the_level(snap_root):
    """The level no longer says whether the round was built with the workflow
    tools and directive, so the snapshot says it on its own."""
    _record(session="sess-on", ultracode=True)
    _record(session="sess-off")
    on, off = _only_snapshot(snap_root, "sess-on"), _only_snapshot(snap_root, "sess-off")
    assert on["ultracode"] is True and off["ultracode"] is False
    assert on["effort_label"] == off["effort_label"] == "high"


def test_snapshot_roundtrips_the_full_request(snap_root):
    _record()
    sdir = snap_root / "sessions" / "sess-1" / "requests"
    files = list(sdir.iterdir())
    assert len(files) == 1
    with gzip.open(files[0], "rt") as f:
        data = json.load(f)
    assert data["round"] == 0
    assert data["model_key"] == "opus5.0"
    assert data["tool_names"] == ["Read"]
    assert data["tools"][0]["input_schema"] == {}
    assert data["messages"] == [{"role": "user", "content": "hi"}]
    assert data["request_env"]["system_static"] == "STATIC"
    assert data["effort_label"] == "high"


def test_snapshot_never_raises(snap_root, monkeypatch):
    """A snapshot failure must never cost the turn — the write is best-effort."""

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(snap.os, "makedirs", boom)
    _record()  # must not raise


def test_bad_session_id_is_refused(snap_root):
    _record(session="../evil")
    assert not (snap_root / "sessions").exists()


def test_retention_prunes_old_snapshots(snap_root):
    _record(round_num=0)
    sdir = snap_root / "sessions" / "sess-1" / "requests"
    old = next(iter(sdir.iterdir()))
    stale = time.time() - (snap.RETENTION_DAYS + 1) * 86400
    os.utime(old, (stale, stale))
    _record(round_num=1)
    names = [p.name for p in sdir.iterdir()]
    assert old.name not in names
    assert any("-r1" in n for n in names)


def test_a_write_also_drops_the_expired_snapshots_of_other_sessions(snap_root, monkeypatch):
    # A session that ended never writes again, so only another session's
    # write can drop its snapshots: months of them stayed on disk.
    _record(session="ended", round_num=0)
    _record(session="recent", round_num=0)
    root = snap_root / "sessions"
    stale = time.time() - (snap.RETENTION_DAYS + 1) * 86400
    for old in (root / "ended" / "requests").iterdir():
        os.utime(old, (stale, stale))
    monkeypatch.setattr(snap, "_last_sweep", 0.0)
    _record(session="live", round_num=0)
    assert not (root / "ended" / "requests").exists()
    assert len(list((root / "recent" / "requests").iterdir())) == 1
    assert len(list((root / "live" / "requests").iterdir())) == 1


def test_the_sweep_of_other_sessions_runs_once_per_interval(snap_root):
    _record(session="ended", round_num=0)
    root = snap_root / "sessions"
    stale = time.time() - (snap.RETENTION_DAYS + 1) * 86400
    for old in (root / "ended" / "requests").iterdir():
        os.utime(old, (stale, stale))
    # The write above swept a moment ago, so this one does not sweep again.
    _record(session="live", round_num=0)
    assert (root / "ended" / "requests").exists()


def test_per_session_cap_keeps_newest(snap_root, monkeypatch):
    monkeypatch.setattr(snap, "MAX_PER_SESSION", 3)
    for i in range(5):
        _record(round_num=i)
    sdir = snap_root / "sessions" / "sess-1" / "requests"
    assert len(list(sdir.iterdir())) <= 3


def test_oversized_messages_are_replaced_not_dropped(snap_root, monkeypatch):
    monkeypatch.setattr(snap, "MAX_SNAPSHOT_BYTES", 1000)
    _record(messages=[{"role": "user", "content": "x" * 5000}])
    sdir = snap_root / "sessions" / "sess-1" / "requests"
    with gzip.open(next(iter(sdir.iterdir())), "rt") as f:
        data = json.load(f)
    assert isinstance(data["messages"], str) and "omitted" in data["messages"]
    # The envelope survives even when the messages were too big to keep.
    assert data["tool_names"] == ["Read"]


def test_listing_and_read_back_endpoints(snap_root):
    import asyncio

    _record(round_num=0)
    _record(round_num=1)
    listing = asyncio.run(snap.list_request_snapshots("sess-1"))
    assert len(listing["snapshots"]) == 2
    newest = listing["snapshots"][0]["name"]
    body = asyncio.run(snap.read_request_snapshot("sess-1", newest))
    assert body["session_id"] == "sess-1"

    missing = asyncio.run(snap.read_request_snapshot("sess-1", "nope.json.gz"))
    assert missing.status_code == 404
    traversal = asyncio.run(snap.read_request_snapshot("sess-1", "../../etc/passwd"))
    assert traversal.status_code == 404


def _read_all(sdir):
    out = []
    for p in sorted(sdir.iterdir()):
        with gzip.open(p, "rt") as f:
            out.append(json.load(f))
    return sorted(out, key=lambda s: s["ts"])


def test_local_snapshots_hold_the_exact_bodies_posted_including_the_retry(snap_root, monkeypatch):
    """The local adapter reshapes the request (OpenAI chat messages, roles
    merged, an empty assistant row dropped) and may retry within a round. The
    snapshots must hold what llama-server received on each request."""
    import asyncio

    import server.local.server_stream as SS
    from server.chat.engine.local import LocalAdapter
    from server.chat.engine.policy import LOCAL_POLICY
    from server.chat.engine.runner import TurnContext, run_turn

    posted: list[dict] = []
    replies = iter([[], [("text", "recovered")]])  # empty completion, then an answer

    async def fake_stream(base_url, payload):
        posted.append(payload)
        for piece in next(replies):
            yield piece
        yield ("done", {"calls": [], "finish_reason": "stop", "usage": {}})

    monkeypatch.setattr(SS, "_stream_round", fake_stream)
    history = [
        {"role": "user", "content": "hey!"},
        {"role": "assistant", "content": ""},
        {"role": "user", "content": "second"},
    ]
    ctx = TurnContext(
        cost_source="chat",
        session_id="snap-local",
        model_key="local_gemma",
        model_id="local_gemma",
        messages=list(history),
        adapter=LocalAdapter(
            model_key="local_gemma",
            base_url="http://x",
            system_prompt="sys",
            thinking_level="max",
            tools_enabled=False,
        ),
        policy=LOCAL_POLICY,
        loop=None,
        executor=None,
        tool_exec_model_id="",
    )

    async def go():
        return [c async for c in run_turn(ctx)]

    asyncio.run(go())
    snaps = _read_all(snap_root / "sessions" / "snap-local" / "requests")
    assert len(posted) == 2
    assert [s["attempt"] for s in snaps] == [0, 1]
    assert [s["wire_request"] for s in snaps] == posted
    # The canonical history still rides along, so the reshaping is visible.
    assert {"role": "assistant", "content": ""} in snaps[0]["messages"]
    assert all(m["role"] != "assistant" for m in snaps[0]["wire_request"]["messages"])


def test_a_wire_body_that_cannot_be_built_is_recorded_as_the_finding(snap_root):
    def boom():
        raise TypeError("can only join str")

    snap.record_request_snapshot(
        session_id="sess-1", round_num=0, adapter=_Adapter(), tools=[], messages=[], wire=boom
    )
    (data,) = _read_all(snap_root / "sessions" / "sess-1" / "requests")
    assert "can only join str" in data["wire_request"]["error"]


def test_oversized_wire_messages_are_replaced_like_the_canonical_ones(snap_root, monkeypatch):
    monkeypatch.setattr(snap, "MAX_SNAPSHOT_BYTES", 1000)
    snap.record_request_snapshot(
        session_id="sess-1",
        round_num=0,
        adapter=_Adapter(),
        tools=[],
        messages=[{"role": "user", "content": "x" * 5000}],
        wire={"model": "m", "messages": [{"role": "user", "content": "x" * 5000}]},
    )
    (data,) = _read_all(snap_root / "sessions" / "sess-1" / "requests")
    assert data["wire_request"]["model"] == "m"
    assert "omitted" in data["wire_request"]["messages"]

"""Compaction: one summary under pressure, and a durable start/end bracket
around every run with boot-time orphan detection."""

import asyncio
import json

import pytest

from server.chat import compaction, compaction_log


@pytest.fixture
def log_root(tmp_path, monkeypatch):
    monkeypatch.setattr(compaction_log, "data_root", lambda: str(tmp_path))
    return tmp_path


def _messages(n=12, result_chars=4000):
    """A history whose bulk is old tool results."""
    msgs = []
    for i in range(n):
        msgs.append(
            {
                "role": "assistant",
                "content": [{"type": "tool_use", "id": f"t{i}", "name": "x", "input": {}}],
            }
        )
        msgs.append(
            {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": f"t{i}", "content": "y" * result_chars}
                ],
            }
        )
    return msgs


def _read_log(log_root, session="s1"):
    path = log_root / "compactions" / f"{session}.jsonl"
    return [json.loads(ln) for ln in path.read_text().splitlines() if ln.strip()]


def test_pressure_is_resolved_by_one_summary_and_never_by_shortening_results(log_root, monkeypatch):
    """Old tool results are not shortened to make room: the history is
    replaced by a summary, and the kept tail is the caller's own messages."""
    monkeypatch.setattr(compaction, "thresholds_for", lambda *_a, **_k: (60_000, 80_000))
    monkeypatch.setattr(compaction, "_summary_model_key", lambda key: key)
    calls = []

    def summary(*a, **k):
        calls.append(1)
        return "note"

    monkeypatch.setattr("server.infrastructure.oneshot.one_shot", summary)
    monkeypatch.setattr("server.local.runtime.is_local_model", lambda _k: False)
    msgs = _messages(result_chars=10_000)
    # A clean user boundary before the recent tail is required.
    msgs.insert(16, {"role": "user", "content": "continue"})
    assert compaction.estimate_message_size(msgs) > 60_000

    out = asyncio.run(
        compaction.compact_messages_with_claude(msgs, "model-id", session_id="s1", model_key="k")
    )
    assert len(calls) == 1
    assert out[1:] == msgs[16:]
    records = _read_log(log_root)
    assert records[0]["event"] == "start"
    assert records[-1] == {**records[-1], "event": "end", "outcome": "summary"}


def test_overflow_trigger_always_goes_to_the_summary(log_root, monkeypatch):
    """A provider-reported overflow outranks the char estimate: the summary
    is attempted, and its failure is an error."""
    monkeypatch.setattr(compaction, "thresholds_for", lambda *_a, **_k: (10_000_000, 12_000_000))
    msgs = _messages()

    with pytest.raises(compaction.CompactionError):
        asyncio.run(
            compaction.compact_messages_with_claude(
                msgs, "model-id", session_id="s1", model_key="k", trigger="context-overflow"
            )
        )
    records = _read_log(log_root)
    assert records[-1]["outcome"] == "error"


def test_bracket_closes_with_error_outcome_when_a_strategy_raises(log_root, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("summarizer exploded")

    monkeypatch.setattr(compaction, "_compact_strategies", boom)
    with pytest.raises(RuntimeError):
        asyncio.run(
            compaction.compact_messages_with_claude(
                _messages(), "model-id", session_id="s1", model_key="k"
            )
        )
    records = _read_log(log_root)
    assert records[0]["event"] == "start"
    assert records[-1]["event"] == "end"
    assert records[-1]["outcome"] == "error"


def test_orphaned_bracket_is_reconciled_at_boot(log_root):
    compaction_log.record_start("crashed-sess", trigger="pressure", before_chars=100)
    assert compaction_log.reconcile_orphans() == 1
    records = _read_log(log_root, "crashed-sess")
    assert [r["event"] for r in records] == ["start", "end"]
    assert records[-1]["outcome"] == "orphaned"
    # A clean log is not touched on the next boot.
    assert compaction_log.reconcile_orphans() == 0


def test_log_is_trimmed_to_the_record_cap(log_root, monkeypatch):
    monkeypatch.setattr(compaction_log, "MAX_RECORDS", 10)
    for i in range(20):
        compaction_log.record_end("s1", outcome="summary", after_chars=i)
    assert len(_read_log(log_root)) <= 10


def test_bad_session_id_never_writes(log_root):
    compaction_log.record_start("../evil", trigger="pressure", before_chars=1)
    assert not (log_root / "compactions").exists()

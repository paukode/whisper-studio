"""The hybrid `backends` map accepts a specific on-device model key for
summary_llm, not just the haiku/local sentinels."""

import pytest

import server.local.registry as reg
import server.local.runtime as rt


def _fake_registry(monkeypatch):
    monkeypatch.setattr(reg, "local_models", lambda: {"local_qwen35_9b": {"label": "Qwen"}})


def test_resolve_map_engine_passes_local_model_keys(monkeypatch):
    from server.infrastructure.oneshot import resolve_map_engine

    _fake_registry(monkeypatch)
    cfg = {"model_mode": "hybrid", "backends": {"summary_llm": "local_qwen35_9b"}}
    assert resolve_map_engine(cfg) == "local_qwen35_9b"
    # An unknown value is refused, never sent to the cloud writer instead.
    cfg["backends"]["summary_llm"] = "bogus"
    with pytest.raises(RuntimeError, match="bogus"):
        resolve_map_engine(cfg)
    # The sentinels are untouched.
    cfg["backends"]["summary_llm"] = "local"
    assert resolve_map_engine(cfg) == "local"


def test_one_shot_runs_on_the_picked_local_model(monkeypatch):
    """An explicit model key wins over the resident-following 'local' alias."""
    from server.infrastructure import oneshot

    _fake_registry(monkeypatch)
    monkeypatch.setattr(rt, "is_local_model", lambda key: key == "local_qwen35_9b")
    monkeypatch.setattr(rt, "is_downloaded", lambda key: True)
    seen = {}

    def fake_complete(key, system, user, max_tokens=1500):
        seen["key"] = key
        return "condensed"

    monkeypatch.setattr(oneshot, "_local_one_shot", fake_complete)
    out = oneshot.one_shot(
        system="s",
        user="u",
        engine="local_qwen35_9b",
        local_model_key="local_gemma",
        max_tokens=200,
        source="condensation",
    )
    assert out == "condensed"
    assert seen["key"] == "local_qwen35_9b"  # not the caller's local_model_key

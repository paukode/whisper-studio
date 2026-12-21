"""A one-shot call never runs on a model that needs Bedrock data retention.

The gate reads the requires_data_retention flag of the catalog entry, not the
model's name, so every flagged model (Fable 5.2, Opus 5.6) is refused and every
other Claude model is accepted."""

import json
import os

import server.infrastructure.data_retention as dr
from server.infrastructure.config import _normalize_chat_models
from server.infrastructure.oneshot import _is_claude_id
from server.infrastructure.paths import repo_root


def _shipped_catalog() -> dict:
    with open(os.path.join(repo_root(), "config.example.json")) as f:
        return json.load(f)["chat_models"]


def _use_catalog(monkeypatch, chat_models: dict) -> None:
    ids, meta = _normalize_chat_models(chat_models)
    monkeypatch.setattr(dr, "load_config", lambda: {"chat_models": ids, "chat_model_meta": meta})


def test_flagged_models_are_refused_and_other_claude_models_run(monkeypatch):
    catalog = _shipped_catalog()
    _use_catalog(monkeypatch, catalog)
    claude = {k: v for k, v in catalog.items() if "anthropic." in v["id"]}
    flagged = {k for k, v in claude.items() if v.get("requires_data_retention")}
    assert flagged, "the shipped catalog has no retention-gated Claude model"
    for key, entry in claude.items():
        assert _is_claude_id(entry["id"]) is (key not in flagged), key


def test_gate_follows_the_flag_not_the_name(monkeypatch):
    catalog = {
        "gated": {"id": "global.anthropic.claude-opus-9-9", "requires_data_retention": True},
        "open": {"id": "global.anthropic.claude-fable-9-9"},
    }
    _use_catalog(monkeypatch, catalog)
    assert _is_claude_id(catalog["gated"]["id"]) is False
    assert _is_claude_id(catalog["open"]["id"]) is True

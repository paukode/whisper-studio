"""The model an agent runs on.

An Agent call has no model argument: every agent runs on the chat's model.
A workflow agent() can still name a model key, resolved through the
validated-never-silent path (server/agents/model_resolve.py): a known cloud
key switches the child's model, an unknown or on-device key falls back to the
session model with a warning, and the ledger prices the model that ran.
"""

import asyncio
import json


def _cfg(models=None):
    return {
        "chat_models": models
        if models is not None
        else {
            "haiku": "global.anthropic.claude-haiku-4-5",
            "sonnet": "global.anthropic.claude-sonnet-5",
        }
    }


# ── shared resolver ──────────────────────────────────────────────────────────


def test_resolver_known_key_switches_model(monkeypatch):
    from server.agents.model_resolve import resolve_model_override

    monkeypatch.setattr("server.infrastructure.config.load_config", lambda *a, **k: _cfg())
    model_id, key, warning = resolve_model_override("haiku", "session-model-id")
    assert model_id == "global.anthropic.claude-haiku-4-5"
    assert key == "haiku"
    assert warning == ""


def test_resolver_no_key_inherits_default(monkeypatch):
    from server.agents.model_resolve import resolve_model_override

    monkeypatch.setattr("server.infrastructure.config.load_config", lambda *a, **k: _cfg())
    model_id, key, warning = resolve_model_override(None, "session-model-id")
    assert model_id == "session-model-id"
    assert key == "" and warning == ""


def test_resolver_unknown_key_falls_back_with_warning(monkeypatch):
    from server.agents.model_resolve import resolve_model_override

    monkeypatch.setattr("server.infrastructure.config.load_config", lambda *a, **k: _cfg())
    model_id, key, warning = resolve_model_override("nope", "session-model-id")
    assert model_id == "session-model-id"
    assert key == ""  # ledger must not price under the invalid name
    assert "unknown model" in warning


def test_resolver_local_key_is_refused(monkeypatch):
    from server.agents.model_resolve import resolve_model_override

    monkeypatch.setattr(
        "server.infrastructure.config.load_config",
        lambda *a, **k: _cfg({"local_gemma": "local:gemma-4-12b"}),
    )
    # Chat-only, per the live registry gate the resolver consults. Pinned, so
    # the refusal is asserted on every machine rather than only on one with no
    # tool-capable local model downloaded.
    monkeypatch.setattr("server.local.runtime.supports_tools", lambda key: False)
    model_id, key, warning = resolve_model_override("local_gemma", "session-model-id")
    assert model_id == "session-model-id"
    assert key == ""
    assert "on-device" in warning


def test_resolver_tool_capable_local_key_is_honoured(monkeypatch):
    from server.agents.model_resolve import resolve_model_override

    monkeypatch.setattr(
        "server.infrastructure.config.load_config",
        lambda *a, **k: _cfg({"local_gemma": "local:gemma-4-12b"}),
    )
    monkeypatch.setattr("server.local.runtime.supports_tools", lambda key: True)
    model_id, key, warning = resolve_model_override("local_gemma", "session-model-id")
    assert model_id == "local:gemma-4-12b"
    assert key == "local_gemma"
    assert warning == ""


# ── an Agent call runs on the chat's model ──────────────────────────────────


def _spawn(monkeypatch, tool_input, models=None):
    from server.agent_tools import spawn
    from server.agents.runtime import AgentResult

    seen = {}

    async def fake_run_agent(task, **kwargs):
        seen.update(kwargs)
        return AgentResult(agent_id="a1", agent_type="general", output="done")

    monkeypatch.setattr("server.agents.runtime.run_agent", fake_run_agent)
    monkeypatch.setattr("server.infrastructure.config.load_config", lambda *a, **k: _cfg(models))
    out = asyncio.run(
        spawn.execute_spawn_agent(tool_input, session_id="", model_id="session-model-id")
    )
    return seen, json.loads(out)


def test_an_agent_call_runs_on_the_chat_model(monkeypatch):
    seen, payload = _spawn(monkeypatch, {"report": "what you found", "task": "t"})
    assert seen["model_id_override"] == "session-model-id"
    assert "model_key" not in payload
    assert "model_warning" not in payload


def test_a_model_key_in_an_agent_call_changes_nothing(monkeypatch):
    """The schema has no model property; a key a model sends anyway is not
    read, so the agent still runs on the chat's model."""
    seen, payload = _spawn(monkeypatch, {"report": "what you found", "task": "t", "model": "haiku"})
    assert seen["model_id_override"] == "session-model-id"
    assert "model_key" not in payload
    assert "model_warning" not in payload

"""The session's effort level must survive every hop.

One requirement, checked in the places it used to break: a turn's effort is the
same effort its subagents, its nested agents, its workflows and every agent
inside those workflows run at, clamped per model where a model cannot honour
it, never silently dropped. Plus the capability half: the ladder holds real
rungs only, and whether a model can orchestrate (the Ultracode switch) is a
separate answer, ``can_orchestrate``, that never adds a rung and never changes
a wire value.
"""

from __future__ import annotations

import asyncio
import os
import shutil

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

NODE = shutil.which("node") or ""
HARNESS_OK = os.path.exists(NODE) and os.path.exists(
    os.path.join(
        os.path.dirname(os.path.dirname(__file__)), "server", "workflows", "harness", "harness.mjs"
    )
)

_NOOP = "export const meta = { name: 'noop', description: 'no agents', phases: ['a'] }\nphase('a')\nreturn { ok: 1 }\n"

# A standard-ladder model whose entry declares orchestration support.
_SONNET5 = {
    "id": "global.anthropic.claude-sonnet-5",
    "label": "Sonnet 5",
    "supports_ultracode": True,
}
_OPUS5 = {"id": "global.anthropic.claude-opus-5", "label": "Opus 5", "effort_tier": "full"}
_HAIKU = {"id": "global.anthropic.claude-haiku-4-5", "label": "Haiku", "effort_tier": "none"}


# ── capability: orchestration is a switch, never a rung or a wire value ──────


def test_no_ladder_and_no_wire_map_knows_ultracode_as_a_level():
    from server.infrastructure.effort import (
        _LABEL_TO_API,
        EFFORT_ORDER,
        EFFORT_TIERS,
        known_effort_label,
        normalize_effort,
    )
    from server.openai_bedrock.runtime import _EFFORT_MAP

    assert "ultracode" not in EFFORT_ORDER
    assert all("ultracode" not in ladder for ladder in EFFORT_TIERS.values())
    assert "ultracode" not in _LABEL_TO_API and "ultracode" not in _EFFORT_MAP
    # No alias either: it is an unknown name like any other.
    assert known_effort_label("ultracode") is None
    assert normalize_effort("ultracode") == normalize_effort("banana")


def test_orchestration_support_never_changes_the_ladder():
    """A model's ladder is the same list with the capability on or off, and
    holds real rungs only: each one has a wire value."""
    from server.infrastructure.effort import (
        _LABEL_TO_API,
        can_orchestrate,
        effort_levels_for,
        effort_tier_for,
    )

    on = {**_SONNET5, "supports_ultracode": True}
    off = {**_SONNET5, "supports_ultracode": False}
    assert effort_levels_for(on, "sonnet5") == effort_levels_for(off, "sonnet5")
    assert set(effort_levels_for(on, "sonnet5")) <= set(_LABEL_TO_API)
    # The capability is its own answer, and a standard-ladder model can have it
    # without gaining a rung it does not have.
    assert can_orchestrate(on, "sonnet5") and not can_orchestrate(off, "sonnet5")
    assert effort_tier_for(on, "sonnet5") == "standard"
    assert "extra" not in effort_levels_for(on, "sonnet5")


def test_pre_5_models_and_haiku_cannot_orchestrate():
    from server.infrastructure.effort import can_orchestrate, effort_levels_for

    assert not can_orchestrate({"id": "global.anthropic.claude-sonnet-4-5"}, "sonnet")
    assert not can_orchestrate({"id": "global.anthropic.claude-opus-4-7"}, "opus4.7")
    assert effort_levels_for(_HAIKU, "haiku") == []
    assert not can_orchestrate(_HAIKU, "haiku")
    # The models that can: the full ladder and the GPT ladder, by inference.
    assert can_orchestrate(_OPUS5, "opus5.0")
    assert can_orchestrate({"effort_tier": "openai6"}, "gpt6.2-astra")


def test_explicit_config_flag_wins_both_ways():
    from server.infrastructure.effort import can_orchestrate, supports_ultracode

    assert not supports_ultracode({**_OPUS5, "supports_ultracode": False}, "opus5.0")
    assert not can_orchestrate({**_OPUS5, "supports_ultracode": False}, "opus5.0")
    assert supports_ultracode({"id": "x", "supports_ultracode": True}, "sonnet")
    assert can_orchestrate({"id": "x", "supports_ultracode": True}, "sonnet")


def test_no_ladder_and_on_device_entries_cannot_orchestrate_even_when_flagged(monkeypatch):
    """The three conditions of can_orchestrate. An explicit supports_ultracode
    on a model with no ladder, or on an on-device model, changes nothing: the
    entry's own statement stays true while the switch has no effect."""
    from server.infrastructure.effort import can_orchestrate, supports_ultracode

    no_ladder = {**_HAIKU, "supports_ultracode": True}
    assert supports_ultracode(no_ladder, "haiku") is True
    assert can_orchestrate(no_ladder, "haiku") is False

    # An on-device model that thinks (a non-empty ladder of its own).
    monkeypatch.setattr(
        "server.local.thinking.levels_for", lambda key: ["none", "low", "medium", "high", "max"]
    )
    local = {"id": "local/x.gguf", "is_local": True, "supports_ultracode": True}
    assert supports_ultracode(local, "local_x") is True
    assert can_orchestrate(local, "local_x") is False
    # The same entry as a cloud model would orchestrate: is_local alone decides.
    assert can_orchestrate({**local, "is_local": False, "effort_tier": "full"}, "local_x") is True


def test_resolve_effort_clamps_per_model_and_keeps_none_for_effortless():
    from server.infrastructure.effort import DEFAULT_EFFORT, resolve_effort

    assert resolve_effort(_SONNET5, "sonnet5", "max") == "max"
    # A rung the model's ladder lacks drops to the nearest one it does have.
    assert resolve_effort(_SONNET5, "sonnet5", "extra") == "high"
    assert resolve_effort({"effort_tier": "full"}, "opus5.0", "extra") == "extra"
    # Haiku has no effort at all: the ONLY legitimate None.
    assert resolve_effort(_HAIKU, "haiku", "max") is None
    # An omitted level is not a decision: fall back to the default, not to None.
    assert resolve_effort(_SONNET5, "sonnet5", None) == DEFAULT_EFFORT
    # A name that is not a level is not a decision either.
    assert resolve_effort(_SONNET5, "sonnet5", "ultracode") == DEFAULT_EFFORT


def test_anthropic_body_sends_each_rung_of_the_ladder_as_its_own_wire_value(monkeypatch):
    """End of the wire: every label of a model's ladder goes out as that
    label's own value. No label is replaced by the model's top rung."""
    from server.chat.engine import anthropic as A
    from server.infrastructure.effort import _LABEL_TO_API, effort_levels_for

    monkeypatch.setattr(A, "_get_bedrock_client", lambda: object())
    monkeypatch.setattr(
        "server.infrastructure.config.load_config",
        lambda *a, **k: {"chat_model_meta": {"sonnet5": _SONNET5, "opus5.0": _OPUS5}},
    )
    sent = {}
    for key, meta in (("sonnet5", _SONNET5), ("opus5.0", _OPUS5)):
        for level in effort_levels_for(meta, key):
            adapter = A.AnthropicAdapter(
                model_key=key,
                model_id=meta["id"],
                system_prompt="s",
                system_static="",
                system_dynamic="",
                caching_on=False,
                cache_ttl="5m",
                effort_label=level,
            )
            body = adapter._build_body([{"role": "user", "content": "hi"}], None, 0, 1, True)
            assert body["thinking"] == {"type": "adaptive", "display": "summarized"}
            assert body["output_config"] == {"effort": _LABEL_TO_API[level]}
            sent[(key, level)] = body["output_config"]["effort"]
    # Different rungs stay different on the wire.
    assert sent[("opus5.0", "extra")] != sent[("opus5.0", "max")]
    assert sent[("sonnet5", "low")] != sent[("sonnet5", "max")]


def test_thinking_asks_for_a_visible_summary(monkeypatch):
    """A thinking turn has to ask for the summary or it gets an empty one.

    ``display`` defaults to "omitted" on every current model, and an omitted
    display still streams a thinking block — carrying an empty string. The UI
    opens a "Thinking…" block on content_block_start and then has nothing to
    put in it, so the model looks like it is thinking silently forever. Verified
    live against Bedrock: Opus 5 and Sonnet 5 return 0 thinking characters
    without this field and a real summary with it.
    """
    from server.chat.engine import anthropic as A

    monkeypatch.setattr(A, "_get_bedrock_client", lambda: object())
    monkeypatch.setattr(
        "server.infrastructure.config.load_config",
        lambda *a, **k: {"chat_model_meta": {"opus5.0": _OPUS5}},
    )

    def _body(effort_label):
        adapter = A.AnthropicAdapter(
            model_key="opus5.0",
            model_id=_OPUS5["id"],
            system_prompt="s",
            system_static="",
            system_dynamic="",
            caching_on=False,
            cache_ttl="5m",
            effort_label=effort_label,
        )
        return adapter._build_body([{"role": "user", "content": "hi"}], None, 0, 1, True)

    assert _body("high")["thinking"]["display"] == "summarized"
    # Haiku's None still means no thinking block at all — not a silent one.
    assert "thinking" not in _body(None)


# ── propagation: the workflow launch paths agree ─────────────────────────────


def test_preview_card_carries_the_turns_effort():
    """The approval card is the only channel back to the launch route, so the
    effort has to ride it — otherwise approving a run reasons differently from
    letting it auto-launch."""
    from server.workflows.tools import _preview

    _, side = _preview(
        "src",
        {"name": "d", "phases": ["x"]},
        600000,
        name=None,
        args=None,
        model_id="m",
        effort_label="low",
    )
    preview = side[0]["workflow_preview"]
    assert preview["effort_label"] == "low"
    # The card carries a thinking level only. The launch route starts a run
    # at that level whatever the Ultracode switch says, so no switch rides it.
    assert "ultracode" not in preview


@pytest.mark.skipif(not HARNESS_OK, reason="node/harness missing")
class TestWorkflowLaunchEffort:
    @pytest.fixture(autouse=True)
    def _isolate(self, tmp_path, monkeypatch):
        monkeypatch.setenv("WHISPER_DATA_DIR", str(tmp_path / "data"))
        os.makedirs(tmp_path / "data", exist_ok=True)
        from server.infrastructure import sessions

        storage = tmp_path / "storage"
        os.makedirs(storage, exist_ok=True)
        monkeypatch.setattr(sessions, "STORAGE_DIR", str(storage))
        monkeypatch.setattr(sessions, "DB_PATH", str(storage / "sessions.db"))
        from server.security import permissions as P

        monkeypatch.setattr(P, "PERMISSIONS_PATH", str(tmp_path / "permissions.json"))
        from server.tasks import registry

        monkeypatch.setattr(registry, "STORAGE_DIR", str(storage))
        monkeypatch.setattr(registry, "DB_PATH", str(storage / "sessions.db"))
        from server.workflows import launch_policy, manager

        manager._live.clear()
        manager._task_ids.clear()
        # Launch-route tests in this class grant their script for the session;
        # the untrusted-by-name 403 test uses the same script bytes and must
        # start ungranted.
        launch_policy._session_grants.clear()
        yield
        manager._live.clear()
        manager._task_ids.clear()
        # A grant left behind auto-approves the next file's launch of the
        # same script in session "s1".
        launch_policy._session_grants.clear()

    def _client(self):
        from server.workflows.routes import router

        app = FastAPI()
        app.include_router(router)
        return TestClient(app)

    def test_approved_launch_records_the_effort_it_was_given(self, monkeypatch):
        monkeypatch.setattr("server.chat.infra._get_chat_model_meta", lambda: {"sonnet5": _SONNET5})
        monkeypatch.setattr(
            "server.chat.infra._get_chat_models", lambda: {"sonnet5": _SONNET5["id"]}
        )
        c = self._client()
        r = c.post(
            "/api/workflows/runs",
            json={
                "script": _NOOP,
                "session_id": "s1",
                "model_key": "sonnet5",
                "effort_label": "low",
            },
        )
        assert r.status_code == 200
        from server.workflows import manager

        run = manager.get_run(r.json()["run_id"])
        # The level the card carried, not the model's top rung.
        assert run["effort_label"] == "low"
        assert run["model_key"] == "sonnet5"

    @pytest.mark.parametrize("label", ["ultracode", "banana", "turbo"])
    def test_launch_refuses_a_label_that_is_not_a_thinking_level(self, monkeypatch, label):
        """A label the app does not know is refused with a reason. It used to
        be coerced to the default level, so the run started at medium without
        a word. "ultracode" is such a label now: a preview card stored before
        it became a switch still posts it."""
        monkeypatch.setattr("server.chat.infra._get_chat_model_meta", lambda: {"sonnet5": _SONNET5})
        monkeypatch.setattr(
            "server.chat.infra._get_chat_models", lambda: {"sonnet5": _SONNET5["id"]}
        )
        from server.workflows import manager

        started = []
        monkeypatch.setattr(manager, "start_run", lambda *a, **k: started.append(k) or "run-x")
        c = self._client()
        r = c.post(
            "/api/workflows/runs",
            json={
                "script": _NOOP,
                "session_id": "s1",
                "model_key": "sonnet5",
                "effort_label": label,
            },
        )
        assert r.status_code == 400
        assert label in r.json()["error"] and "thinking level" in r.json()["error"]
        assert started == []
        # A known raw alias is a level: it launches, as its app label.
        ok = c.post(
            "/api/workflows/runs",
            json={
                "script": _NOOP,
                "session_id": "s1",
                "model_key": "sonnet5",
                "effort_label": "xhigh",
            },
        )
        assert ok.status_code == 200 and len(started) == 1

    def test_launch_without_an_effort_falls_back_to_configured_not_none(self, monkeypatch):
        """An omitted effort is a gap in the caller, not a request for no
        reasoning — the run must still get a real level."""
        monkeypatch.setattr("server.chat.infra._get_chat_model_meta", lambda: {"sonnet5": _SONNET5})
        c = self._client()
        r = c.post("/api/workflows/runs", json={"script": _NOOP, "session_id": "s1"})
        assert r.status_code == 200
        from server.workflows import manager

        assert manager.get_run(r.json()["run_id"])["effort_label"] is not None

    def test_launch_clamps_an_effort_the_model_cannot_honour(self, monkeypatch):
        monkeypatch.setattr(
            "server.chat.infra._get_chat_model_meta",
            lambda: {"old": {"id": "global.anthropic.claude-sonnet-4-5"}},
        )
        monkeypatch.setattr(
            "server.chat.infra._get_chat_models",
            lambda: {"old": "global.anthropic.claude-sonnet-4-5"},
        )
        c = self._client()
        r = c.post(
            "/api/workflows/runs",
            json={
                "script": _NOOP,
                "session_id": "s1",
                "model_key": "old",
                "effort_label": "extra",
            },
        )
        from server.workflows import manager

        # Sonnet 4.5 has no extra rung: the nearest lower one it has.
        assert manager.get_run(r.json()["run_id"])["effort_label"] == "high"

    def test_untrusted_saved_workflow_cannot_launch_by_name(self):
        """The REST route is what /workflow <name> calls; gating trust only in
        the model-facing tool left this path able to skip approval entirely."""
        from server.workflows import store

        store.save_script("untrusted-flow", _NOOP, {"name": "untrusted-flow"}, trusted=False)
        c = self._client()
        r = c.post("/api/workflows/runs", json={"name": "untrusted-flow", "session_id": "s1"})
        assert r.status_code == 403
        assert r.json()["preview_required"] is True

        store.approve_script("untrusted-flow")
        ok = c.post("/api/workflows/runs", json={"name": "untrusted-flow", "session_id": "s1"})
        assert ok.status_code == 200


# ── propagation: workflow child agents ───────────────────────────────────────


def test_workflow_agent_inherits_the_runs_effort():
    from server.workflows.agent_adapter import _agent_effort

    # Every level of the run reaches its agents as it is, the low ones too:
    # with Ultracode on at "low", workflow agents think at "low".
    for level in ("low", "medium", "high", "extra", "max"):
        assert _agent_effort({}, level) == level
        assert _agent_effort({"label": "x"}, level) == level


def test_workflow_agent_effort_speaks_one_vocabulary():
    """The script contract documents Claude Code's raw names; the app speaks
    labels. "xhigh" used to fall through every map and land on high at Anthropic
    but medium at OpenAI — the same word, two depths."""
    from server.workflows.agent_adapter import _agent_effort

    assert _agent_effort({"effort": "xhigh"}, "high") == "extra"
    assert _agent_effort({"effort": "extra"}, "high") == "extra"
    assert _agent_effort({"effort": "LOW"}, "high") == "low"


def test_workflow_agent_effort_inherits_rather_than_inventing():
    from server.workflows.agent_adapter import _agent_effort

    # A typo must not become "high": inherit the run's level instead.
    assert _agent_effort({"effort": "banana"}, "low") == "low"
    assert _agent_effort({"effort": ""}, "low") == "low"
    # A saved script that asks for "ultracode" asks for no level at all: it is
    # an unknown name like the typo above, whatever the run's level is.
    for run_level in ("low", "max"):
        assert _agent_effort({"effort": "ultracode"}, run_level) == run_level


def test_run_agent_reclamps_an_inherited_effort_to_the_child_model(monkeypatch):
    """An Opus parent at "extra" handing work to a Sonnet 4.5 child must not
    forward a rung that model does not offer."""
    from server.infrastructure.effort import effort_levels_for, resolve_effort

    child = {"id": "global.anthropic.claude-sonnet-4-5"}
    assert resolve_effort(child, "sonnet", "extra") == "high"
    # ...and a full-ladder child keeps it.
    assert resolve_effort(_OPUS5, "opus5.0", "extra") == "extra"
    # Whatever the parent's level, the child gets a rung of its own ladder.
    for level in ("low", "medium", "high", "extra", "max"):
        assert resolve_effort(child, "sonnet", level) in effort_levels_for(child, "sonnet")


# ── propagation: unattended entry points ─────────────────────────────────────


def test_unattended_runs_resolve_the_configured_effort(monkeypatch):
    """cron and headless have no composer to read, but "no session" is not "no
    effort": passing None sent no thinking block at all."""
    from server.chat import infra

    monkeypatch.setattr(infra, "load_config", lambda *a, **k: {"effort_level": "max"})
    monkeypatch.setattr(infra, "_get_chat_model_meta", lambda: {"sonnet5": _SONNET5})
    assert infra.effort_for_model("sonnet5") == "max"
    # An explicit request still wins over the configured default.
    assert infra.effort_for_model("sonnet5", "low") == "low"
    # And an effortless model still resolves to None.
    monkeypatch.setattr(infra, "_get_chat_model_meta", lambda: {"haiku": _HAIKU})
    assert infra.effort_for_model("haiku") is None


def test_unreversible_model_id_does_not_guess_a_key(monkeypatch):
    """A model id that is not in the global catalogue (a workspace-only entry, a
    renamed or removed one, a stale approval card) must not resolve its effort
    against a guessed key. It used to answer "sonnet", which resolved the run's
    level against the wrong ladder without a word."""
    from server.workflows.tools import _default_model_key, _model_key_for

    monkeypatch.setattr(
        "server.infrastructure.config.load_config",
        lambda *a, **k: {
            "chat_models": {"opus5.0": "global.anthropic.claude-opus-5"},
            "default_chat_model": "opus5.0",
        },
    )
    assert _model_key_for("global.anthropic.claude-opus-5") == "opus5.0"
    assert _model_key_for("global.anthropic.claude-does-not-exist") == ""
    # ...and the caller's fallback is the configured default, never "" (an empty
    # key infers the standard ladder, clamping the run's level just as quietly).
    assert _default_model_key() == "opus5.0"


def test_openai_children_keep_extra_which_their_ladder_omits():
    """The openai tier list has no "extra" rung because the GPT picker does not
    offer it, but the provider maps that label itself. Clamping against the list
    would demote an extra-effort parent's GPT child from xhigh to high."""
    from server.openai_bedrock.runtime import _EFFORT_MAP

    assert _EFFORT_MAP["extra"] == "xhigh"
    import inspect

    from server.agents import runtime

    src = inspect.getsource(runtime._run_agent_loop)
    assert 'effort_label is not None and _provider != "openai_bedrock"' in src


def test_malformed_effort_tier_cannot_put_a_bad_rung_on_the_wire():
    """effort_tier comes from config unvalidated. With a misspelt tier the
    picker, the clamp and the wire all use the same fallback ladder, so no
    level the model was never offered reaches the provider."""
    from server.infrastructure.effort import (
        _LABEL_TO_API,
        EFFORT_TIERS,
        api_effort_for,
        can_orchestrate,
        effort_levels_for,
        resolve_effort,
    )

    typo = {
        "id": "global.anthropic.claude-sonnet-5",
        "effort_tier": "standrd",
        "supports_ultracode": True,
    }
    offered = effort_levels_for(typo, "sonnet5")
    assert offered == EFFORT_TIERS["standard"]
    legal = {_LABEL_TO_API[level] for level in offered}
    for requested in ("low", "medium", "high", "extra", "max", "nonsense"):
        resolved = resolve_effort(typo, "sonnet5", requested)
        assert resolved in offered
        assert api_effort_for(resolved) in legal
    # The capability answers from the same fallback ladder: it is not empty.
    assert can_orchestrate(typo, "sonnet5") is True


def test_adapter_uses_the_metadata_the_turn_was_resolved_from(monkeypatch):
    """The turn is resolved from the latched, workspace-aware snapshot. What
    the adapter takes from model metadata (the output limit) must come from
    that same snapshot, or a workspace-only model gets its settings from a
    config entry that does not exist.

    The effort label needs no metadata to reach the wire, so the regression is
    pinned on the value that still does: max_output."""
    from server.chat.engine import anthropic as A
    from server.chat.engine.windows import anthropic_output_ceiling

    model_id = "global.anthropic.claude-opus-5"
    ceiling = anthropic_output_ceiling(model_id)
    workspace_cap = ceiling // 4
    global_cap = ceiling // 2
    assert workspace_cap != global_cap

    monkeypatch.setattr(A, "_get_bedrock_client", lambda: object())

    def _adapter(**kw):
        return A.AnthropicAdapter(
            model_key="workspace-opus",
            model_id=model_id,
            system_prompt="s",
            system_static="",
            system_dynamic="",
            caching_on=False,
            cache_ttl="5m",
            effort_label="extra",
            **kw,
        )

    # Global config does NOT know this key: only the passed-in meta does.
    monkeypatch.setattr(
        "server.infrastructure.config.load_config", lambda *a, **k: {"chat_model_meta": {}}
    )
    passed = _adapter(meta={"id": model_id, "effort_tier": "full", "max_output": workspace_cap})
    body = passed._build_body([{"role": "user", "content": "hi"}], None, 0, 1, True)
    assert body["max_tokens"] == workspace_cap
    assert body["output_config"] == {"effort": "xhigh"}

    # And when the global config knows the key with another value, the
    # passed-in metadata still wins: the two snapshots never mix.
    monkeypatch.setattr(
        "server.infrastructure.config.load_config",
        lambda *a, **k: {"chat_model_meta": {"workspace-opus": {"max_output": global_cap}}},
    )
    again = _adapter(meta={"id": model_id, "effort_tier": "full", "max_output": workspace_cap})
    assert again.max_tokens == workspace_cap
    # The global read is only the fallback for a caller with no metadata.
    assert _adapter().max_tokens == global_cap


def test_cron_and_headless_no_longer_hardcode_no_effort():
    """Guard the specific regression: both files passed effort_label=None into
    their adapters, so every scheduled turn ran without adaptive thinking."""
    import inspect

    from server import cron_runner
    from server.exec import headless

    for mod in (cron_runner, headless):
        src = inspect.getsource(mod)
        assert "effort_label=None" not in src, f"{mod.__name__} still hardcodes no effort"
        assert "effort_for_model" in src, f"{mod.__name__} does not resolve an effort"

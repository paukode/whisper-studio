"""Ultracode is a switch, separate from the thinking level.

The contracts of the split, on the real chat route with only the model
transport scripted (tests/golden_harness.py, the GPT fakes of
tests/test_engine_openai.py, the on-device stack of tests/local_chat_stack.py):

- the config key ``ultracode`` is saved like effort_level, latched per
  session, and a project settings file cannot set it;
- a chat request's own ``ultracode`` field wins over the config value, an
  explicit false included;
- with the switch on the request carries the Workflow tools and the directive
  at the thinking level the request asked for, unchanged, for Claude and GPT;
- a model that cannot orchestrate turns the switch off for the turn, and the
  turn says so in ``turn_downgrade.ultracode_dropped``;
- a continuation with another switch state does not reuse the paused adapter;
- agents, scheduled runs and headless runs never get the Workflow tools;
- an effort label the app does not know is refused, never run at the default.
"""

from __future__ import annotations

import asyncio
import json
import types
import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import server.infrastructure.config as cfg
from server.chat import stream_slot
from server.chat.engine.pause import paused_sessions
from server.infrastructure.effort import _LABEL_TO_API, can_orchestrate
from server.prompts.ultracode import build_ultracode_directive
from server.tool_surface import name_of
from tests.golden_harness import (
    FakeBedrockClient,
    msg_end,
    msg_start,
    question_id,
    run_chat_turn,
    text_block,
    text_round,
    tool_results,
    tool_use_block,
)
from tests.test_engine_openai import FakeEvent, FakeResponses, _completed

WORKFLOW = name_of("Workflow.run")
CLAUDE = "opus5.5"  # full ladder, can orchestrate
GPT = "gpt6.2-astra"  # GPT ladder, can orchestrate
MUTED = "haiku"  # Haiku 5.5: full ladder, supports_ultracode false in the shipped catalog


def _directive_heading() -> str:
    return build_ultracode_directive().strip().splitlines()[0]


@pytest.fixture
def sid():
    """A session of its own: the config latch and a paused turn are kept per
    session id for the whole process."""
    session_id = f"uc-{uuid.uuid4().hex[:10]}"
    yield session_id
    cfg.unlatch_session(session_id)
    paused_sessions.pop(session_id, None)
    stream_slot.active_streams.clear()
    stream_slot.heartbeats.clear()


def _save_user_config(**values) -> None:
    """Write the user layer as the app's own file (conftest gives each test
    its own config.user.json)."""
    with open(cfg.USER_CONFIG_PATH, "w") as f:
        json.dump(values, f)
    cfg._invalidate_cache()


def _frames(lines: list[str]) -> list[dict]:
    return [json.loads(ln) for ln in lines if ln != "[DONE]"]


def _downgrades(lines: list[str]) -> list[dict]:
    return [f["turn_downgrade"] for f in _frames(lines) if "turn_downgrade" in f]


def _system_text(body: dict) -> str:
    system = body.get("system") or ""
    return system if isinstance(system, str) else "".join(b.get("text", "") for b in system)


def _tool_names(body: dict) -> set[str]:
    return {t["name"] for t in body.get("tools") or []}


def _claude_turn(monkeypatch, sid, rounds=None, **body):
    client = FakeBedrockClient(rounds or [text_round("ok")])
    lines = run_chat_turn(monkeypatch, client, {"model": CLAUDE, "session_id": sid, **body})
    return lines, client.requests


def _gpt_turn(monkeypatch, sid, **body):
    import server.openai_bedrock.runtime as oai

    fr = FakeResponses(
        [[FakeEvent(type="response.output_text.delta", delta="ok"), _completed(20, 5)]]
    )
    monkeypatch.setattr(oai, "build_client", lambda region: types.SimpleNamespace(responses=fr))
    monkeypatch.setattr(oai, "region_for", lambda mk: "us-east-2")

    class _NoBedrock:
        def __getattr__(self, name):
            raise AssertionError("a GPT turn must not touch Bedrock Claude")

    lines = run_chat_turn(monkeypatch, _NoBedrock(), {"model": GPT, "session_id": sid, **body})
    return lines, fr.captured


# ── the config key ───────────────────────────────────────────────────────────


def test_the_switch_is_a_user_setting_latched_like_the_level_and_not_a_project_key():
    shipped = cfg._system_config()  # the shipped config.example.json
    assert cfg.DEFAULTS["ultracode"] is False and shipped["ultracode"] is False
    # Wherever the level is latched, the switch is too.
    assert {"effort_level", "ultracode"} <= cfg.LATCHED_FIELDS
    # A project file may set the level. It may not set the switch.
    assert "effort_level" in cfg.PROJECT_SETTINGS_KEYS
    assert "ultracode" not in cfg.PROJECT_SETTINGS_KEYS


def _config_client() -> TestClient:
    app = FastAPI()
    app.include_router(cfg.router)
    return TestClient(app)


def test_put_config_saves_the_switch_and_keeps_the_other_keys():
    _save_user_config(effort_level="low", round_limit=77)
    assert cfg.load_config()["ultracode"] is False
    http = _config_client()
    assert http.put("/api/config", json={"ultracode": True}).status_code == 200
    with open(cfg.USER_CONFIG_PATH) as f:
        on_disk = json.load(f)
    assert on_disk == {"effort_level": "low", "round_limit": 77, "ultracode": True}
    loaded = cfg.load_config()
    assert loaded["ultracode"] is True and loaded["effort_level"] == "low"
    # And off again: the level it sat next to never moved.
    http.put("/api/config", json={"ultracode": False})
    assert cfg.load_config()["ultracode"] is False
    assert cfg.load_config()["effort_level"] == "low"


@pytest.mark.parametrize("value", ["true", "on", 1, "false", None, [True]])
def test_only_the_json_value_true_turns_the_switch_on(value):
    _save_user_config(ultracode=value)
    assert cfg.load_config()["ultracode"] is False


def test_a_project_settings_file_cannot_turn_the_switch_on(tmp_path, sid):
    """A workspace is untrusted input, and the switch starts costly runs. The
    same file's effort_level is applied, which proves the file was read."""
    ws = tmp_path / "proj"
    (ws / ".whisper").mkdir(parents=True)
    (ws / ".whisper" / "settings.json").write_text(
        json.dumps({"ultracode": True, "effort_level": "low"})
    )
    _save_user_config(effort_level="high")
    merged = cfg.load_config(str(ws))
    assert merged["effort_level"] == "low"
    assert merged["ultracode"] is False
    latched = cfg.latch_session(sid, workspace_path=str(ws))
    assert latched["effort_level"] == "low" and latched["ultracode"] is False
    # The user's own setting still decides, with the project file in place.
    _save_user_config(effort_level="high", ultracode=True)
    assert cfg.load_config(str(ws))["ultracode"] is True


def test_the_switch_is_latched_for_a_session_like_the_level(sid):
    _save_user_config(effort_level="low", ultracode=True)
    first = cfg.latch_session(sid)
    _save_user_config(effort_level="max", ultracode=False)
    again = cfg.latch_session(sid)
    for key in ("effort_level", "ultracode"):
        assert again[key] == first[key]
    assert first["ultracode"] is True
    # A new session reads the saved values.
    other = f"{sid}-b"
    try:
        assert cfg.latch_session(other)["ultracode"] is False
    finally:
        cfg.unlatch_session(other)


def test_put_config_refuses_an_effort_level_that_is_not_a_level():
    _save_user_config(effort_level="low")
    http = _config_client()
    for label in ("ultracode", "turbo"):
        r = http.put("/api/config", json={"effort_level": label, "ultracode": True})
        assert r.status_code == 400 and label in r.json()["error"]
    with open(cfg.USER_CONFIG_PATH) as f:
        assert json.load(f) == {"effort_level": "low"}  # nothing of the refused body landed
    assert http.put("/api/config", json={"effort_level": "max"}).status_code == 200
    assert cfg.load_config()["effort_level"] == "max"


# ── /api/models ──────────────────────────────────────────────────────────────


def test_models_list_answers_supports_ultracode_from_the_turns_own_check():
    from server.chat import routes

    app = FastAPI()
    app.include_router(routes.router)
    rows = TestClient(app).get("/api/models").json()["models"]
    meta = cfg.load_config()["chat_model_meta"]
    assert rows
    for row in rows:
        assert row["supports_ultracode"] is can_orchestrate(meta[row["key"]], row["key"])
        # The ladder holds real rungs only.
        assert set(row["effort_levels"]) <= set(_LABEL_TO_API)
    by_key = {r["key"]: r for r in rows}
    # Both answers occur in the shipped catalog, on models with the same ladder.
    assert by_key[CLAUDE]["supports_ultracode"] is True
    assert by_key[MUTED]["supports_ultracode"] is False
    assert by_key[MUTED]["effort_levels"] == by_key[CLAUDE]["effort_levels"]


# ── the switch on: tools, directive, and the level unchanged ────────────────


@pytest.mark.parametrize("level", ["low", "max"])
def test_claude_turn_with_the_switch_on_keeps_its_thinking_level(monkeypatch, sid, level):
    lines, requests = _claude_turn(monkeypatch, sid, effort_level=level, ultracode=True)
    assert lines[-1] == "[DONE]"
    body = requests[0]
    assert WORKFLOW in _tool_names(body)
    assert _directive_heading() in _system_text(body)
    # The level the request asked for, not the model's deepest rung.
    assert body["output_config"] == {"effort": _LABEL_TO_API[level]}
    assert _downgrades(lines) == []


@pytest.mark.parametrize("level", ["low", "max"])
def test_claude_turn_with_the_switch_off_has_no_orchestration_at_any_level(monkeypatch, sid, level):
    _lines, requests = _claude_turn(monkeypatch, sid, effort_level=level, ultracode=False)
    body = requests[0]
    assert WORKFLOW not in _tool_names(body)
    assert _directive_heading() not in _system_text(body)
    assert body["output_config"] == {"effort": _LABEL_TO_API[level]}


def test_the_switch_changes_nothing_but_orchestration_on_a_claude_request(monkeypatch, sid):
    _l, on = _claude_turn(monkeypatch, sid, effort_level="low", ultracode=True)
    cfg.unlatch_session(sid)
    _l, off = _claude_turn(monkeypatch, sid, effort_level="low", ultracode=False)
    assert on[0]["output_config"] == off[0]["output_config"]
    assert on[0].get("thinking") == off[0].get("thinking")
    assert on[0]["max_tokens"] == off[0]["max_tokens"]
    assert _tool_names(on[0]) - _tool_names(off[0]) == {WORKFLOW}
    assert _tool_names(off[0]) <= _tool_names(on[0])


@pytest.mark.parametrize("level", ["low", "max"])
def test_gpt_turn_with_the_switch_on_keeps_its_thinking_level(monkeypatch, sid, level):
    from server.openai_bedrock.runtime import _EFFORT_MAP

    lines, captured = _gpt_turn(monkeypatch, sid, effort_level=level, ultracode=True)
    assert lines[-1] == "[DONE]"
    request = captured[0]
    assert WORKFLOW in {t["name"] for t in request["tools"]}
    assert _directive_heading() in request["input"][0]["content"]
    assert request["reasoning"]["effort"] == _EFFORT_MAP[level] == level
    assert _downgrades(lines) == []


def test_gpt_turn_with_the_switch_off_sends_the_same_level_and_no_workflow(monkeypatch, sid):
    _lines, captured = _gpt_turn(monkeypatch, sid, effort_level="max", ultracode=False)
    request = captured[0]
    assert WORKFLOW not in {t["name"] for t in request["tools"]}
    assert _directive_heading() not in request["input"][0]["content"]
    assert request["reasoning"]["effort"] == "max"


def test_tool_search_in_a_turn_finds_workflow_only_with_the_switch_on(monkeypatch, sid):
    """The switch reaches ToolSearch through the tool batch, so a search
    answers from the catalog the round's own tools array was built from."""

    def _search_turn(on: bool) -> list[str]:
        rounds = [
            [
                msg_start(),
                *tool_use_block("tu_s", "ToolSearch", {"query": f"select:{WORKFLOW}"}),
                *msg_end(stop_reason="tool_use"),
            ],
            text_round("done"),
        ]
        cfg.unlatch_session(sid)
        _lines, requests = _claude_turn(
            monkeypatch, sid, rounds=rounds, effort_level="low", ultracode=on
        )
        [result] = tool_results(requests[1])
        found = [m["name"] for m in json.loads(result)["matches"]]
        # The search and the round agree.
        assert (WORKFLOW in found) is (WORKFLOW in _tool_names(requests[0]))
        return found

    assert _search_turn(True) == [WORKFLOW]
    assert _search_turn(False) == []


# ── where the switch comes from: the body, then the latched config ──────────


def test_an_explicit_false_in_the_body_wins_over_true_in_config(monkeypatch, sid):
    _save_user_config(ultracode=True)
    lines, requests = _claude_turn(monkeypatch, sid, effort_level="max", ultracode=False)
    assert WORKFLOW not in _tool_names(requests[0])
    assert _directive_heading() not in _system_text(requests[0])
    # Off was the request: nothing was dropped, so nothing is reported.
    assert _downgrades(lines) == []


def test_an_absent_key_takes_the_config_value(monkeypatch, sid):
    _save_user_config(ultracode=True)
    _lines, requests = _claude_turn(monkeypatch, sid, effort_level="low")
    assert WORKFLOW in _tool_names(requests[0])
    assert _directive_heading() in _system_text(requests[0])
    assert requests[0]["output_config"] == {"effort": "low"}


def test_an_absent_key_with_the_switch_off_in_config_stays_off(monkeypatch, sid):
    _save_user_config(ultracode=False)
    _lines, requests = _claude_turn(monkeypatch, sid, effort_level="max")
    assert WORKFLOW not in _tool_names(requests[0])


def test_an_explicit_true_in_the_body_wins_over_false_in_config(monkeypatch, sid):
    _save_user_config(ultracode=False)
    _lines, requests = _claude_turn(monkeypatch, sid, effort_level="low", ultracode=True)
    assert WORKFLOW in _tool_names(requests[0])


@pytest.mark.parametrize("value", ["true", "false", 1, None])
def test_a_body_value_that_is_not_json_true_is_off_and_still_wins(monkeypatch, sid, value):
    # The key is present, so config is not consulted; only true is a yes.
    _save_user_config(ultracode=True)
    _lines, requests = _claude_turn(monkeypatch, sid, effort_level="low", ultracode=value)
    assert WORKFLOW not in _tool_names(requests[0])


# ── a model that cannot orchestrate ─────────────────────────────────────────


def test_a_model_that_cannot_orchestrate_drops_the_switch_and_says_so(monkeypatch, sid):
    """Haiku 5.5 has the full ladder and supports_ultracode false: the level
    holds, so the dropped switch is the only change, and the frame is sent
    for it alone."""
    lines, requests = _claude_turn(
        monkeypatch, sid, model=MUTED, effort_level="low", ultracode=True
    )
    body = requests[0]
    assert WORKFLOW not in _tool_names(body)
    assert _directive_heading() not in _system_text(body)
    assert body["output_config"] == {"effort": "low"}
    [frame] = _downgrades(lines)
    assert frame["ultracode_dropped"] is True
    assert frame["model_changed"] is False and frame["effort_changed"] is False
    assert frame["requested_model"] == frame["effective_model"] == MUTED
    assert "workflows" in frame["reason"]


def test_no_downgrade_frame_when_that_model_did_not_ask_for_the_switch(monkeypatch, sid):
    lines, _requests = _claude_turn(
        monkeypatch, sid, model=MUTED, effort_level="low", ultracode=False
    )
    assert _downgrades(lines) == []


def test_a_model_with_no_ladder_cannot_orchestrate_even_when_its_entry_says_so(monkeypatch, sid):
    entry = {
        "id": "global.anthropic.claude-haiku-4-5",
        "label": "No ladder",
        "supports_ultracode": True,
    }
    _save_user_config(chat_models={"nolad": entry})
    meta = cfg.load_config()["chat_model_meta"]["nolad"]
    assert meta["supports_ultracode"] is True and can_orchestrate(meta, "nolad") is False

    lines, requests = _claude_turn(
        monkeypatch, sid, model="nolad", effort_level="low", ultracode=True
    )
    body = requests[0]
    assert WORKFLOW not in _tool_names(body)
    assert _directive_heading() not in _system_text(body)
    assert "thinking" not in body and "output_config" not in body
    [frame] = _downgrades(lines)
    assert frame["ultracode_dropped"] is True


def test_the_capability_is_checked_on_the_model_the_turn_really_runs_on(monkeypatch, sid):
    """A budget fallback swaps the model before the switch is resolved: the
    turn asked for Opus with Ultracode and runs on Haiku without it."""
    muted_id = cfg.load_config()["chat_models"][MUTED]
    monkeypatch.setattr(
        "server.infrastructure.model_fallback.resolve_model_with_fallback",
        lambda model_key, chat_models, session_id="": (MUTED, muted_id),
    )
    lines, requests = _claude_turn(monkeypatch, sid, effort_level="low", ultracode=True)
    assert WORKFLOW not in _tool_names(requests[0])
    assert _directive_heading() not in _system_text(requests[0])
    [frame] = _downgrades(lines)
    assert frame["requested_model"] == CLAUDE and frame["effective_model"] == MUTED
    assert frame["model_changed"] is True and frame["ultracode_dropped"] is True


def test_a_fallback_to_a_model_that_can_orchestrate_keeps_the_switch(monkeypatch, sid):
    other = "sonnet5.5"
    other_id = cfg.load_config()["chat_models"][other]
    monkeypatch.setattr(
        "server.infrastructure.model_fallback.resolve_model_with_fallback",
        lambda model_key, chat_models, session_id="": (other, other_id),
    )
    lines, requests = _claude_turn(monkeypatch, sid, effort_level="low", ultracode=True)
    assert WORKFLOW in _tool_names(requests[0])
    [frame] = _downgrades(lines)
    assert frame["model_changed"] is True and "ultracode_dropped" not in frame


def test_an_on_device_turn_never_orchestrates_and_says_so(monkeypatch, sid):
    """The on-device route keeps TurnContext.ultracode off. An entry that
    claims supports_ultracode changes nothing, and the turn reports it."""
    from server.chat import routes
    from tests.local_chat_stack import LOCAL_KEY, client, install_local_stack

    server = install_local_stack(monkeypatch)
    stacked_latch = routes.latch_session

    def _latch(session_id, workspace_path=None):
        latched = stacked_latch(session_id, workspace_path=workspace_path)
        meta = dict(latched["chat_model_meta"])
        meta[LOCAL_KEY] = {**meta[LOCAL_KEY], "supports_ultracode": True}
        return {**latched, "chat_model_meta": meta}

    monkeypatch.setattr(routes, "latch_session", _latch)
    stream_slot.active_streams.clear()

    def _turn(**extra) -> list[dict]:
        body = {"question": "hi", "session_id": sid, "history": [], "model": LOCAL_KEY, **extra}
        with client().stream("POST", "/api/chat", json=body) as resp:
            assert resp.status_code == 200, resp.read()
            raw = b"".join(resp.iter_raw()).decode()
        stream_slot.active_streams.clear()
        return [
            json.loads(ln[6:])
            for ln in raw.splitlines()
            if ln.startswith("data: ") and ln[6:] != "[DONE]"
        ]

    frames = _turn(ultracode=True)
    [frame] = [f["turn_downgrade"] for f in frames if "turn_downgrade" in f]
    assert frame["ultracode_dropped"] is True and frame["effective_model"] == LOCAL_KEY
    sent = server.requests[-1]
    assert WORKFLOW not in {t["function"]["name"] for t in sent.get("tools") or []}
    assert _directive_heading() not in json.dumps(sent["messages"])
    # The same turn without the switch reports nothing.
    assert [f for f in _turn(ultracode=False) if "turn_downgrade" in f] == []


# ── a continuation after a card ─────────────────────────────────────────────


def test_latch_key_tells_the_two_switch_states_apart():
    from server.chat.engine.cache_watch import latch_key

    same = {"model_key": "m", "effort_label": "low", "plan_mode": False, "mode": "default"}
    on = latch_key(**same, ultracode=True, ws_path=None)
    off = latch_key(**same, ultracode=False, ws_path=None)
    assert on != off
    assert on == latch_key(**same, ultracode=True, ws_path=None)


def _question_round() -> list[dict]:
    return [
        msg_start(),
        *tool_use_block("tu_q", "AskUser", {"question": "Which env?", "options": ["a", "b"]}),
        *msg_end(stop_reason="tool_use"),
    ]


def _paused_then_answered(monkeypatch, sid, first: bool, second: bool) -> tuple[dict, dict]:
    """A turn that stops on a question card with the switch ``first``, and its
    answer sent with the switch ``second``. Returns the two requests."""
    paused_sessions.pop(sid, None)
    client = FakeBedrockClient([_question_round(), text_round("Going with a.")])
    common = {"session_id": sid, "model": CLAUDE, "effort_level": "low"}
    lines = run_chat_turn(monkeypatch, client, {**common, "question": "deploy", "ultracode": first})
    assert sid in paused_sessions
    run_chat_turn(
        monkeypatch,
        client,
        {
            **common,
            "question": "",
            "approved_tool_result": {"tool_use_id": question_id(lines), "content": "a"},
            "ultracode": second,
        },
    )
    before, after = client.requests
    return before, after


@pytest.mark.parametrize("state", [True, False])
def test_a_continuation_with_the_same_switch_state_reuses_the_paused_adapter(
    monkeypatch, sid, state
):
    # The system text is rebuilt on every request: a marker that moves on
    # shows which text the second half was sent with.
    built = iter(["first build. ", "second build. "])
    real_split = __import__("server.prompts", fromlist=["x"]).build_system_prompt_split

    def split(**kwargs):
        static, dynamic = real_split(**kwargs)
        return static, next(built) + dynamic

    monkeypatch.setattr("server.prompts.build_system_prompt_split", split)
    before, after = _paused_then_answered(monkeypatch, sid, state, state)
    assert _system_text(after) == _system_text(before)
    assert "first build. " in _system_text(after)
    assert _tool_names(after) == _tool_names(before)
    assert (WORKFLOW in _tool_names(after)) is state


@pytest.mark.parametrize(("first", "second"), [(True, False), (False, True)])
def test_a_continuation_with_another_switch_state_does_not_reuse_the_paused_adapter(
    monkeypatch, sid, first, second
):
    """The paused adapter's system text has the other directive state. Reused,
    the turn would get the directive without the tool, or the tool without the
    directive: the tools array is built from the continuation's own switch."""
    before, after = _paused_then_answered(monkeypatch, sid, first, second)
    assert (WORKFLOW in _tool_names(before)) is first
    assert (_directive_heading() in _system_text(before)) is first
    # The second half agrees with itself, in the continuation's state.
    assert (WORKFLOW in _tool_names(after)) is second
    assert (_directive_heading() in _system_text(after)) is second


# ── runs that never orchestrate ─────────────────────────────────────────────


def _saved_with_everything_on() -> None:
    """The user's config as a migrated Ultracode user has it: the switch on
    and the deepest level. Runs that never orchestrate must not care."""
    _save_user_config(ultracode=True, effort_level="max", feature_flags={"cron_verify": False})


def test_a_headless_run_never_gets_the_workflow_tools(monkeypatch):
    from server.exec.headless import run_headless_turn

    _saved_with_everything_on()
    fake = FakeBedrockClient(
        [
            [
                msg_start(),
                *tool_use_block("t1", "ToolSearch", {"query": f"select:{WORKFLOW}"}),
                *msg_end(stop_reason="tool_use"),
            ],
            [msg_start(), *text_block("done"), *msg_end()],
        ]
    )
    monkeypatch.setattr("server.chat.engine.anthropic._get_bedrock_client", lambda: fake)
    monkeypatch.setattr("server.workspace.get_workspace_path", lambda: None)

    async def _collect():
        return [
            e
            async for e in run_headless_turn(
                "look", model_key=CLAUDE, ephemeral=True, session_id=f"hl-{uuid.uuid4().hex[:8]}"
            )
        ]

    events = asyncio.run(_collect())
    assert events[-1]["status"] == "completed"
    first, second = fake.requests
    assert WORKFLOW not in _tool_names(first)
    assert _directive_heading() not in _system_text(first)
    # The level still follows the saved setting: only orchestration is absent.
    assert first["output_config"] == {"effort": "max"}
    # And a search from the run finds no Workflow tool either.
    assert json.loads(tool_results(second)[0])["matches"] == []


def test_a_scheduled_run_never_gets_the_workflow_tools(monkeypatch):
    import server.cron_scheduler as C

    _saved_with_everything_on()
    job = {
        "id": "job-uc",
        "name": "uc-job",
        "prompt": "do the thing",
        "session_id": f"cron-{uuid.uuid4().hex[:8]}",
        "schedule": {"type": "interval", "seconds": 1800},
        "enabled": True,
        "model": CLAUDE,
    }
    fake = FakeBedrockClient(
        [
            [
                msg_start(),
                *tool_use_block("t1", "ToolSearch", {"query": f"select:{WORKFLOW}"}),
                *msg_end(stop_reason="tool_use"),
            ],
            [msg_start(), *text_block("done"), *msg_end()],
        ]
    )
    recorded: dict = {}
    monkeypatch.setattr(C, "load_cron_jobs", lambda: [job])
    monkeypatch.setattr("server.chat.engine.anthropic._get_bedrock_client", lambda: fake)
    monkeypatch.setattr("server.workspace.get_workspace_path", lambda: "")
    monkeypatch.setattr(
        C,
        "_push_result",
        lambda job, text, status="ok", *, run_id, duration_ms=None: recorded.update(
            text=text, status=status
        ),
    )
    asyncio.run(C._execute_cron_prompt(job["id"]))

    assert recorded.get("status") == "ok", recorded
    first, second = fake.requests
    assert WORKFLOW not in _tool_names(first)
    assert _directive_heading() not in _system_text(first)
    assert first["output_config"] == {"effort": "max"}
    assert json.loads(tool_results(second)[0])["matches"] == []


def test_an_agent_never_gets_the_workflow_tools(monkeypatch):
    """An agent started from an Ultracode chat thinks at the chat's level and
    has no Workflow tool: not in its array, not found by its ToolSearch, and
    refused when it calls it by name."""
    from server.agents.runtime import run_agent

    _saved_with_everything_on()
    calls = [
        ("ToolSearch", {"query": f"select:{WORKFLOW}"}),
        (WORKFLOW, {"action": "run", "script": "x"}),
    ]
    rounds = [
        [msg_start(), *tool_use_block(f"t{i}", name, args), *msg_end("tool_use")]
        for i, (name, args) in enumerate(calls)
    ]
    rounds.append([msg_start(), *text_block("done"), *msg_end()])
    fake = FakeBedrockClient(rounds)
    monkeypatch.setattr("server.chat.engine.anthropic._get_bedrock_client", lambda: fake)
    model_id = cfg.load_config()["chat_models"][CLAUDE]
    result = asyncio.run(
        run_agent(
            "look around",
            agent_type="general",
            session_id=f"ag-{uuid.uuid4().hex[:8]}",
            model_id_override=model_id,
            effort_label="low",
        )
    )
    assert result.status == "completed", result.output
    for body in fake.requests:
        assert WORKFLOW not in _tool_names(body)
        assert _directive_heading() not in _system_text(body)
        # The chat's level, as given.
        assert body["output_config"] == {"effort": "low"}
    assert json.loads(tool_results(fake.requests[1])[0])["matches"] == []
    assert tool_results(fake.requests[2])[0].startswith("[Refused]")


# ── an effort label the app does not know ───────────────────────────────────


@pytest.mark.parametrize("label", ["ultracode", "turbo"])
def test_the_chat_route_refuses_a_label_that_is_not_a_thinking_level(monkeypatch, sid, label):
    """It used to run at the default level without a word. The refusal comes
    before the turn claims the session, so nothing is left busy."""
    from server.chat import routes

    def _no_model(*_a, **_k):
        raise AssertionError("a refused request reached a model")

    monkeypatch.setattr("server.chat.engine.anthropic._get_bedrock_client", _no_model)
    stream_slot.active_streams.clear()
    app = FastAPI()
    app.include_router(routes.router)
    r = TestClient(app).post(
        "/api/chat",
        json={
            "question": "hi",
            "history": [],
            "session_id": sid,
            "model": CLAUDE,
            "effort_level": label,
            "ultracode": True,
        },
    )
    assert r.status_code == 400
    assert label in r.json()["error"] and "thinking level" in r.json()["error"]
    assert sid not in stream_slot.active_streams


def test_a_known_raw_alias_is_a_level_on_the_chat_route(monkeypatch, sid):
    _lines, requests = _claude_turn(monkeypatch, sid, effort_level="xhigh")
    assert requests[0]["output_config"] == {"effort": "xhigh"}


def test_the_refusal_names_the_levels_and_passes_every_one_of_them():
    from server.infrastructure.effort import EFFORT_ORDER, unknown_effort_message

    for level in EFFORT_ORDER:
        assert unknown_effort_message(level) is None
    # Absent is not unknown: the caller's default applies.
    assert unknown_effort_message(None) is None and unknown_effort_message("") is None
    message = unknown_effort_message("ultracode")
    assert message and all(level in message for level in EFFORT_ORDER)
    assert unknown_effort_message(7) and unknown_effort_message(True)


def _export_text(settings_of_each_row: list) -> str:
    """An export whose assistant rows hold the given turn settings (None: the
    row has none)."""
    lines: list = [{"type": "export_meta", "title": "Northwind audit"}]
    for index, settings in enumerate(settings_of_each_row):
        row = {"type": "message", "role": "assistant", "content": f"row {index}"}
        if settings is not None:
            row["turnSettings"] = settings
        lines.append(row)
    return "\n".join(json.dumps(line) for line in lines)


def test_an_imported_row_keeps_the_turn_settings_of_an_export_from_before_the_switch():
    """An export from before the switch holds the old label, or a level with
    no switch value. The one-time migration never sees an imported file, so
    the import converts those settings the way migration 033 converts a
    stored row. The paused turn then continues on the model and the level it
    started on, not on the composer's."""
    import copy
    import importlib

    from server.infrastructure.sessions_routes import _parse_session_export

    m033 = importlib.import_module("server.migrations.033_split_ultracode_switch")
    current = {"model": "opus5.5", "effort_level": "low", "ultracode": True}
    old = [
        {"model": "opus5.5", "effort_level": "ultracode"},
        {"model": "sonnet5.5", "effort_level": "high"},
        {"model": "gpt6.2-astra", "effort_level": "extra", "response_length": "short"},
    ]

    _title, _segments, rows, _names = _parse_session_export(_export_text([current, *old, None]))

    assert [r["content"] for r in rows] == [f"row {i}" for i in range(5)]
    assert rows[0]["turnSettings"] == current
    assert "turnSettings" not in rows[4]
    assert rows[1]["turnSettings"] == {"model": "opus5.5", "effort_level": "max", "ultracode": True}
    assert rows[2]["turnSettings"] == {
        "model": "sonnet5.5",
        "effort_level": "high",
        "ultracode": False,
    }
    # The import and the migration agree on every old row.
    stored = [{"turnSettings": copy.deepcopy(settings)} for settings in old]
    m033._convert_rows(stored)
    assert [r["turnSettings"] for r in rows[1:4]] == [r["turnSettings"] for r in stored]


@pytest.mark.parametrize(
    "settings",
    [
        {"model": "opus5.5", "effort_level": "turbo"},
        {"model": "opus5.5", "effort_level": "turbo", "ultracode": True},
        {"model": "opus5.5", "effort_level": "high", "ultracode": "on"},
        {"model": "opus5.5"},
        "max",
    ],
)
def test_an_imported_row_drops_turn_settings_that_cannot_be_sent_again(settings):
    """Settings from another version of the app that no rule converts: the
    paused turn continues on the composer's settings."""
    from server.infrastructure.sessions_routes import _parse_session_export

    _title, _segments, rows, _names = _parse_session_export(_export_text([settings]))
    assert rows == [{"role": "assistant", "content": "row 0"}]


def test_an_imported_card_is_stored_with_the_model_of_its_turn():
    """A question card from a turn on one model, in an export from before
    the switch: the stored row still names that model and level. The client
    sends the answer on the settings of the row (pausedTurnSettings), so the
    answer does not run on the model the picker shows."""
    from server.infrastructure.sessions import load_session
    from server.infrastructure.sessions import router as sessions_router

    card = {
        "type": "message",
        "id": "a1",
        "role": "assistant",
        "content": "Which tables?",
        "userQuestions": [{"toolUseId": "q-1", "question": "Which tables?"}],
        "turnSettings": {"model": CLAUDE, "effort_level": "high"},
    }
    lines = [{"type": "export_meta", "title": "Northwind audit"}, card]
    app = FastAPI()
    app.include_router(sessions_router)
    client = TestClient(app)

    resp = client.post(
        "/api/sessions/import-transcript",
        content="\n".join(json.dumps(line) for line in lines).encode("utf-8"),
        headers={"content-type": "application/x-ndjson"},
    )

    assert resp.status_code == 200, resp.text
    stored = load_session(resp.json()["new_session_id"]).chat_history
    assert stored[0]["userQuestions"] == card["userQuestions"]
    assert stored[0]["turnSettings"] == {
        "model": CLAUDE,
        "effort_level": "high",
        "ultracode": False,
    }

"""Each chat session owns its model settings (model, cloud level, on-device
level, Ultracode switch): stored in the session's metadata line, filled
only by a client save, set by PATCH .../settings, copied by a branch,
carried by an export, and read by a turn whose body leaves a setting out
(server/infrastructure/session_settings.py)."""

import asyncio
import json
import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import server.infrastructure.config as cfg
from server.chat import stream_slot
from server.chat.engine.pause import paused_sessions
from server.infrastructure import session_settings, session_store, sessions
from server.infrastructure.effort import _LABEL_TO_API
from server.infrastructure.sessions import _ensure_db
from server.infrastructure.sessions import router as sessions_router
from server.tool_surface import name_of
from tests.golden_harness import FakeBedrockClient, run_chat_turn, text_round
from tests.session_helpers import seed

WORKFLOW = name_of("Workflow.run")
CLAUDE = "opus5.5"  # full ladder, can orchestrate
OTHER = "haiku"
OLD = "2026-01-01T00:00:00Z"


@pytest.fixture
def sid():
    session_id = f"ms-{uuid.uuid4().hex[:10]}"
    yield session_id
    cfg.unlatch_session(session_id)
    paused_sessions.pop(session_id, None)
    stream_slot.active_streams.clear()
    stream_slot.heartbeats.clear()


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(sessions_router)
    _ensure_db()
    return TestClient(app)


def _save(client: TestClient, sid: str, **extra):
    body = {
        "id": sid,
        "title": "settings",
        "createdAt": OLD,
        "updatedAt": OLD,
        "segments": [],
        "chatHistory": [],
        "speakerNames": {},
        **extra,
    }
    r = client.put(f"/api/sessions/{sid}", json=body)
    assert r.status_code == 200, r.text
    return r


def _settings(client: TestClient, sid: str) -> dict:
    r = client.get(f"/api/sessions/{sid}")
    assert r.status_code == 200, r.text
    return r.json()["modelSettings"]


# ── the metadata line ────────────────────────────────────────────────────────


def test_the_settings_read_back_from_the_metadata_line(sid):
    settings = {
        "model": CLAUDE,
        "effortLevel": "high",
        "localThinkingLevel": "none",
        "ultracode": False,
    }
    seed(sid, model_settings=dict(settings))
    assert session_store.load(sid).model_settings == settings
    assert session_store.stored_meta(sid).model_settings == settings
    assert session_settings.stored(sid) == settings


def test_a_session_from_before_settings_has_none(sid):
    from server.infrastructure import session_paths

    seed(sid)
    file = session_paths.session_file(sid)
    with open(file, encoding="utf-8") as f:
        rows = [json.loads(line) for line in f]
    del rows[0]["modelSettings"]
    with open(file, "w", encoding="utf-8") as f:
        f.write("".join(json.dumps(r) + "\n" for r in rows))
    assert session_store.load(sid).model_settings == {}
    assert session_settings.stored(sid) == {}
    assert session_settings.stored(sid + "-never-stored") == {}


def test_a_value_of_the_wrong_type_is_read_as_unset():
    raw = {"model": "", "effortLevel": 3, "localThinkingLevel": "low", "ultracode": 1}
    assert session_store.model_settings_of(raw) == {"localThinkingLevel": "low"}
    assert session_store.model_settings_of(["x"]) == {}


def test_a_migration_that_reads_and_writes_the_file_keeps_the_settings(sid):
    from server.infrastructure import session_paths

    seed(sid, model_settings={"model": CLAUDE, "ultracode": True})
    path = session_paths.session_file(sid)
    session_store.write_file(session_store.read_file(path, sid), path)
    assert session_store.load(sid).model_settings == {"model": CLAUDE, "ultracode": True}


# ── the client save fills, never overwrites ─────────────────────────────────


def test_the_first_save_stores_the_latest_pick(sid):
    client = _client()
    _save(client, sid, modelSettings={"model": CLAUDE, "effortLevel": "low", "ultracode": True})
    assert _settings(client, sid) == {"model": CLAUDE, "effortLevel": "low", "ultracode": True}


def test_a_save_fills_only_the_keys_the_session_lacks_and_keeps_updated_at(sid):
    client = _client()
    _save(client, sid)
    assert _settings(client, sid) == {}
    _save(
        client,
        sid,
        updatedAt="2026-06-01T00:00:00Z",
        modelSettings={"model": CLAUDE, "effortLevel": "max"},
    )
    assert _settings(client, sid) == {"model": CLAUDE, "effortLevel": "max"}
    # A fill alone is no edit: the session keeps its place in the sidebar.
    assert sessions.load_session(sid).updated_at == OLD

    _save(client, sid, modelSettings={"model": OTHER, "effortLevel": "low", "ultracode": False})
    assert _settings(client, sid) == {"model": CLAUDE, "effortLevel": "max", "ultracode": False}


def test_a_save_drops_a_bad_value_and_keeps_the_rest_of_the_save(sid):
    client = _client()
    _save(client, sid, modelSettings={"effortLevel": "turbo", "ultracode": "yes", "model": OTHER})
    assert _settings(client, sid) == {"model": OTHER}


def test_a_stale_save_never_reverts_a_picker_change(sid):
    client = _client()
    _save(client, sid, modelSettings={"model": OTHER, "effortLevel": "low"})
    r = client.patch(f"/api/sessions/{sid}/settings", json={"model": CLAUDE, "effortLevel": "max"})
    assert r.status_code == 200, r.text
    # A save that left before the change still carries the old values.
    _save(client, sid, modelSettings={"model": OTHER, "effortLevel": "low"})
    assert _settings(client, sid) == {"model": CLAUDE, "effortLevel": "max"}


def test_the_unload_beacon_fills_the_same_way(sid):
    client = _client()
    _save(client, sid, modelSettings={"model": CLAUDE})
    r = client.post(
        f"/api/sessions/{sid}/beacon",
        json={
            "title": "settings",
            "updatedAt": OLD,
            "modelSettings": {"model": OTHER, "ultracode": True},
        },
    )
    assert r.status_code == 200
    assert _settings(client, sid) == {"model": CLAUDE, "ultracode": True}


# ── the picker: PATCH .../settings ──────────────────────────────────────────


def test_patch_sets_only_the_keys_it_names_and_keeps_updated_at(sid):
    client = _client()
    _save(client, sid, modelSettings={"model": OTHER, "effortLevel": "low", "ultracode": True})
    r = client.patch(f"/api/sessions/{sid}/settings", json={"effortLevel": "xhigh"})
    assert r.status_code == 200, r.text
    # A raw alias is stored as the app's label.
    expected = {"model": OTHER, "effortLevel": "extra", "ultracode": True}
    assert r.json()["modelSettings"] == expected
    assert _settings(client, sid) == expected
    r = client.patch(f"/api/sessions/{sid}/settings", json={"localThinkingLevel": "none"})
    assert _settings(client, sid) == {**expected, "localThinkingLevel": "none"}
    assert sessions.load_session(sid).updated_at == OLD


@pytest.mark.parametrize(
    "body",
    [
        {},
        [],
        {"effortLevel": "turbo"},
        {"effortLevel": None},
        {"localThinkingLevel": "extra"},
        {"ultracode": "true"},
        {"model": ""},
        {"model": 5},
        {"colour": "red"},
        {"model": CLAUDE, "effortLevel": "turbo"},
    ],
)
def test_patch_refuses_a_bad_body_with_a_reason_and_changes_nothing(sid, body):
    client = _client()
    _save(client, sid, modelSettings={"model": OTHER})
    r = client.patch(f"/api/sessions/{sid}/settings", json=body)
    assert r.status_code == 400
    assert r.json()["error"]
    assert _settings(client, sid) == {"model": OTHER}


def test_patch_on_a_session_that_is_not_stored_is_404(sid):
    r = _client().patch(f"/api/sessions/{sid}/settings", json={"model": CLAUDE})
    assert r.status_code == 404
    assert session_store.load(sid) is None


def test_switching_sessions_never_changes_the_other_session(sid):
    client = _client()
    other = sid + "-b"
    _save(client, sid, modelSettings={"model": CLAUDE, "effortLevel": "max"})
    _save(client, other, modelSettings={"model": OTHER, "effortLevel": "low"})
    client.patch(f"/api/sessions/{other}/settings", json={"effortLevel": "medium"})
    assert _settings(client, sid) == {"model": CLAUDE, "effortLevel": "max"}
    assert _settings(client, other) == {"model": OTHER, "effortLevel": "medium"}


def test_the_session_list_does_not_carry_the_settings(sid):
    client = _client()
    _save(client, sid, modelSettings={"model": CLAUDE})
    row = next(s for s in client.get("/api/sessions").json() if s["id"] == sid)
    assert "modelSettings" not in row


# ── branch, export and import ───────────────────────────────────────────────


def test_a_branch_copies_the_settings_of_its_source(sid):
    client = _client()
    settings = {"model": CLAUDE, "effortLevel": "high", "ultracode": True}
    _save(client, sid, modelSettings=settings)
    r = client.post(f"/api/sessions/{sid}/branch")
    assert r.status_code == 200, r.text
    branch = r.json()["new_session_id"]
    assert _settings(client, branch) == settings
    # The two sessions are apart from now on.
    client.patch(f"/api/sessions/{branch}/settings", json={"model": OTHER})
    assert _settings(client, sid) == settings


def test_an_export_round_trips_the_settings(sid):
    client = _client()
    settings = {"model": CLAUDE, "effortLevel": "low", "localThinkingLevel": "high"}
    _save(client, sid, modelSettings=settings)
    raw = client.get(f"/api/sessions/{sid}/export").text
    assert json.loads(raw.splitlines()[0])["model_settings"] == settings
    r = client.post("/api/sessions/import-transcript", content=raw.encode())
    assert r.status_code == 200, r.text
    assert _settings(client, r.json()["new_session_id"]) == settings

    r = client.post("/api/sessions/bulk-import", files=[("files", ("a.jsonl", raw.encode()))])
    [imported] = r.json()["imported"]
    assert _settings(client, imported["new_session_id"]) == settings


def test_an_import_keeps_only_the_valid_settings_of_an_export():
    from server.infrastructure.sessions_routes import _export_model_settings

    meta = {
        "type": "export_meta",
        "title": "t",
        "model_settings": {"model": CLAUDE, "effortLevel": "turbo", "ultracode": "on"},
    }
    assert _export_model_settings("\n" + json.dumps(meta) + "\n") == {"model": CLAUDE}
    old = {"type": "export_meta", "title": "t"}
    assert _export_model_settings(json.dumps(old)) == {}


# ── a turn: the body, then the session, then the latest pick ────────────────


class _Recording(FakeBedrockClient):
    def __init__(self, rounds):
        super().__init__(rounds)
        self.model_ids: list[str] = []

    def invoke_model_with_response_stream(self, modelId, contentType, accept, body):
        self.model_ids.append(modelId)
        return super().invoke_model_with_response_stream(modelId, contentType, accept, body)


def _turn(monkeypatch, sid, **body):
    client = _Recording([text_round("ok")])
    lines = run_chat_turn(monkeypatch, client, {"session_id": sid, **body})
    assert lines[-1] == "[DONE]", lines
    return client


def _save_user_config(**values) -> None:
    with open(cfg.USER_CONFIG_PATH, "w") as f:
        json.dump(values, f)
    cfg._invalidate_cache()


def test_a_turn_takes_the_sessions_level_and_switch_when_the_body_omits_them(monkeypatch, sid):
    _save_user_config(effort_level="max", ultracode=False)
    seed(sid, model_settings={"effortLevel": "low", "ultracode": True})
    client = _turn(monkeypatch, sid, model=CLAUDE)
    body = client.requests[0]
    assert body["output_config"] == {"effort": _LABEL_TO_API["low"]}
    assert WORKFLOW in {t["name"] for t in body.get("tools") or []}


def test_the_body_wins_over_the_session(monkeypatch, sid):
    seed(sid, model_settings={"effortLevel": "low", "ultracode": True})
    client = _turn(monkeypatch, sid, model=CLAUDE, effort_level="high", ultracode=False)
    body = client.requests[0]
    assert body["output_config"] == {"effort": _LABEL_TO_API["high"]}
    assert WORKFLOW not in {t["name"] for t in body.get("tools") or []}


def test_a_turn_takes_the_sessions_model_when_the_body_omits_it(monkeypatch, sid):
    # Not the default chat model, so only the session can name it.
    assert cfg.load_config().get("default_chat_model") != "sonnet5.5"
    seed(sid, model_settings={"model": "sonnet5.5"})
    # The harness names a model unless the body clears it.
    client = _turn(monkeypatch, sid, model=None, effort_level="low")
    assert client.model_ids == [cfg.load_config()["chat_models"]["sonnet5.5"]]


def test_a_session_with_no_settings_takes_the_latest_pick(monkeypatch, sid):
    _save_user_config(effort_level="high", ultracode=True)
    seed(sid)
    client = _turn(monkeypatch, sid, model=CLAUDE)
    body = client.requests[0]
    assert body["output_config"] == {"effort": _LABEL_TO_API["high"]}
    assert WORKFLOW in {t["name"] for t in body.get("tools") or []}


def test_the_level_follows_the_kind_of_model():
    settings = {"effortLevel": "extra", "localThinkingLevel": "none"}
    common = {"latched": "medium", "default": "low"}
    assert session_settings.requested_level({}, settings, on_device=False, **common) == "extra"
    assert session_settings.requested_level({}, settings, on_device=True, **common) == "none"
    assert session_settings.requested_level({}, {}, on_device=True, **common) == "medium"
    assert (
        session_settings.requested_level({}, {}, on_device=True, latched=None, default="low")
        == "low"
    )


# ── the agent-report wake ───────────────────────────────────────────────────


def _wake_calls(monkeypatch, sid, *, agent_ids=(), catalog=None) -> list:
    """Run the agent-report wake of ``sid`` with no live turn and return the
    headless calls it made. ``agent_ids`` are the journaled agent model ids,
    ``catalog`` the chat catalog (key to id) when the test pins it."""
    from server.agents import wake

    monkeypatch.setattr(wake, "load_config", lambda: {"wake_parent_on_reports": True})
    monkeypatch.setattr(wake, "record_notification", lambda **kw: None)
    monkeypatch.setattr(wake, "emit_session_event", lambda sid, **kw: None)
    monkeypatch.setattr(wake, "_history_for", lambda s: ("q", "a"))
    monkeypatch.setattr(wake, "_agent_model_ids", lambda payload: list(agent_ids))
    monkeypatch.setattr("server.costs.budget.check_budget", lambda session_id: None)
    if catalog is not None:
        monkeypatch.setattr("server.chat.infra._get_chat_models", lambda: dict(catalog))
    calls: list = []

    async def _headless(prompt, **kwargs):
        calls.append(kwargs)
        yield {"type": "text", "text": "answer"}
        yield {"type": "done", "status": "completed"}

    monkeypatch.setattr("server.exec.headless.run_headless_turn", _headless)
    report = {"team_name": "t", "agents": [{"name": "a", "agent_id": "x", "result": "r"}]}
    asyncio.run(wake._wake(sid, report))
    return calls


def test_the_wake_runs_on_the_sessions_model_and_level(monkeypatch, sid):
    seed(sid, model_settings={"model": CLAUDE, "effortLevel": "low", "ultracode": True})
    [call] = _wake_calls(monkeypatch, sid)
    assert call["model_key"] == CLAUDE and call["effort_level"] == "low"
    assert "ultracode" not in call


def test_the_sessions_model_wins_over_the_model_the_agents_ran_on(monkeypatch, sid):
    """The user switched the session to another model after its agents
    started: the wake answers on the session's model, not the agents'."""
    seed(sid, model_settings={"model": CLAUDE})
    catalog = {CLAUDE: "id-claude", OTHER: "id-other"}
    [call] = _wake_calls(monkeypatch, sid, agent_ids=["id-other"], catalog=catalog)
    assert call["model_key"] == CLAUDE


def test_a_stored_model_the_catalog_no_longer_offers_is_unset_for_the_wake(monkeypatch, sid):
    """A model hidden in Settings or removed is unset, as in the composer:
    the wake takes the agents' model, else the default, and never fails on
    an unknown key."""
    seed(sid, model_settings={"model": "hidden-model", "effortLevel": "low"})
    catalog = {OTHER: "id-other"}
    [call] = _wake_calls(monkeypatch, sid, agent_ids=["id-other"], catalog=catalog)
    assert call["model_key"] == OTHER and call["effort_level"] == "low"
    [call] = _wake_calls(monkeypatch, sid, catalog=catalog)
    assert call["model_key"] is None


def test_an_on_device_session_model_keeps_the_wake_of_cloud_agents_off_the_cloud(monkeypatch, sid):
    """The user switched the session to an on-device model after its cloud
    agents started: the reports stay in the chat, no cloud wake runs."""
    seed(sid, model_settings={"model": "local_x"})
    monkeypatch.setattr("server.local.runtime.is_local_model", lambda key: key == "local_x")
    catalog = {"local_x": "local:x", CLAUDE: "id-claude"}
    assert _wake_calls(monkeypatch, sid, agent_ids=["id-claude"], catalog=catalog) == []


def test_the_wake_does_not_reach_the_cloud_for_an_on_device_session(monkeypatch, sid):
    from server.agents import wake

    monkeypatch.setattr("server.local.runtime.is_local_model", lambda key: key == "local_x")
    monkeypatch.setattr(wake, "load_config", lambda: {"model_mode": "hybrid"})
    assert "on-device" in wake._why_no_wake_turn([], "local_x")
    assert wake._why_no_wake_turn([], CLAUDE) is None


def test_a_headless_run_resolves_the_level_it_is_given(monkeypatch):
    from server.exec.headless import run_headless_turn
    from tests.test_headless_turn import _collect, _patch_common

    _patch_common(monkeypatch, FakeBedrockClient([text_round("ok")]))
    seen: list = []
    import server.chat.infra as infra

    real = infra.effort_for_model
    monkeypatch.setattr(
        infra,
        "effort_for_model",
        lambda key, requested=None: seen.append(requested) or real(key, requested),
    )
    asyncio.run(
        _collect(run_headless_turn("hi", model_key="sonnet", ephemeral=True, effort_level="low"))
    )
    assert seen == ["low"]

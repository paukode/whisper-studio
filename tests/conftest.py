"""Pytest configuration: makes the project root importable so test modules can
do `from server.security.command_validator import ...` without packaging, and
keeps the suite from writing into the running checkout's real app databases.
"""

import functools
import importlib
import os
import shutil
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(__file__))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


# Every module that resolves a sqlite path from storage_root() at IMPORT time.
# They all point at the same ``<storage_root()>/sessions.db``.
_DB_MODULES = (
    "server.infrastructure.sessions",
    "server.tasks.registry",
    "server.attachment_store",
    "server.costs.tracker",
    "server.cron_history",
    "server.notifications",
    "server.migrations.runner",
)


@pytest.fixture(scope="session", autouse=True)
def _isolate_index_removal(tmp_path_factory):
    """Keep migration 036 (it deletes files) away from real data for the
    whole session: the template database below runs every migration, and so
    does any test that calls the runner, often with WHISPER_HOME unset (the
    checkout itself). The runner gets a wrapper that runs the migration with
    every root pinned to a tmp dir; the LaunchAgents folder and launchctl are
    replaced. A test of the migration itself unwraps it (inspect.unwrap)."""
    m036 = importlib.import_module("server.migrations.036_remove_index")
    original = m036.migrate
    saved = (original, m036.LAUNCH_AGENTS_DIR, m036._launchctl)
    roots = tmp_path_factory.mktemp("index-removal")
    pinned = {
        "WHISPER_HOME": str(roots / "home"),
        "WHISPER_USER_DIR": str(roots / "user"),
        "WHISPER_DATA_DIR": str(roots / "data"),
    }

    @functools.wraps(original)
    def _pinned_migrate(conn):
        before = {name: os.environ.get(name) for name in pinned}
        os.environ.update(pinned)
        try:
            original(conn)
        finally:
            for name, value in before.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value

    m036.migrate = _pinned_migrate
    m036.LAUNCH_AGENTS_DIR = str(roots / "LaunchAgents")
    m036._launchctl = lambda *args: None
    yield
    m036.migrate, m036.LAUNCH_AGENTS_DIR, m036._launchctl = saved


@pytest.fixture(scope="session")
def _db_template(tmp_path_factory, _isolate_index_removal):
    """One migrated, empty sessions.db, built once and copied per test.

    Tests used to inherit the developer's already-migrated database, so any
    that touched a migration-created table (attachments, cron_runs, …) passed
    only because real app data happened to be there. A per-test copy of this
    template makes them hermetic without paying for a migration run each time.
    """
    template = tmp_path_factory.mktemp("db-template") / "sessions.db"

    from server.infrastructure import sessions
    from server.migrations import runner

    saved = [(m, m.STORAGE_DIR, m.DB_PATH) for m in (sessions, runner)]
    for mod in (sessions, runner):
        mod.STORAGE_DIR = str(template.parent)
        mod.DB_PATH = str(template)
    # Migration 028 moves files under the data root and the app home. This
    # fixture runs before the per-test pins below, so both are pinned here:
    # the migration must never see the data of the checkout the suite runs in.
    pinned = {
        "WHISPER_HOME": str(tmp_path_factory.mktemp("template-home")),
        "WHISPER_USER_DIR": str(tmp_path_factory.mktemp("template-user")),
        "WHISPER_DATA_DIR": str(tmp_path_factory.mktemp("template-data")),
    }
    before = {name: os.environ.get(name) for name in pinned}
    os.environ.update(pinned)
    try:
        sessions._ensure_db()  # base schema (sessions table)
        runner.run_migrations()  # everything versioned on top of it
    finally:
        for name, value in before.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        for mod, storage_dir, db_path in saved:
            mod.STORAGE_DIR = storage_dir
            mod.DB_PATH = db_path
    return str(template)


@pytest.fixture(autouse=True)
def _isolate_user_root(tmp_path_factory, monkeypatch):
    """Keep every test away from the REAL ~/.whisper.

    user_root() resolves to ~/.whisper whenever WHISPER_HOME is set, so any
    test that flips WHISPER_HOME would otherwise read or (worse) bootstrap
    into the developer's live user data. Pinning WHISPER_USER_DIR to a
    per-test tmp makes that impossible; tests that assert the derivation
    itself delete the variable explicitly and fake $HOME instead."""
    monkeypatch.setenv("WHISPER_USER_DIR", str(tmp_path_factory.mktemp("user-root")))


@pytest.fixture(autouse=True)
def _isolate_user_config(tmp_path_factory, monkeypatch):
    """Give every test its own config user layer.

    config.USER_CONFIG_PATH and LEGACY_CONFIG_PATH are computed at import, during
    collection, before _isolate_user_root pins WHISPER_USER_DIR, so in a dev
    checkout they name the developer's live config.user.json and config.json
    at the repo root. A test that saves the user layer (a Settings write, the
    first-run seed, a model install) would rewrite that file. A test that
    patches the same names itself still wins."""
    import server.infrastructure.config as config

    user = tmp_path_factory.mktemp("user-config")
    monkeypatch.setattr(config, "USER_CONFIG_PATH", str(user / "config.user.json"))
    monkeypatch.setattr(config, "LEGACY_CONFIG_PATH", str(user / "config.json"))
    config._invalidate_cache()
    yield
    config._invalidate_cache()


@pytest.fixture(autouse=True)
def _isolate_app_databases(tmp_path_factory, monkeypatch, _db_template):
    """Give every test its own sessions.db.

    Because those paths are computed at import time, patching WHISPER_HOME or
    storage_root() later has no effect — so a test that writes a chat session,
    a background task, a cost row, a cron run, an attachment or a notification
    puts it in the REAL database of whichever checkout is running the suite.
    The developer then finds phantom rows in their own app (a workflow run
    mirrored as a background task is how this surfaced), and a leaked row can
    make a later test pass or fail for the wrong reason.

    Nine test files already patched some of these by hand. This makes isolation
    the default for all of them, including the tests nobody thought to isolate,
    and for any module added later. A test that patches the same names itself
    still wins: its monkeypatch is applied after this fixture's.

    Unlike the lazy sys.modules lookup below, this imports the modules — a hole
    here means real data loss risk, and a module imported mid-test would slip
    through a sys.modules check.

    The storage dir comes from tmp_path_factory, NOT the test's own tmp_path:
    plenty of tests assert on the exact contents of tmp_path, and an app-storage
    directory appearing inside it breaks them.
    """
    storage = tmp_path_factory.mktemp("app-storage")
    db_path = str(storage / "sessions.db")
    shutil.copyfile(_db_template, db_path)
    for name in _DB_MODULES:
        try:
            mod = importlib.import_module(name)
        except Exception:  # noqa: BLE001 — a missing optional module isn't fatal
            continue
        for attr in ("STORAGE_DIR", "_STORAGE_DIR"):
            if hasattr(mod, attr):
                monkeypatch.setattr(mod, attr, str(storage))
        for attr in ("DB_PATH", "_DB_PATH"):
            if hasattr(mod, attr):
                monkeypatch.setattr(mod, attr, db_path)


# Every module holding an import-time COPY of the workspace-state file paths.
_WS_STATE_MODULES = (
    "server.workspace.paths",
    "server.workspace.state",
)

_WS_STATE_FILES = {
    "WORKSPACE_CONFIG_PATH": "workspace_config.json",
    "RECENT_WORKSPACES_PATH": "recent_workspaces.json",
    "SAVE_LOCATIONS_PATH": "save_locations.json",
}


@pytest.fixture(autouse=True)
def _isolate_workspace_state(tmp_path_factory, monkeypatch):
    """Give every test its own workspace_config.json / recent_workspaces.json /
    save_locations.json.

    Same import-time-copy problem as the databases above, with a sharper edge.
    A test that connects a workspace and then disconnects writes
    ``{"path": null}`` into the REAL config of whichever WHISPER_HOME is in the
    environment, and connecting also pushes its tmp_path into the real recents
    list. When that WHISPER_HOME is an installed app's Application Support
    directory (a dev backend launched with the packaged app's home, which is
    how this surfaced), the suite silently disconnects the user's RUNNING app:
    the frontend keeps rendering its cached tree while every turn assembles the
    tool pool with ws_connected=False, so the workspace tools disappear
    from the catalog with no visible cause.
    """
    ws_state = tmp_path_factory.mktemp("app-workspace-state")
    for name in _WS_STATE_MODULES:
        try:
            mod = importlib.import_module(name)
        except Exception:  # noqa: BLE001 — a missing optional module isn't fatal
            continue
        for attr, filename in _WS_STATE_FILES.items():
            if hasattr(mod, attr):
                monkeypatch.setattr(mod, attr, str(ws_state / filename))


@pytest.fixture(autouse=True)
def _isolate_worktree_sessions(tmp_path_factory, monkeypatch):
    """Keep the agent worktree registry off the real ~/.whisper_cache.

    server/git/worktree_session.py rewrites its persist file on every
    set_session, and the harvest tests enter and leave agent worktrees, so the
    suite used to append hundreds of tmp-path rows to the user's real file.
    """
    from server.git import worktree_session

    cache = tmp_path_factory.mktemp("worktree-sessions")
    monkeypatch.setattr(worktree_session, "_PERSIST_DIR", str(cache))
    monkeypatch.setattr(worktree_session, "_PERSIST_FILE", str(cache / "worktree-sessions.json"))
    monkeypatch.setattr(worktree_session, "_SESSIONS", {})


@pytest.fixture(autouse=True)
def _drop_cached_bedrock_clients():
    """server.chat.infra caches one boto3 bedrock-runtime client per region for
    the whole process. A test whose code path reaches _get_bedrock_client()
    (e.g. POSTing /api/chat, whose endpoint grabs the client before the 409
    guard) leaves a REAL client in that cache; a later test that monkeypatches
    boto3.client never sees its fake because the cache short-circuits client
    creation, and with live AWS credentials the "unit" test silently calls the
    real endpoint. Drop the cache after every test so each builds clients under
    its own patches. Lazy sys.modules lookup: never import the server package
    for tests that don't touch it."""
    yield
    infra = sys.modules.get("server.chat.infra")
    if infra is not None:
        with infra._BEDROCK_CLIENT_LOCK:
            infra._BEDROCK_CLIENTS.clear()
    recall = sys.modules.get("server.memory.recall")
    if recall is not None:
        with recall._RECALL_CLIENT_LOCK:
            recall._RECALL_CLIENTS.clear()


@pytest.fixture(autouse=True)
def _no_live_tool_checks(monkeypatch):
    """A finished local-chat download starts a tool-call check
    (server/models_manager/tool_check.py), which loads the model in llama-server.
    In a unit test that would start a real model server on a fake file, so the
    launch is refused: the check never starts and its live state is dropped, as
    for any launch failure. Tests of the check call run_check themselves. Each
    test also starts with no check marked running."""
    from server.models_manager import tool_check

    def refuse(key):
        raise RuntimeError("no live tool-call checks in unit tests")

    monkeypatch.setattr(tool_check, "_launch", refuse)
    monkeypatch.setattr(tool_check, "_live", {})


@pytest.fixture(autouse=True)
def _no_live_gguf_header_reads(monkeypatch):
    """The memory-fit grade reads a model's GGUF header on Hugging Face
    (server/model_browser/hf_client.py::gguf_file_metadata) when the weights
    are not on disk. In a unit test that read answers as a failed one (None),
    so the grade keeps its flat allowance and no request leaves the test;
    tests of the KV estimate stub the header themselves. Each test also starts
    with an empty shape cache, so one test's header cannot answer the next."""
    from server.model_browser import hf_client, service

    monkeypatch.setattr(hf_client, "gguf_file_metadata", lambda repo_id, filename: None)
    monkeypatch.setattr(service, "_kv_shapes", {})


# Architectures a recent llama.cpp and mlx-lm load (a subset of llama.cpp
# b13465 and mlx-lm 0.32.2), standing in for the installed engines.
ENGINE_LLAMA_ARCHS = frozenset(
    {
        "llama", "qwen2", "qwen3", "qwen3moe", "qwen35", "qwen35moe", "qwen3next",
        "qwen4exp", "gemma", "gemma2", "gemma3", "gemma3n", "gemma4", "mistral3",
        "phi2", "phi3", "phimoe", "deepseek2", "deepseek4", "command-r", "cohere2",
        "granite", "granitemoe", "stablelm", "starcoder2", "mamba", "clip", "bert",
        "t5encoder",
    }
)  # fmt: skip
ENGINE_MLX_ARCHS = frozenset(
    {
        "llama", "mistral", "mistral3", "qwen2", "qwen3", "qwen3_moe", "qwen3_next",
        "qwen3_5", "qwen3_5_moe", "gemma", "gemma2", "gemma3", "gemma3_text", "gemma4",
        "gemma4_text", "phi3", "deepseek_v3", "deepseek_v41", "gpt_oss", "glm4",
    }
)  # fmt: skip


@pytest.fixture(autouse=True)
def _pinned_engine_archs_and_no_live_official_lane(monkeypatch):
    """Discover's architecture gate reads the installed engines
    (server/model_browser/engine_archs.py), and its official lane asks Hugging
    Face for the model makers' repos and their builds. In a unit test the
    engines answer with the fixed lists above, so no test runs the engine probe
    or depends on what this machine has installed, and the official lane finds
    nothing, so no request leaves the test. Tests of those pieces patch in
    their own answers."""
    from server.model_browser import engine_archs, hf_client

    monkeypatch.setattr(engine_archs, "llama_archs", lambda: ENGINE_LLAMA_ARCHS)
    monkeypatch.setattr(engine_archs, "mlx_archs", lambda: ENGINE_MLX_ARCHS)
    monkeypatch.setattr(hf_client, "official_models", lambda query, limit: [])
    monkeypatch.setattr(hf_client, "conversions", lambda base_model, fmt, limit: [])


@pytest.fixture(autouse=True)
def _preview_browser_present(monkeypatch):
    """Every preview tool call first checks that Playwright and Chromium are
    installed (server/preview/capability.py). In a unit test the check
    passes, so no test depends on whether this machine has the browser; tests
    of the refusal patch in a missing browser themselves."""
    from server.preview import capability

    monkeypatch.setattr(capability, "preview_capability_ok", lambda: True)


@pytest.fixture(autouse=True, scope="session")
def _isolate_pricing_overrides(tmp_path_factory):
    """Price every test at the shipped rates only.

    tracker builds _MODEL_PRICING at import, during collection, from
    pricing.example.json overlaid by the developer's own gitignored
    pricing.json, so a stale local override failed the pricing tests. The
    table is refilled in place (tests import it by name) from the example
    file alone, and PRICING_PATH names a file that does not exist. Tests of
    the override itself patch PRICING_PATH and call _load_pricing."""
    from server.costs import tracker

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            tracker, "PRICING_PATH", str(tmp_path_factory.mktemp("pricing") / "pricing.json")
        )
        live = dict(tracker._MODEL_PRICING)
        tracker._MODEL_PRICING.clear()
        tracker._MODEL_PRICING.update(tracker._load_pricing())
        yield
        tracker._MODEL_PRICING.clear()
        tracker._MODEL_PRICING.update(live)


@pytest.fixture(autouse=True)
def _isolate_aws_dir(tmp_path_factory, monkeypatch):
    """Never create folders in the developer's real ~/.aws: AwsCli and
    Python create ~/.aws/cli/cache before they run
    (server/executors/code.py::_aws_cache_paths). Every test gets an ~/.aws
    that does not exist, so nothing is created; tests of the cache folders
    point _AWS_DIR at their own."""
    from server.executors import code

    monkeypatch.setattr(code, "_AWS_DIR", str(tmp_path_factory.mktemp("aws-home") / ".aws"))

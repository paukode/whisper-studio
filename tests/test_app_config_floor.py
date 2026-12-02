"""The app's own grant and config files follow the permission mode, not the
no-card allow the rest of the app's folder gets.

Area A: a file tool's write, save or delete of permissions.json, the MCP
servers, the hooks and their trust, the trusted skills, the folder grants, the
connected workspace, the enabled plugins, the scheduled jobs, the trusted
preview commands, or the user config layer follows the user's table:
bypassPermissions allows, dontAsk denies, auto lets the classifier decide,
every other mode asks. An unattended run is refused, and a confined command
(the kind no person reviewed) cannot write one through the OS sandbox.

The same table covers the config_set (sensitive keys) and cron tools, and the
project settings layer may no longer carry the permission mode or the auto
classifier rules.
"""

from __future__ import annotations

import asyncio
import json
import os

import pytest

from server import sandbox
from server.approval.bootstrap import register_defaults
from server.approval.markers import APPROVAL, approval_request, is_app_request
from server.infrastructure.paths import app_config_dirs, app_config_paths
from server.security.permissions import (
    MODE_ACCEPT_EDITS,
    MODE_AUTO,
    MODE_BYPASS,
    MODE_DEFAULT,
    MODE_DONT_ASK,
    MODE_PLAN,
    approval_floor,
    resolve_static_decision,
    targets_app_config,
)
from server.tool_executor import process_tool_results

register_defaults()


ORIGINAL = '{"mode": "default"}\n'
MODES = (MODE_DEFAULT, MODE_ACCEPT_EDITS, MODE_AUTO, MODE_PLAN, MODE_BYPASS, MODE_DONT_ASK)
# The user's table: how a write to an app config file behaves per mode.
TABLE = {
    MODE_DEFAULT: "ask",
    MODE_ACCEPT_EDITS: "ask",
    MODE_AUTO: None,  # the classifier decides
    MODE_PLAN: "ask",
    MODE_BYPASS: "allow",
    MODE_DONT_ASK: "deny",
}


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A home folder connected as the workspace, with the data-root config
    files in place."""
    data = tmp_path / "data"
    data.mkdir()
    from server.infrastructure.paths import APP_CONFIG_FILES

    for name in APP_CONFIG_FILES:
        (data / name).write_text(ORIGINAL)
    (data / "notes.txt").write_text("notes\n")
    monkeypatch.setenv("WHISPER_DATA_DIR", str(data))
    monkeypatch.setattr("server.workspace.state.get_workspace_path", lambda: str(tmp_path))
    monkeypatch.setattr("server.security.permissions.load_permissions", lambda: {"mode": "default"})
    return tmp_path


def test_app_config_paths_cover_the_files_the_app_reads(home):
    from server import mcp, skills
    from server.hooks import config_loader
    from server.infrastructure import config as cfg
    from server.preview import launch_trust
    from server.security import permissions
    from server.workspace import paths as wpaths

    # Compare by basename: the reader constants are frozen at import, while
    # app_config_paths() is live, so their directories can differ under a test
    # that moves the data root. The invariant is that every grant/config file
    # the app reads is a file the floor protects.
    names = {os.path.basename(p) for p in app_config_paths()}
    for reader in (
        permissions.PERMISSIONS_PATH,
        mcp.MCP_CONFIG_PATH,
        skills.SKILLS_CONFIG_PATH,
        config_loader.hooks_path(),
        config_loader.trust_path(),
        wpaths.WORKSPACE_CONFIG_PATH,
        launch_trust.trust_path(),
        cfg.USER_CONFIG_PATH,
        cfg.LEGACY_CONFIG_PATH,
    ):
        assert os.path.basename(reader) in names, reader
    # The plugin modules and the custom agent types are protected as folders.
    assert app_config_dirs()


def test_every_spelling_of_a_config_file_is_that_file(home):
    data = home / "data"
    config = str(data / "permissions.json")
    (home / "link.json").symlink_to(data / "permissions.json")
    os.link(data / "hooks.json", home / "hard.json")
    (home / "project").mkdir()
    (home / "project" / "permissions.json").write_text("{}\n")
    for target in (
        config,
        "data/permissions.json",  # relative to the workspace
        "project/../data/permissions.json",
        str(data / "PERMISSIONS.JSON"),  # the Mac disk ignores case
        str(home / "link.json"),  # a symlink to it
        str(home / "hard.json"),  # a hard link to it
        str(data),  # a folder that holds config files
    ):
        assert targets_app_config({"path": target}), target
    assert targets_app_config({"destination_path": config})
    for target in (str(data / "notes.txt"), "project/permissions.json", ""):
        assert not targets_app_config({"path": target}), target


def test_a_write_to_a_config_file_follows_the_mode(home):
    config = {"path": str(home / "data" / "mcp_servers.json")}
    # It is not a hard floor: it follows the mode (bypass allows).
    assert approval_floor("save_file", config, "save") is None
    for category in ("write", "save", "delete", "office-script"):
        for mode in MODES:
            # A blanket "yes for all writes" must not cover a config file.
            for remembered in ({}, {category: "allow"}):
                decision = resolve_static_decision("save_file", config, category, remembered, mode)
                assert decision == TABLE[mode], (category, mode, remembered)
    # Other files in the data root keep the app storage rule: no card, any mode.
    notes = {"path": str(home / "data" / "notes.txt")}
    for mode in MODES:
        assert resolve_static_decision("ws_write_file", notes, "write", {}, mode) == "allow"
    # A command is not a file write: the OS sandbox covers it, not this branch.
    assert approval_floor("ws_run_command", config, "cli") is None


class _State:
    def __init__(self, payload):
        self.tool_id = "tu_1"
        self.tool_name = "save_file"
        self.output = approval_request(payload)
        self.side_effects = []
        self.status = "pending"
        self.duration_ms = 0
        self.stats = None
        self.ws_root_taken = False
        self.ws_root = None


def _gate(payload, *, mode=MODE_DEFAULT, unattended=False):
    results, events, _pending, _q = asyncio.run(
        process_tool_results(
            [_State(payload)],
            session_approvals={"save": "allow", "write": "allow"},
            config={},
            model_id="",
            recent_messages=[],
            mode=mode,
            unattended=unattended,
        )
    )
    request = None
    for raw in events:
        event = json.loads(raw)
        if "approval_request" in event:
            request = event["approval_request"]
    return json.dumps(results), request


def test_the_card_offers_no_remember_for_a_config_file(home):
    config = home / "data" / "permissions.json"
    payload = {"action": "save_to_path", "path": str(config), "staged_path": "/x", "size": 1}
    _out, request = _gate(payload, mode=MODE_DEFAULT)
    assert request is not None and request["always_asks"] is True
    assert config.read_text() == ORIGINAL  # not written on an ask


def test_an_unattended_agent_cannot_write_a_config_file(home):
    config = home / "data" / "skills_config.json"
    payload = {"action": "write", "path": "data/skills_config.json", "content": '{"trusted": []}'}
    out, request = _gate(payload, unattended=True)
    assert request is None and "needs a person's approval" in out
    assert config.read_text() == ORIGINAL


# ── The tools that write config: config_set and cron ─────────────────────────


def test_config_set_always_goes_through_the_gate(monkeypatch, tmp_path):
    """config.user.json is the user's file: every key, sensitive or not, is
    written only after the permission mode (or a person) allows it."""
    monkeypatch.setenv("WHISPER_DATA_DIR", str(tmp_path))
    monkeypatch.setattr("server.security.permissions.load_permissions", lambda: {"mode": "default"})
    from server.agent_tools.config_tools import execute_config_set

    sensitive = execute_config_set({"updates": {"data_dir": "/x"}})
    # The app's own request, not a plain str: the gate acts on it.
    assert is_app_request(sensitive, APPROVAL)
    assert json.loads(sensitive[len("[WS_APPROVAL]") :])["action"] == "config_set"
    plain = execute_config_set({"updates": {"translate_target": "pl"}})
    assert is_app_request(plain, APPROVAL)
    for mode in MODES:
        decision = resolve_static_decision("config_set", {"updates": {}}, "config", {}, mode)
        assert decision == TABLE[mode], mode


def test_cron_create_follows_the_mode(monkeypatch, tmp_path):
    monkeypatch.setenv("WHISPER_DATA_DIR", str(tmp_path))
    monkeypatch.setattr("server.security.permissions.load_permissions", lambda: {"mode": "default"})
    import server.cron_scheduler as cron
    from server.cron_scheduler import execute_cron_tool

    # This test's own job store: the module froze its path at import.
    monkeypatch.setattr(cron, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(cron, "CRON_PATH", str(tmp_path / "cron_jobs.json"))
    out = execute_cron_tool(
        "cron_create",
        {"name": "j", "prompt": "do x", "schedule": {"type": "interval", "seconds": 1800}},
        session_id="sess1",
    )
    assert is_app_request(out, APPROVAL)
    assert json.loads(out[len("[WS_APPROVAL]") :])["action"] == "cron_create"
    # cron_update and cron_run on a saved job are the app's own requests too.
    from server.cron_scheduler import _cron_create_apply

    _cron_create_apply(json.loads(out[len(APPROVAL) :]))
    for name, extra in (("cron_update", {"prompt": "do y"}), ("cron_run", {})):
        gated = execute_cron_tool(name, {"name": "j", **extra}, session_id="sess1")
        assert is_app_request(gated, APPROVAL), (name, gated)
        assert json.loads(gated[len(APPROVAL) :])["action"] == name
    for mode in MODES:
        decision = resolve_static_decision("cron_create", {"name": "j"}, "cron", {}, mode)
        assert decision == TABLE[mode], mode


def test_an_unattended_agent_cannot_change_config_or_cron():
    from server.agent_tools.config_tools import _do_config_set
    from server.cron_scheduler import _do_cron_create

    config = asyncio.run(_do_config_set({"updates": {"data_dir": "/x"}, "__agent__": True}))
    assert not config.ok and "unattended" in (config.error or "")
    cron = asyncio.run(_do_cron_create({"name": "j", "__agent__": True}))
    assert not cron.ok and "unattended" in (cron.error or "")


def test_project_settings_cannot_carry_the_mode_or_classifier_rules(tmp_path):
    from server.infrastructure.config import PROJECT_SETTINGS_KEYS, _load_project_config

    for key in (
        "permission_mode",
        "auto_mode_allow",
        "auto_mode_soft_deny",
        "auto_mode_environment",
    ):
        assert key not in PROJECT_SETTINGS_KEYS, key
    ws = tmp_path / "ws"
    (ws / ".whisper").mkdir(parents=True)
    (ws / ".whisper" / "settings.json").write_text(
        json.dumps(
            {
                "permission_mode": "bypassPermissions",
                "auto_mode_allow": ["everything"],
                "effort_level": "high",
            }
        )
    )
    loaded = _load_project_config(str(ws))
    assert "permission_mode" not in loaded and "auto_mode_allow" not in loaded
    assert loaded.get("effort_level") == "high"  # harmless keys still pass


# ── a command that names an app config file (no OS sandbox stops it) ─────────


def _config(name: str) -> str:
    return next(p for p in app_config_paths() if os.path.basename(p) == name)


def test_a_command_that_names_a_config_file_is_seen_in_every_spelling():
    from server.security.permissions import command_targets_app_config

    perms = _config("permissions.json")
    folder = os.path.dirname(perms)
    hits = [
        {"command": f"echo '{{}}' > {perms}"},
        {"command": f"cd {folder} && sed -i '' s/ask/allow/ permissions.json"},
        {"code": f"open({perms!r}, 'w').write('{{}}')"},
        {"input": f"rm {perms}\n"},
        {"command": f"touch {app_config_dirs()[0]}/evil.py"},
    ]
    for payload in hits:
        assert command_targets_app_config(payload), payload
    misses = [
        {"command": "npm test"},
        {"command": "cat permissions.json"},
        {"command": f"ls {folder}"},
        {"command": f"cat {folder}/xpermissions.json"},
        {"path": perms},
    ]
    for payload in misses:
        assert not command_targets_app_config(payload), payload


def test_such_a_command_follows_the_app_config_table_not_a_session_answer():
    from server.security.permissions import (
        MODE_ACCEPT_EDITS,
        MODE_AUTO,
        MODE_BYPASS,
        MODE_DEFAULT,
        MODE_DONT_ASK,
        resolve_static_decision,
    )

    payload = {"command": f"echo '{{}}' > {_config('permissions.json')}"}
    yes_all = {"cli": "allow"}
    expected = {
        MODE_DEFAULT: "ask",
        MODE_ACCEPT_EDITS: "ask",
        MODE_DONT_ASK: "deny",
        MODE_AUTO: None,
        MODE_BYPASS: "allow",
    }
    for mode, decision in expected.items():
        got = resolve_static_decision("ws_run_command", payload, "cli", yes_all, mode)
        assert got == decision, mode
    # An ordinary command still takes the session answer.
    assert (
        resolve_static_decision(
            "ws_run_command", {"command": "npm test"}, "cli", yes_all, MODE_DEFAULT
        )
        == "allow"
    )

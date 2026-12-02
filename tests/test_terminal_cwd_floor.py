"""Where a terminal command runs, and what it may change there.

The user's contract (docs/tut-permissions.html, "The guards that never turn
off"): outside Bypass a change outside the connected workspace and the app's
folders must always ask a person; fail toward asking. In Bypass it runs with
no card (the user's decision of 2026-11-02).

Three holes this pins shut:

1. terminal_run mode="visible" types into the user's own shell. That shell
   runs in whatever folder an earlier call (`cd ~/Documents`) or the user left
   it, ignores the call's cwd, and has no OS write confinement. The rm floor
   used to resolve a relative delete against the workspace, so `rm -rf notes`
   ran in bypass with no card. Now a visible run has no known working
   directory (every relative delete is outside, which asks outside Bypass),
   and every visible run asks a person in every mode but Bypass (the visible-terminal floor; the user's
   rule 2026-10-28: in Bypass the terminal opens and the command runs).
2. A sandbox run's relative cwd was resolved against the server process's own
   folder, while the floor joined it to the workspace. Now one resolver
   (terminal_run.resolve_cwd) feeds both.
3. A confined sandbox shell could write wherever it started (its write root
   was its cwd). Now it writes only in the workspace, its scratch folder and
   temp, wherever it starts; with no workspace, only the scratch folder and
   temp.
"""

import asyncio
import os
import shutil
import tempfile

import pytest

from server.security.permissions import (
    MODE_ACCEPT_EDITS,
    MODE_BYPASS,
    MODE_DEFAULT,
    MODE_DONT_ASK,
    approval_floor,
    resolve_static_decision,
)


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    ws = tmp_path / "project"
    (ws / "web").mkdir(parents=True)
    for target in (
        "server.workspace.state.get_workspace_path",
        "server.workspace.get_workspace_path",
    ):
        monkeypatch.setattr(target, lambda: str(ws))
    monkeypatch.setattr(
        "server.security.permissions.load_permissions",
        lambda: {"mode": MODE_DEFAULT},
    )
    return ws


def _run_payload(command, **extra):
    return {"action": "terminal_run", "command": command, "cwd": "", **extra}


# ── 1. The visible terminal ────────────────────────────────────────────────


def test_the_field_report_a_relative_delete_after_cd_asks_outside_bypass(workspace):
    # Call 1 `cd ~/Documents` moved the visible shell; call 2 deletes there.
    payload = _run_payload("rm -rf notes", mode="visible")
    assert approval_floor("terminal_run", payload, "cli") == "rm"
    for mode in (MODE_DEFAULT, MODE_ACCEPT_EDITS, MODE_DONT_ASK):
        assert resolve_static_decision("terminal_run", payload, "cli", {}, mode) == "ask"
        # A session "Yes, all cli" does not cover it outside Bypass.
        assert resolve_static_decision("terminal_run", payload, "cli", {"cli": "allow"}, mode) == (
            "ask"
        )
    # Nor does a trusted skill script.
    assert (
        resolve_static_decision(
            "terminal_run", payload, "cli", {}, MODE_DEFAULT, auto_allow_trusted=True
        )
        == "ask"
    )

    # The one-call form: the shell is still in the workspace when the call
    # arrives, so only "no known working directory" catches it.
    payload = _run_payload("cd ~/Documents && rm -rf notes", mode="visible")
    assert approval_floor("terminal_run", payload, "cli") == "rm"


def test_a_visible_run_asks_in_every_mode_but_bypass(workspace):
    """Outside Bypass a person approves every visible run, and a "Yes, all
    cli" or a trusted skill never stands in for them. In Bypass it runs."""
    for command in ("npm test", "ls", "touch ~/x", f"rm -rf {workspace / 'web'}"):
        payload = _run_payload(command, mode="visible")
        for mode in (MODE_DEFAULT, MODE_ACCEPT_EDITS, MODE_DONT_ASK):
            assert approval_floor("terminal_run", payload, "cli", mode) is not None, command
            assert resolve_static_decision("terminal_run", payload, "cli", {}, mode) == "ask"

        def decide(**kw):
            return resolve_static_decision("terminal_run", payload, "cli", **kw)  # noqa: B023

        assert decide(session_approvals={"cli": "allow"}, mode=MODE_DEFAULT) == "ask", command
        assert decide(session_approvals={}, mode=MODE_DEFAULT, auto_allow_trusted=True) == "ask"
        assert approval_floor("terminal_run", payload, "cli", MODE_BYPASS) is None, command
        assert decide(session_approvals={}, mode=MODE_BYPASS) == "allow", command
    # An absolute delete inside the workspace is inside for the rm floor; the
    # visible-terminal floor is what asks for it outside Bypass.
    inside = _run_payload(f"rm -rf {workspace / 'web'}", mode=" visible ")
    assert approval_floor("terminal_run", inside, "cli") == "visible-terminal"


def test_a_visible_delete_runs_in_bypass(workspace):
    # The user's decision of 2026-11-02 (replaces "asks even in bypass"):
    # Bypass lifts the rm floor, so a delete in the visible shell runs.
    payload = _run_payload("rm -rf dist", mode="visible")
    assert approval_floor("terminal_run", payload, "cli") == "rm"
    assert approval_floor("terminal_run", payload, "cli", MODE_BYPASS) is None
    assert resolve_static_decision("terminal_run", payload, "cli", {}, MODE_BYPASS) == "allow"


def test_a_sandbox_run_still_follows_the_mode(workspace):
    payload = _run_payload("npm test")
    assert approval_floor("terminal_run", payload, "cli") is None
    assert resolve_static_decision("terminal_run", payload, "cli", {}, MODE_BYPASS) == "allow"
    payload = _run_payload("rm -rf web/dist")
    assert approval_floor("terminal_run", payload, "cli") is None


def test_an_unattended_agent_cannot_type_into_the_visible_terminal():
    from server.executors.terminal_run import do_terminal_run

    ok, msg = asyncio.run(do_terminal_run({"command": "ls", "mode": "visible", "__agent__": True}))
    assert not ok
    assert "unattended" in msg


# ── 2. One working directory for the floor and the run ─────────────────────


def _capture_sandbox_run(monkeypatch):
    seen = {}

    async def fake_run_hidden(command, cwd=None, timeout=None, **kw):
        seen.update(cwd=cwd)
        return {"exit_code": 0, "output": "ok", "timed_out": False}

    monkeypatch.setattr("server.terminal.run_hidden", fake_run_hidden)
    return seen


def test_a_relative_cwd_is_the_workspaces_not_the_servers(workspace, tmp_path, monkeypatch):
    from server.executors.terminal_run import do_terminal_run

    # The server process's own folder also has a "web" folder (the packaged
    # backend runs from inside the app bundle, a source install from the repo).
    server_dir = tmp_path / "server_process"
    (server_dir / "web").mkdir(parents=True)
    monkeypatch.chdir(server_dir)
    seen = _capture_sandbox_run(monkeypatch)

    assert asyncio.run(do_terminal_run({"command": "ls", "cwd": "web"}))[0]
    assert seen["cwd"] == str(workspace / "web")
    assert approval_floor("terminal_run", _run_payload("rm -rf build", cwd="web"), "cli") is None


def test_a_missing_cwd_falls_back_for_the_floor_too(workspace, monkeypatch):
    from server.executors.terminal_run import do_terminal_run

    seen = _capture_sandbox_run(monkeypatch)
    assert asyncio.run(do_terminal_run({"command": "ls", "cwd": "missing"}))[0]
    assert seen["cwd"] == str(workspace)
    # The run starts in the workspace, so ../notes is its parent's: outside.
    # Read against the missing folder it would have looked inside.
    payload = _run_payload("rm -rf ../notes", cwd="missing")
    assert approval_floor("terminal_run", payload, "cli") == "rm"


def test_with_no_workspace_a_relative_cwd_starts_at_home(monkeypatch):
    from server.executors.terminal_run import resolve_cwd

    monkeypatch.setattr("server.workspace.state.get_workspace_path", lambda: None)
    assert resolve_cwd("web", None) == os.path.expanduser("~")
    assert approval_floor("terminal_run", _run_payload("rm -rf build", cwd="web"), "cli") == "rm"


# ── 3. A confined shell writes only in the workspace ───────────────────────


# ── ws_run_command: the card and the floor read the tracked cwd ────────────


def test_a_ws_run_command_payload_names_the_tracked_cwd(workspace, tmp_path, monkeypatch):
    import json

    from server import cwd_tracker
    from server.workspace import executors

    elsewhere = tmp_path / "Documents"
    elsewhere.mkdir()
    monkeypatch.setattr(executors, "get_workspace_path", lambda: str(workspace))
    cwd_tracker.update_cwd("s-cwd", str(elsewhere))
    try:
        out = executors._exec_ws_run_command(
            {"command": "rm -rf notes", "__session_id__": "s-cwd"}, [], []
        )
        payload = json.loads(out[len("[WS_APPROVAL]") :])
        assert payload["cwd"] == str(elsewhere)
        assert approval_floor("ws_run_command", payload, "cli") == "rm"
    finally:
        cwd_tracker.clear_session("s-cwd")

    # A session that never moved names the workspace, and a delete there
    # follows the mode.
    out = executors._exec_ws_run_command({"command": "rm -rf web", "__session_id__": "s2"}, [], [])
    payload = json.loads(out[len("[WS_APPROVAL]") :])
    assert payload["cwd"] == str(workspace)
    assert approval_floor("ws_run_command", payload, "cli") is None

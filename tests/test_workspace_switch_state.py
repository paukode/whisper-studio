"""A session's shell cwd belongs to the session, not to the folder the UI shows.

A session works in its own folder (server/workspace/state.py
bind_session_folder), so connecting another folder in the UI, or
disconnecting, must not reset the cwd of any session: a session running in
the background would otherwise lose its `cd` mid-turn. Task worktrees are not
state of this kind: git holds them per repository (tests/test_worktree_lookup.py).
"""

import os

import server.cwd_tracker as cwd_tracker
import server.workspace.state as state
from server.cwd_tracker import get_cwd, update_cwd
from server.workspace.state import connect_workspace


def _isolate_config(monkeypatch, tmp_path):
    """Point config + recents at tmp so connect_workspace never touches real state."""
    monkeypatch.setattr(state, "WORKSPACE_CONFIG_PATH", str(tmp_path / "workspace.json"))
    monkeypatch.setattr(state, "RECENT_WORKSPACES_PATH", str(tmp_path / "recent.json"))


def _reset_registries():
    cwd_tracker._session_cwd.clear()


def test_a_switch_keeps_every_session_cwd(monkeypatch, tmp_path):
    _isolate_config(monkeypatch, tmp_path)
    _reset_registries()

    ws_a = tmp_path / "ws_a"
    ws_b = tmp_path / "ws_b"
    ws_a.mkdir()
    ws_b.mkdir()

    real_a = connect_workspace(str(ws_a))
    update_cwd("sess1", real_a)

    real_b = connect_workspace(str(ws_b))
    assert real_b != real_a
    # sess1 works in A whatever the UI shows: its cwd stays.
    assert get_cwd("sess1", real_b) == real_a


def test_reconnect_same_path_keeps_state(monkeypatch, tmp_path):
    # Reconnecting to the SAME workspace is not a switch — live session state
    # (cwd within the workspace) must survive.
    _isolate_config(monkeypatch, tmp_path)
    _reset_registries()

    ws = tmp_path / "ws"
    ws.mkdir()
    real = connect_workspace(str(ws))

    sub = ws / "src"
    sub.mkdir()
    update_cwd("sess1", str(sub))

    # Reconnect to the same realpath.
    connect_workspace(str(ws))
    assert get_cwd("sess1", real) == str(sub)  # unchanged


def test_a_disconnect_keeps_every_session_cwd(monkeypatch, tmp_path):
    _isolate_config(monkeypatch, tmp_path)
    _reset_registries()

    ws_a = tmp_path / "ws_a"
    ws_a.mkdir()
    real_a = connect_workspace(str(ws_a))
    update_cwd("sess1", real_a)

    import asyncio

    from server.workspace.routes.connection import ws_disconnect

    asyncio.run(ws_disconnect())

    assert get_cwd("sess1", str(tmp_path)) == real_a


def test_initial_connect_does_not_crash_with_no_prior_config(monkeypatch, tmp_path):
    # First-ever connect (no config file, previous path is None) must not be
    # treated as a switch and must not raise.
    _isolate_config(monkeypatch, tmp_path)
    _reset_registries()

    ws = tmp_path / "ws"
    ws.mkdir()
    # Seed state that a spurious reset would wipe; initial connect must leave it.
    update_cwd("sess1", str(ws))

    real = connect_workspace(str(ws))
    assert real == os.path.realpath(str(ws))
    # No switch happened (previous was None) → seeded state survives.
    assert get_cwd("sess1", str(ws)) == str(ws)

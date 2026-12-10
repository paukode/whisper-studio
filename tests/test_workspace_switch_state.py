"""Switching workspaces must drop state scoped to the old workspace.

`connect_workspace` used to clear only the undo copies. The per-session cwd
(`server.cwd_tracker`) survived the switch, so after moving to a new
workspace read-only commands kept running in the OLD folder. These tests pin
that a real switch resets it, while the initial connect / reconnect to the
same path leaves it alone. Task worktrees are not state of this kind: git
holds them per repository (tests/test_worktree_lookup.py).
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


def test_switch_clears_session_cwd(monkeypatch, tmp_path):
    _isolate_config(monkeypatch, tmp_path)
    _reset_registries()

    ws_a = tmp_path / "ws_a"
    ws_b = tmp_path / "ws_b"
    ws_a.mkdir()
    ws_b.mkdir()

    # Initial connect to A.
    real_a = connect_workspace(str(ws_a))

    # Seed per-session cwd (pointing into A).
    update_cwd("sess1", real_a)
    assert get_cwd("sess1", str(ws_b)) == real_a  # persisted before the switch

    # Switch to B — an actual workspace change.
    real_b = connect_workspace(str(ws_b))
    assert real_b != real_a

    # Per-session cwd is cleared: get_cwd falls back to the passed default
    # (the new workspace), NOT the stale A path.
    assert get_cwd("sess1", real_b) == real_b
    assert get_cwd("sess1", real_b) != real_a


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


def test_disconnect_then_connect_a_different_workspace_clears_state(monkeypatch, tmp_path):
    """Report item #9: connect_workspace's switch check requires a truthy
    `previous` path. Disconnecting nulls that path out FIRST, so reconnecting
    to a different workspace afterward used to see `previous=None` and skip
    the clear entirely — a stale cwd from the disconnected workspace kept
    resolving commands there even after moving to an unrelated one."""
    _isolate_config(monkeypatch, tmp_path)
    _reset_registries()

    ws_a = tmp_path / "ws_a"
    ws_b = tmp_path / "ws_b"
    ws_a.mkdir()
    ws_b.mkdir()

    real_a = connect_workspace(str(ws_a))
    update_cwd("sess1", real_a)

    import asyncio

    from server.workspace.routes.connection import ws_disconnect

    asyncio.run(ws_disconnect())

    real_b = connect_workspace(str(ws_b))
    assert real_b != real_a
    assert get_cwd("sess1", real_b) == real_b  # not the stale A path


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

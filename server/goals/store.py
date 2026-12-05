"""A session's goal and its state: the file goal.json in the session's folder
(server/infrastructure/session_paths.py).

A goal is 1:1 with a session. The file holds the goal text and a small state
with the live counters and the last verdict:

    {"goal": str,
     "state": {"active": bool, "consecutive_blocks": int, "total_evals": int,
               "last_verdict": str, "last_feedback": str, "set_at": iso8601}}

It goes with the session's folder when the session is deleted.
"""

from __future__ import annotations

import json
import os

from server.infrastructure import session_paths

GOAL_FILE = "goal.json"

_EMPTY_STATE = {
    "active": False,
    "consecutive_blocks": 0,
    "total_evals": 0,
    "last_verdict": "",
    "last_feedback": "",
    "set_at": "",
}


def _read(session_id: str) -> dict:
    """The stored goal file as ``{"goal": str, "state": {...}}``. A session
    with no goal file has no goal; a file that does not parse raises."""
    folder = session_paths.existing(session_id, "")
    path = os.path.join(folder, GOAL_FILE) if folder else ""
    if not path or not os.path.isfile(path):
        return {"goal": "", "state": dict(_EMPTY_STATE)}
    with open(path, encoding="utf-8") as f:
        stored = json.load(f)
    return {
        "goal": str(stored.get("goal") or ""),
        "state": {**_EMPTY_STATE, **(stored.get("state") or {})},
    }


def _write(session_id: str, goal: str, state: dict) -> None:
    path = os.path.join(session_paths.session_dir(session_id), GOAL_FILE)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"goal": goal, "state": state}, f, indent=2)
    os.replace(tmp, path)


def _load_state(session_id: str) -> dict:
    return _read(session_id)["state"]


def get_goal(session_id: str) -> dict:
    """Return ``{"goal": str, "state": {...}}`` for a session (empty if none)."""
    return _read(session_id)


def set_goal(session_id: str, goal: str, *, set_at: str = "") -> dict:
    """Set (or replace) a session's goal and reset its state to a fresh active
    goal. ``set_at`` is an ISO timestamp supplied by the caller (the store never
    reads the clock, keeping it deterministic for tests). A session that is
    not stored yet gets its folder now, so a goal set on an empty session is
    kept."""
    goal = (goal or "").strip()
    state = dict(_EMPTY_STATE)
    if goal:
        state.update(active=True, set_at=set_at)
    _write(session_id, goal, state)
    return {"goal": goal, "state": state}


def clear_goal(session_id: str) -> None:
    if session_paths.existing(session_id, ""):
        _write(session_id, "", dict(_EMPTY_STATE))


def _save_state(session_id: str, state: dict) -> None:
    if session_paths.existing(session_id, ""):
        _write(session_id, _read(session_id)["goal"], state)


def record_block(session_id: str, verdict: str, feedback: str) -> int:
    """A gate block occurred: bump both counters, stash the verdict, return the
    new consecutive-block count."""
    state = _load_state(session_id)
    state["consecutive_blocks"] = int(state.get("consecutive_blocks", 0)) + 1
    state["total_evals"] = int(state.get("total_evals", 0)) + 1
    state["last_verdict"] = verdict
    state["last_feedback"] = feedback
    _save_state(session_id, state)
    return state["consecutive_blocks"]


def record_pass(session_id: str, verdict: str, feedback: str = "") -> None:
    """The gate allowed the turn to end: bump total_evals, record the verdict,
    and if the goal was achieved deactivate it. consecutive_blocks stays (it is
    reset per new user turn, not per pass)."""
    state = _load_state(session_id)
    state["total_evals"] = int(state.get("total_evals", 0)) + 1
    state["last_verdict"] = verdict
    if feedback:
        state["last_feedback"] = feedback
    if verdict == "achieved":
        state["active"] = False
    _save_state(session_id, state)


def record_not_checked(session_id: str, reason: str) -> None:
    """The judge could not run or could not be understood: keep the goal
    active, record the reason, and count it neither as a block nor as an
    evaluation."""
    state = _load_state(session_id)
    state["last_verdict"] = "not_checked"
    state["last_feedback"] = reason
    _save_state(session_id, state)


def reset_for_new_turn(session_id: str) -> None:
    """Every new user turn zeroes the consecutive-block counter so the cap is
    per-turn, not per-session (Claude Code parity)."""
    state = _load_state(session_id)
    if state.get("consecutive_blocks"):
        state["consecutive_blocks"] = 0
        _save_state(session_id, state)


def is_active(session_id: str) -> bool:
    g = get_goal(session_id)
    return bool(g["goal"]) and bool(g["state"].get("active"))


# ── Quality gates (shell commands that must exit 0 before the judge runs) ────
#
# Stored on goal_state["gates"] as [{"command": str, "failures": int}, ...].
# They survive /resume and compaction with the goal, and are cleared with it.


def get_gates(session_id: str) -> list[dict]:
    gates = _load_state(session_id).get("gates")
    if not isinstance(gates, list):
        return []
    out = []
    for g in gates:
        if isinstance(g, dict) and str(g.get("command") or "").strip():
            out.append({"command": str(g["command"]), "failures": int(g.get("failures") or 0)})
    return out


def add_gate(session_id: str, command: str) -> list[dict]:
    command = (command or "").strip()
    state = _load_state(session_id)
    gates = get_gates(session_id)
    if command and command not in {g["command"] for g in gates}:
        gates.append({"command": command, "failures": 0})
    state["gates"] = gates
    _save_state(session_id, state)
    return gates


def remove_gate(session_id: str, index: int) -> list[dict]:
    """Remove the gate at 1-based ``index``; out-of-range is a no-op."""
    state = _load_state(session_id)
    gates = get_gates(session_id)
    if 1 <= index <= len(gates):
        gates.pop(index - 1)
    state["gates"] = gates
    _save_state(session_id, state)
    return gates


def clear_gates(session_id: str) -> None:
    state = _load_state(session_id)
    state["gates"] = []
    _save_state(session_id, state)


def record_gate_results(session_id: str, results: dict[str, bool]) -> list[dict]:
    """Bump the failure counter of every gate that failed, reset the ones that
    passed. Returns the updated list."""
    state = _load_state(session_id)
    gates = get_gates(session_id)
    for g in gates:
        passed = results.get(g["command"])
        if passed is True:
            g["failures"] = 0
        elif passed is False:
            g["failures"] = int(g.get("failures") or 0) + 1
    state["gates"] = gates
    _save_state(session_id, state)
    return gates


def pause_goal(session_id: str, reason: str = "") -> None:
    """Deactivate the goal without clearing it (an exhausted gate, a cap)."""
    state = _load_state(session_id)
    state["active"] = False
    state["last_verdict"] = "paused"
    if reason:
        state["last_feedback"] = reason
    _save_state(session_id, state)

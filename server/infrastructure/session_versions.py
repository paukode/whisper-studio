"""The versions of a chat: edit, regenerate, delete and switch.

A chat row has a stable ``id`` (server/infrastructure/session_store.py
stamp_ids). When the user edits or regenerates the last user message, the
rows from that message to the end are not lost: they are kept as an earlier
version of that place in the chat, and the user can switch back to them.
The session's file holds the active path only, so search, export and a
branch of the session see that path alone. The other versions live in the
session's versions file (session_paths.versions_file):

    {"forks": {"<parent row id or __root__>": {
        "order": ["<head id>", ...],          every version, oldest first
        "selected": "<head id>",              the version in the active path
        "tails": {"<head id>": {"rows": [...], "writes": [<seq>, ...]}}}}}

A fork is keyed by the id of the row just before the versioned user row
(``__root__`` when that row is the first one). ``tails`` holds the versions
that are not in the active path: all their rows, from the head user row to
the end (backend rows too), and the rewind entries undone when the version
was put away (server/workspace/rewind.py), which a switch back redoes,
oldest first. A fork inside a stored version stays in the same ``forks``
table: row ids are unique.

This module is the logic on rows and the versions file. The HTTP routes, the
stop of running work and the locks are in session_versions_routes.py.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import threading
from dataclasses import dataclass, field
from datetime import datetime

from server.infrastructure import session_paths

log = logging.getLogger("whisper-studio")

ROOT = "__root__"
OPS = ("edit", "delete", "delete_reply", "switch")

# File writes with a rewind entry: their undo is the entry's, never a block.
RECORDED_WRITES = frozenset({"Write.replace", "Write.create", "Edit", "NotebookEdit"})
# Mutating tools whose change is the chat's own state, not a change outside
# the chat that an edit could leave behind: the session's task list, a plan
# in the side pane, a notification already shown, and AwsRead, which only
# reads (it is in the agents' write list so that a read-only agent does not
# reach AWS at all).
_CHAT_STATE_TOOLS = frozenset({"Tasks", "Plan", "Notify", "AwsRead"})
# Mutating tools that hand the work to an agent, a team or a workflow: their
# file writes are recorded like the chat's own and are undone, but their
# commands and other changes are not.
DELEGATING_TOOLS = frozenset({"Agent", "Team.create", "Skill.run", "Workflow.run"})


class VersionsError(Exception):
    """An operation that cannot run; ``status`` is the HTTP status."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


# ── the versions file ────────────────────────────────────────────────────────

_write_lock = threading.Lock()


def read_sidecar(session_id: str) -> dict:
    """The versions of the session. A session with no file has none."""
    path = session_paths.versions_file(session_id)
    if path is None or not os.path.isfile(path):
        return {"forks": {}}
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict) or not isinstance(data.get("forks"), dict):
        raise ValueError(f"{path} holds no versions table")
    return data


def write_sidecar(session_id: str, data: dict) -> None:
    """Write the versions of the session, atomically. A table with no fork
    removes the file."""
    folder = session_paths.session_dir(session_id)
    path = os.path.join(folder, session_paths.VERSIONS_FILE)
    with _write_lock:
        if not data.get("forks"):
            if os.path.exists(path):
                os.remove(path)
            return
        tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)


def stored_rows(sidecar: dict) -> list:
    """Every row of every version that is not in the active path."""
    rows: list = []
    for fork in sidecar.get("forks", {}).values():
        for tail in (fork.get("tails") or {}).values():
            rows.extend(tail.get("rows") or [])
    return rows


# ── rows ─────────────────────────────────────────────────────────────────────


def index_of(history: list, row_id: str) -> int:
    for i, row in enumerate(history):
        if isinstance(row, dict) and row.get("id") == row_id:
            return i
    raise VersionsError("That message is not in the chat.", status=404)


def last_user_index(history: list) -> int | None:
    for i in range(len(history) - 1, -1, -1):
        row = history[i]
        if isinstance(row, dict) and row.get("role") == "user":
            return i
    return None


def parent_key(history: list, i: int) -> str:
    """The fork key of the row at ``i``: the id of the row before it."""
    if i == 0:
        return ROOT
    parent = history[i - 1].get("id")
    if not isinstance(parent, str) or not parent:
        raise VersionsError("The message before this one has no id.", status=409)
    return parent


def cut_time(row: dict, before: dict | None = None) -> datetime:
    """When the turns from ``row`` on began: the row's time, or the time of
    the row ``before`` it when that is later. A message sent into a running
    turn has the time it was typed, but it joins the chat only when the
    model reads it, after the reply part before it (whose row has the time
    it was committed). The writes of that part stay."""
    from server.workspace.rewind import parse_time

    stamp = row.get("timestamp")
    if not isinstance(stamp, str):
        raise VersionsError("That message has no time.", status=409)
    try:
        cut = parse_time(stamp)
    except ValueError as e:
        raise VersionsError(f"That message has no valid time: {stamp}", status=409) from e
    earlier = before.get("timestamp") if isinstance(before, dict) else None
    if isinstance(earlier, str):
        try:
            cut = max(cut, parse_time(earlier))
        except ValueError:
            pass
    return cut


def fork_index(history: list, sidecar: dict) -> dict:
    """The version switchers of the active path: for each head of each fork
    whose parent row is in the active path (or is the start), its place in
    the order (1-based), the count and every head, oldest first."""
    in_path = {row.get("id") for row in history if isinstance(row, dict)}
    out: dict = {}
    for key, fork in sidecar.get("forks", {}).items():
        if key != ROOT and key not in in_path:
            continue
        order = list(fork.get("order") or [])
        for pos, head in enumerate(order, start=1):
            out[head] = {"pos": pos, "count": len(order), "siblings": order}
    return out


# ── the plan of one operation ────────────────────────────────────────────────


@dataclass
class Plan:
    """What one operation takes out of the chat and what it puts in."""

    op: str
    index: int  # the row the cut starts at (the head; for delete_reply the row after it)
    key: str  # the fork key of the head row
    head: dict  # the user row the operation names
    cut: datetime  # writes of the chat turn at or after this time are the removed turns'
    removed: list = field(default_factory=list)
    target: str | None = None  # the version a switch or a delete makes active
    target_rows: list = field(default_factory=list)
    target_writes: list = field(default_factory=list)


def _order_with(fork: dict, head: str) -> list:
    """The fork's order as ``_tidy`` leaves it with ``head`` active."""
    tails = fork.get("tails") or {}
    order = [h for h in fork.get("order") or [] if h == head or h in tails]
    return order if head in order else [*order, head]


def _nearest(order: list, head: str, tails: dict) -> str | None:
    """The version a delete makes active: the previous one in the order,
    else the next one."""
    at = order.index(head)
    for candidate in [*reversed(order[:at]), *order[at + 1 :]]:
        if candidate in tails:
            return candidate
    return None


def plan(history: list, sidecar: dict, op: str, row_id: str, to_head: str | None = None) -> Plan:
    """Check the operation and say what it does. Changes nothing."""
    if op not in OPS:
        raise VersionsError(f"Unknown operation: {op}")
    if not isinstance(row_id, str) or not row_id:
        raise VersionsError("row_id is required.")
    i = index_of(history, row_id)
    head = history[i]
    if head.get("role") != "user":
        raise VersionsError("That message is not a user message.")
    key = parent_key(history, i)
    fork = sidecar.get("forks", {}).get(key)
    if op != "switch" and i != last_user_index(history):
        raise VersionsError("Only the last user message can be changed.", status=409)
    cut = cut_time(head, history[i - 1] if i else None)
    if op == "delete_reply":
        removed = history[i + 1 :]
        if not removed:
            raise VersionsError("There is no reply after that message.", status=409)
        return Plan(op, i + 1, key, head, cut, removed)
    out = Plan(op, i, key, head, cut, history[i:])
    if op == "switch":
        tails = (fork or {}).get("tails") or {}
        if not fork or row_id not in (fork.get("order") or []) or row_id in tails:
            raise VersionsError("That message has no other versions.", status=409)
        if not isinstance(to_head, str) or to_head == row_id or to_head not in tails:
            raise VersionsError("That version is not kept for this message.", status=404)
        out.target = to_head
    elif op == "delete" and fork:
        # The head can be missing from the order (an edit whose new row was
        # never saved): it is the newest version then, as the operation
        # leaves the order.
        out.target = _nearest(_order_with(fork, row_id), row_id, fork.get("tails") or {})
    if out.target is not None:
        tail = fork["tails"][out.target]
        out.target_rows = list(tail.get("rows") or [])
        out.target_writes = list(tail.get("writes") or [])
    return out


# ── tool calls that cannot be undone ─────────────────────────────────────────


def _detail(tool_input: dict) -> tuple[str, str | None]:
    """What a call acted on, for the list: its command or its path."""
    command = tool_input.get("command")
    if isinstance(command, str) and command.strip():
        text = " ".join(command.split())
        return (text[:117] + "...") if len(text) > 120 else text, None
    for key in ("path", "file_path", "notebook_path", "name", "title"):
        value = tool_input.get(key)
        if isinstance(value, str) and value:
            return value, value if "path" in key else None
    return "", None


def _steps(name: str, tool_input: dict) -> list[str]:
    """The handler step ids of a call: a Steps tool (Browser) lists them in
    its input (server/tool_surface.py steps_of); every other tool is its own
    one step."""
    from server import tool_surface

    if not tool_surface.is_steps(name):
        return [name]
    try:
        return [step for step, _given in tool_surface.steps_of(name, tool_input)]
    except tool_surface.ToolInputError:
        # A call that is not a list of steps was refused before any step ran.
        return []


def changes_state(name: str, tool_input: dict) -> bool:
    """Whether a call of ``name`` changed state that no rewind entry covers:
    the server's list of mutating tools (server/agents/config.py), less the
    recorded file writes and the chat's own state, and less a Bash command
    the read-only classifier accepts. A Steps tool changes state when one of
    its steps does."""
    from server.agents.config import _is_write_tool

    if name in RECORDED_WRITES or name in _CHAT_STATE_TOOLS:
        return False
    if name == "Bash":
        from server.workspace.read_only import _is_read_only_command

        command = tool_input.get("command")
        return not (isinstance(command, str) and _is_read_only_command(command.strip()))
    return any(_is_write_tool(step) for step in _steps(name, tool_input))


def tool_blocks(rows: list, side: str, recorded_ids: set[str]) -> list[dict]:
    """The calls in ``rows`` whose changes cannot be undone (``side``
    "undo") or made again (``side`` "redo"). A recorded file write that ran
    or was stopped but has no rewind entry (a write from before the store,
    or one stopped part way) cannot be undone either. ``recorded_ids`` are
    the tool_use ids that have an entry."""
    out = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        for call in row.get("toolUse") or []:
            if not isinstance(call, dict) or call.get("status") == "pending":
                continue
            name = str(call.get("toolName") or "")
            tool_input = call.get("input") if isinstance(call.get("input"), dict) else {}
            detail, path = _detail(tool_input)
            label = f"{name}: {detail}" if detail else name
            if name in RECORDED_WRITES:
                status = call.get("status")
                if side == "undo" and call.get("toolId") not in recorded_ids:
                    reason = None
                    if status == "complete" and not call.get("isError"):
                        reason = "no undo copy was kept for this change"
                    elif status == "stopped":
                        reason = "the write was stopped and can have changed the file"
                    if reason:
                        item = {"label": label, "reason": reason}
                        out.append({**item, "path": path} if path else item)
                continue
            if not changes_state(name, tool_input):
                continue
            delegated = name in DELEGATING_TOOLS
            if side == "undo":
                if name == "Bash":
                    reason = "a command cannot be undone"
                elif delegated:
                    reason = (
                        "its file changes are undone, but its commands and other "
                        "changes cannot be undone"
                    )
                else:
                    reason = "the changes of this tool cannot be undone"
            else:
                if name == "Bash":
                    reason = "a command is not run again"
                elif delegated:
                    reason = (
                        "its file changes are made again, but its commands and other "
                        "changes are not"
                    )
                else:
                    reason = "the changes of this tool are not made again"
            item = {"label": label, "reason": reason}
            out.append({**item, "path": path} if path else item)
    return out


# ── the change one operation makes ───────────────────────────────────────────


@dataclass
class Change:
    """What an operation does, worked out before anything changes: the new
    active path and versions table, and the work on disk."""

    history: list
    sidecar: dict
    undo: list = field(default_factory=list)  # entries, newest first
    redo: list = field(default_factory=list)  # entries, oldest first
    skipped: list = field(default_factory=list)  # blocked items of the writes left as they are
    drop: list = field(default_factory=list)  # rewind entries removed for good
    forget: list = field(default_factory=list)  # call ids whose edit records go
    tail: tuple[str, str] | None = None  # (fork key, head) of the version put away


def _owned_seqs(sidecar: dict) -> set[int]:
    """The rewind entries the stored versions own: the writes undone when
    each was put away, and those left on disk then."""
    seqs: set[int] = set()
    for fork in sidecar.get("forks", {}).values():
        for tail in (fork.get("tails") or {}).values():
            seqs.update(tail.get("writes") or [])
            seqs.update(tail.get("kept") or [])
    return seqs


def _take_nested(rows: list, sidecar: dict) -> tuple[list, list]:
    """Take out of ``sidecar`` the forks inside ``rows`` (and inside their
    versions, all the way down). Returns (every row that goes, the rewind
    entries of the versions that go)."""
    gone = list(rows)
    seqs: list = []
    ids = [row.get("id") for row in rows if isinstance(row, dict)]
    forks = sidecar.get("forks", {})
    while ids:
        fork = forks.pop(ids.pop(), None)
        if not fork:
            continue
        for tail in (fork.get("tails") or {}).values():
            tail_rows = tail.get("rows") or []
            gone.extend(tail_rows)
            ids.extend(r.get("id") for r in tail_rows if isinstance(r, dict))
            seqs.extend(tail.get("writes") or [])
            seqs.extend(tail.get("kept") or [])
    return gone, seqs


def _tidy(fork: dict, active: str) -> None:
    """Keep in the order only the versions that exist: the active one and
    the stored ones. An edit names its new head before the client saves it,
    so a head whose turn was never sent is dropped here."""
    fork.setdefault("tails", {})
    fork["order"] = _order_with(fork, active)
    fork["selected"] = active


def prepare(
    session_id: str, history: list, sidecar: dict, p: Plan, new_head_id: str | None = None
) -> Change:
    """Work out the change of the plan. ``sidecar`` is changed in place
    into the new versions table; nothing on disk changes. An edit names the
    id of its new head in ``new_head_id`` (the route checks it). The undo takes the
    writes of the removed turns (rewind.cut_entries): never those of a call
    in a row that stays, of a run that began before the cut, or of another
    stored version."""
    from server.workspace import rewind
    from server.workspace.edits import call_ids

    keep_ids = call_ids(history[: p.index])
    candidates = rewind.cut_entries(session_id, p.cut, keep_ids, _owned_seqs(sidecar))
    disk = rewind.Disk()
    undo, skipped_undo = rewind.plan_undo(session_id, candidates, disk)
    redo, skipped_redo = [], []
    if p.target is not None:
        redo, skipped_redo = rewind.plan_redo(session_id, p.target_writes, disk)
    change = Change(
        history=history[: p.index],
        sidecar=sidecar,
        undo=undo,
        redo=redo,
        skipped=[rewind.blocked_item(e, why) for e, why in skipped_undo + skipped_redo],
    )
    forks = sidecar.setdefault("forks", {})
    fork = forks.get(p.key)
    head_id = p.head["id"]
    kept_tail = {
        "rows": p.removed,
        "writes": [e["seq"] for e in reversed(undo)],
        "kept": [e["seq"] for e, _why in skipped_undo],
    }

    if p.op in ("edit", "switch"):
        if p.op == "edit" and fork is None:
            fork = forks[p.key] = {"order": [], "tails": {}}
        _tidy(fork, head_id)
        fork["tails"][head_id] = kept_tail
        change.tail = (p.key, head_id)
        if p.op == "edit":
            # The preview names no new head: the order then shows the rest.
            if new_head_id:
                fork["order"].append(new_head_id)
                fork["selected"] = new_head_id
        else:
            change.history = history[: p.index] + p.target_rows
            del fork["tails"][p.target]
            fork["selected"] = p.target
        return change

    # delete and delete_reply remove the rows for good.
    gone, nested = _take_nested(p.removed, sidecar)
    change.drop = kept_tail["writes"] + kept_tail["kept"] + nested
    change.forget = sorted(call_ids(gone))
    if p.op == "delete" and fork is not None:
        _tidy(fork, head_id)
        fork["order"] = [h for h in fork["order"] if h != head_id]
        fork["selected"] = None
        if p.target is not None:
            change.history = history[: p.index] + p.target_rows
            del fork["tails"][p.target]
            fork["selected"] = p.target
        if len(fork["order"]) <= 1 and not fork.get("tails"):
            del forks[p.key]
    return change


def prepare_clear(sidecar: dict) -> Change:
    """The Clear of the chat: an empty active path, and every stored version
    removed for good with its rewind entries and edit records. The files on
    disk stay as they are."""
    from server.workspace.edits import call_ids

    return Change(
        history=[],
        sidecar={"forks": {}},
        drop=sorted(_owned_seqs(sidecar)),
        forget=sorted(call_ids(stored_rows(sidecar))),
    )


def preview(session_id: str, history: list, sidecar: dict, p: Plan) -> dict:
    """What the plan would undo and redo, and what it cannot: {undo, redo,
    blocked}. Changes nothing."""
    from server.workspace import rewind

    change = prepare(session_id, history, copy.deepcopy(sidecar), p)
    recorded = {e.get("tool_use_id") for e in rewind.entries(session_id)}
    blocked = list(change.skipped) + tool_blocks(p.removed, "undo", recorded)
    if p.target is not None:
        blocked += tool_blocks(p.target_rows, "redo", recorded)
    return {
        "undo": [rewind.summary(e) for e in change.undo],
        "redo": [rewind.summary(e) for e in change.redo],
        "blocked": blocked,
    }


# ── commit: the journal of one operation ─────────────────────────────────────
#
# An operation changes three things that cannot change in one step: the
# session's file, the versions file, and the files on disk (the undo and the
# redo). The journal makes the order safe. It holds the new versions table
# and the work on disk, and the history_rev of the session that the
# operation stores:
#
#   1. write the journal;
#   2. store the session (its new active path, history_rev + 1);
#   3. write the versions file, undo and redo, drop the entries and records
#      that go for good;
#   4. remove the journal.
#
# A stop before 2 leaves the session and its versions as they were (the
# journal is removed when it is next read). A stop after 2 is finished when
# the session is next read (``recover``): every step of 3 can run again.


def _read_journal(session_id: str) -> dict | None:
    path = session_paths.versions_file(session_id, session_paths.VERSIONS_JOURNAL)
    if path is None or not os.path.isfile(path):
        return None
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _write_journal(session_id: str, journal: dict) -> None:
    folder = session_paths.session_dir(session_id)
    path = os.path.join(folder, session_paths.VERSIONS_JOURNAL)
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(journal, f, ensure_ascii=False)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def _remove_journal(session_id: str) -> None:
    path = session_paths.versions_file(session_id, session_paths.VERSIONS_JOURNAL)
    if path is not None and os.path.exists(path):
        os.remove(path)


def _finish(session_id: str, journal: dict) -> dict:
    """Step 3 and 4 of a commit. Returns what changed on disk: {undone,
    redone, skipped}."""
    from server.workspace import rewind
    from server.workspace.edits import forget_ids

    sidecar = journal["sidecar"]
    write_sidecar(session_id, sidecar)
    undone, failed = rewind.undo(session_id, journal.get("undo") or [])
    redone, failed_redo = rewind.redo(session_id, journal.get("redo") or [])
    tail_ref = journal.get("tail")
    if failed and tail_ref:
        # A write that could not be undone stays on disk: the stored version
        # keeps it as left, not as one to redo.
        key, head = tail_ref
        tail = sidecar["forks"][key]["tails"][head]
        stay = {item["seq"] for item in failed}
        tail["writes"] = [s for s in tail["writes"] if s not in stay]
        tail["kept"] = [*tail.get("kept", []), *sorted(stay)]
        write_sidecar(session_id, sidecar)
    rewind.drop(session_id, journal.get("drop") or [])
    forget_ids(journal.get("forget") or [])
    _remove_journal(session_id)
    return {
        "undone": [e["path"] for e in undone],
        "redone": [e["path"] for e in redone],
        "skipped": [{k: v for k, v in item.items() if k != "seq"} for item in failed + failed_redo],
    }


def commit(session, change: Change, store) -> dict:
    """Store the change: ``session`` gets the new active path and the next
    history_rev, ``store`` writes it (sessions.store_session). Returns the
    report: {undone, redone, skipped}. Call under the session's locks."""
    session_id = session.id
    session.chat_history = change.history
    session.history_rev += 1
    journal = {
        "rev": session.history_rev,
        "sidecar": change.sidecar,
        "undo": [e["seq"] for e in change.undo],
        "redo": [e["seq"] for e in change.redo],
        "drop": change.drop,
        "forget": change.forget,
        "tail": list(change.tail) if change.tail else None,
    }
    _write_journal(session_id, journal)
    try:
        store(session)
    except BaseException:
        # The session file may hold the new path even so (a failure after
        # the file write, in the index): the stored file decides.
        from server.infrastructure import session_store

        stored = session_store.load(session_id)
        recover(session_id, stored.history_rev if stored is not None else -1)
        raise
    report = _finish(session_id, journal)
    report["skipped"] = list(change.skipped) + report["skipped"]
    return report


def recover(session_id: str, history_rev: int) -> bool:
    """Finish or drop an operation that stopped part way (see the journal
    above). ``history_rev`` is the stored session's. Call under the
    session's locks. True when there was one."""
    journal = _read_journal(session_id)
    if journal is None:
        return False
    if history_rev >= int(journal.get("rev") or 0):
        log.warning("versions: finishing an operation of session %s that stopped", session_id)
        _finish(session_id, journal)
    else:
        log.warning("versions: dropping an operation of session %s that never ran", session_id)
        _remove_journal(session_id)
    return True

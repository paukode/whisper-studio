"""The rewind store: undo and redo copies of the assistant's file writes.

server/approval/executors.py _do_write runs every approved write, create or
edit of a file, on every approval path (the card's Yes, an inline run in
Bypass, an unattended agent). For a call in a session it records here one
entry: the exact bytes of the file from immediately before the write (none
for a file the write created) and as the write left it (after ruff, which can
fix or reformat it).

An entry lives in ``<session folder>/rewind/`` (server/infrastructure/
session_paths.py) as three files:

    <seq>.json     {seq, tool_use_id, full, path, at, created, before_sha,
                    after_sha, stored, applied, reason}
    <seq>.before   the bytes before the write (not for a created file)
    <seq>.after    the bytes the write left

``seq`` goes up by one for each entry of the session. ``applied`` is true
while the change is on disk: an undo sets it false, a redo true again. A file
whose bytes before or after are over SIZE_CAP gets an entry with ``stored``
false and no copies, so the app can say that the change cannot be undone.
The entries stay until the session is deleted, which removes its folder.

An entry also says which run made the write (server/tasks/owner.py):
``owner`` is "" for the chat turn and its in-turn agents, else the
background agent, workflow or cron job, and ``owner_at`` is when that run
began. A cut of the chat undoes the writes of the turns it removes and of
the background runs those turns started, never those of a run that began
before the cut (``cut_entries``).

Two users of the store:

- the Undo of one write (POST /api/workspace/undo), and
- the versions of a chat (server/infrastructure/session_versions.py): when an
  edit, a delete or a switch takes turns out of the chat, the writes those
  turns made are undone, newest first; a switch back redoes them, oldest
  first.

An undo or a redo never changes a file that is not as the entry expects (an
undo: as the write left it; a redo: as it was before the write): the entry is
skipped and reported, so a change the entry did not make is never lost.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
from datetime import UTC, datetime

from server.infrastructure import session_paths

log = logging.getLogger("whisper-studio")

# The largest file, in bytes, whose copies are kept.
SIZE_CAP = 10_000_000
OVER_CAP = "over 10 MB"
NOT_READ = "the file could not be read before the write"

_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


class UndoRefused(Exception):
    """The undo did not change the file; ``status`` is the HTTP status."""

    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


def _lock(session_id: str) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(session_paths.safe_id(session_id), threading.Lock())


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _read(full: str) -> bytes | None:
    try:
        with open(full, "rb") as f:
            return f.read()
    except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
        return None


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def parse_time(text: str) -> datetime:
    """An ISO time as an aware datetime (UTC when it names no zone). Raises
    ValueError for text that is not one."""
    value = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return value if value.tzinfo else value.replace(tzinfo=UTC)


# ── files of an entry ─────────────────────────────────────────────────────────


def _folder(session_id: str) -> str | None:
    return session_paths.existing(session_id, session_paths.REWIND)


def _file(folder: str, seq: int, kind: str) -> str:
    return os.path.join(folder, f"{seq}.{kind}")


def _write_atomic(path: str, data: bytes) -> None:
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def _write_meta(folder: str, entry: dict) -> None:
    _write_atomic(_file(folder, entry["seq"], "json"), json.dumps(entry).encode("utf-8"))


def _seqs(folder: str) -> list[int]:
    try:
        names = os.listdir(folder)
    except FileNotFoundError:
        return []
    return sorted(int(n[:-5]) for n in names if n.endswith(".json") and n[:-5].isdigit())


def record_write(
    session_id: str | None,
    tool_use_id: str,
    full: str,
    path: str,
    before: bytes | None,
    *,
    created: bool,
    reason: str | None = None,
) -> dict | None:
    """Record the write of ``tool_use_id`` to ``full``: call it right after
    the write, and ``update_after`` once the formatter ran, so the copy is
    the file as the write and ruff left it. ``before`` is the file before the write (None for a created file, or for
    one that could not be read, which then gives ``reason``). A call with no
    session records nothing. Raises OSError when the file cannot be read back
    or the entry cannot be written."""
    if not session_id:
        return None
    from server.tasks import owner

    after = _read(full)
    if after is None:
        raise FileNotFoundError(full)
    too_big = len(after) > SIZE_CAP or (before is not None and len(before) > SIZE_CAP)
    if reason is None and too_big:
        reason = OVER_CAP
    stored = reason is None
    with _lock(session_id):
        folder = session_paths.rewind_dir(session_id)
        seqs = _seqs(folder)
        seq = (seqs[-1] + 1) if seqs else 1
        entry = {
            "seq": seq,
            "tool_use_id": tool_use_id,
            "full": os.path.normpath(full),
            "path": path,
            "at": _now(),
            "owner": owner.current(),
            "owner_at": owner.since(),
            "created": created,
            "before_sha": sha(before) if before is not None else None,
            "after_sha": sha(after),
            "stored": stored,
            "applied": True,
        }
        if not stored:
            entry["reason"] = reason
        else:
            _write_atomic(_file(folder, seq, "after"), after)
            if not created:
                _write_atomic(_file(folder, seq, "before"), before or b"")
        # The meta file last: an entry is there once its copies are.
        _write_meta(folder, entry)
    return entry


def update_after(session_id: str, entry: dict) -> dict:
    """Take the file of ``entry`` as it is now as the write's result: the
    formatter ran after the entry was recorded and can have fixed or
    reformatted the file. A file that grew over SIZE_CAP keeps no copies."""
    after = _read(entry["full"])
    if after is None or sha(after) == entry["after_sha"]:
        return entry
    folder = _folder(session_id)
    if folder is None:
        raise FileNotFoundError(f"the rewind folder of session {session_id}")
    with _lock(session_id):
        entry["after_sha"] = sha(after)
        if entry.get("stored") and len(after) > SIZE_CAP:
            entry["stored"] = False
            entry["reason"] = OVER_CAP
            for kind in ("before", "after"):
                try:
                    os.remove(_file(folder, entry["seq"], kind))
                except FileNotFoundError:
                    pass
        elif entry.get("stored"):
            _write_atomic(_file(folder, entry["seq"], "after"), after)
        _write_meta(folder, entry)
    return entry


def entries(session_id: str) -> list[dict]:
    """Every entry of the session, oldest first."""
    folder = _folder(session_id)
    if folder is None:
        return []
    out = []
    for seq in _seqs(folder):
        try:
            with open(_file(folder, seq, "json"), encoding="utf-8") as f:
                out.append(json.load(f))
        except (OSError, ValueError) as e:
            log.warning("rewind: entry %s of session %s is not readable: %s", seq, session_id, e)
    return out


def find(session_id: str, tool_use_id: str) -> dict | None:
    """The newest entry of the write of ``tool_use_id`` in the session."""
    found = [e for e in entries(session_id) if e.get("tool_use_id") == tool_use_id]
    return found[-1] if found else None


def by_seq(session_id: str, seqs) -> list[dict]:
    """The entries named by ``seqs``, in that order; a missing one is left out."""
    known = {e["seq"]: e for e in entries(session_id)}
    return [known[s] for s in seqs if s in known]


def undoable(session_id: str | None, tool_use_id: str) -> bool:
    """Whether the Undo of one write can be offered: its entry has copies and
    its change is on disk."""
    if not session_id:
        return False
    entry = find(session_id, tool_use_id)
    return bool(entry and entry.get("stored") and entry.get("applied"))


def drop(session_id: str, seqs) -> None:
    """Remove the entries ``seqs`` for good."""
    folder = _folder(session_id)
    if folder is None:
        return
    with _lock(session_id):
        for seq in seqs:
            for kind in ("json", "before", "after"):
                try:
                    os.remove(_file(folder, seq, kind))
                except FileNotFoundError:
                    pass


def _set_applied(session_id: str, entry: dict, applied: bool) -> None:
    folder = _folder(session_id)
    if folder is None:
        raise FileNotFoundError(f"the rewind folder of session {session_id}")
    entry["applied"] = applied
    with _lock(session_id):
        _write_meta(folder, entry)


def _copy(session_id: str, entry: dict, kind: str) -> bytes:
    folder = _folder(session_id)
    if folder is None:
        raise FileNotFoundError(f"the rewind folder of session {session_id}")
    with open(_file(folder, entry["seq"], kind), "rb") as f:
        return f.read()


# ── checks ───────────────────────────────────────────────────────────────────


class Disk:
    """The files as a plan sees them: what is on disk, with the changes the
    plan already made (or, in a preview, would make) on top."""

    def __init__(self):
        self._shas: dict[str, str | None] = {}

    def sha(self, full: str) -> str | None:
        if full in self._shas:
            return self._shas[full]
        data = _read(full)
        return sha(data) if data is not None else None

    def set(self, full: str, value: str | None) -> None:
        self._shas[full] = value


def _changeable(entry: dict, session_id: str) -> bool:
    """Whether the write executors' own rule lets the app change the file of
    ``entry`` now: the workspace or the session's scratch folder, and in
    Bypass the rest of the machine (ws_path_changeable)."""
    from server import workspace
    from server.security.permissions import bypass_now

    root = workspace.get_workspace_path() or workspace.own_scratch_dir(session_id)
    if not root:
        return False
    return workspace.ws_path_changeable(entry["full"], root, session_id, bypass_now())


def summary(entry: dict) -> dict:
    return {
        "seq": entry["seq"],
        "path": entry["path"],
        "tool_use_id": entry.get("tool_use_id"),
        "created": bool(entry.get("created")),
    }


def blocked_item(entry: dict, reason: str) -> dict:
    return {"label": f"Change to {entry['path']}", "path": entry["path"], "reason": reason}


def undo_problem(entry: dict, session_id: str, disk: Disk) -> str | None:
    """Why ``entry`` cannot be undone now, or None when it can."""
    if not entry.get("stored"):
        return entry.get("reason") or "no copy was kept"
    if not _changeable(entry, session_id):
        return "it is outside the folders the app may change now"
    current = disk.sha(entry["full"])
    if current is None:
        return "the file was moved or deleted since"
    if current != entry["after_sha"]:
        return "the file changed since"
    return None


def redo_problem(entry: dict, session_id: str, disk: Disk) -> str | None:
    """Why ``entry`` cannot be made again now, or None when it can."""
    if not entry.get("stored"):
        return entry.get("reason") or "no copy was kept"
    if not _changeable(entry, session_id):
        return "it is outside the folders the app may change now"
    current = disk.sha(entry["full"])
    if entry.get("created"):
        if current is not None:
            return "a file is at this path now"
        return None
    if current is None:
        return "the file was moved or deleted since"
    if current != entry["before_sha"]:
        return "the file changed since"
    return None


# ── undo and redo ────────────────────────────────────────────────────────────


def _restore(session_id: str, entry: dict) -> None:
    from server import file_state
    from server.workspace.paths import _atomic_write_bytes

    if entry.get("created"):
        os.remove(entry["full"])
    else:
        _atomic_write_bytes(entry["full"], _copy(session_id, entry, "before"))
    _set_applied(session_id, entry, False)
    # The session must read the file again before a whole-file write of it.
    file_state.forget(session_id, entry["full"])


def _reapply(session_id: str, entry: dict) -> None:
    from server import file_state
    from server.workspace.paths import _atomic_write_bytes

    _atomic_write_bytes(entry["full"], _copy(session_id, entry, "after"))
    _set_applied(session_id, entry, True)
    file_state.forget(session_id, entry["full"])


def _owned_by_cut(entry: dict, since: datetime, keep_ids: set[str]) -> bool:
    """Whether the write of ``entry`` belongs to the turns cut at ``since``.
    A write of a call in a row the cut keeps never does. A write of the chat
    turn (or of an in-turn agent) does when it was made at or after the cut.
    A write of a background run does when the run began at or after the
    cut: the removed turns started it. A cron job is never started by a
    turn."""
    if entry.get("tool_use_id") in keep_ids:
        return False
    owner = entry.get("owner") or ""
    if not owner:
        return parse_time(entry["at"]) >= since
    if owner.startswith("cron:"):
        return False
    began = entry.get("owner_at")
    return isinstance(began, (int, float)) and began >= since.timestamp()


def cut_entries(
    session_id: str, since: datetime, keep_ids: set[str], exclude: set[int]
) -> list[dict]:
    """The entries a cut at ``since`` undoes, newest first: those whose
    change is on disk and that belong to the removed turns
    (``_owned_by_cut``). ``keep_ids`` are the tool call ids of the rows the
    cut keeps; ``exclude`` are the entries that other versions own (a stored
    version's undone and skipped writes)."""
    found = [
        e
        for e in entries(session_id)
        if e.get("applied") and e["seq"] not in exclude and _owned_by_cut(e, since, keep_ids)
    ]
    return sorted(found, key=lambda e: e["seq"], reverse=True)


def plan_undo(
    session_id: str, candidates: list[dict], disk: Disk
) -> tuple[list[dict], list[tuple[dict, str]]]:
    """What undoing ``candidates`` (newest first) would do: (the entries it
    undoes; the ones it cannot, each with the reason). Changes nothing on
    disk; ``disk`` follows the changes the plan makes."""
    undo, skipped = [], []
    for entry in candidates:
        problem = undo_problem(entry, session_id, disk)
        if problem:
            skipped.append((entry, problem))
            continue
        undo.append(entry)
        disk.set(entry["full"], None if entry.get("created") else entry["before_sha"])
    return undo, skipped


def plan_redo(session_id: str, seqs, disk: Disk) -> tuple[list[dict], list[tuple[dict, str]]]:
    """What redoing the entries ``seqs`` (oldest first) would do."""
    redo, skipped = [], []
    for entry in by_seq(session_id, seqs):
        if entry.get("applied"):
            continue
        problem = redo_problem(entry, session_id, disk)
        if problem:
            skipped.append((entry, problem))
            continue
        redo.append(entry)
        disk.set(entry["full"], entry["after_sha"])
    return redo, skipped


def undo(session_id: str, seqs) -> tuple[list[dict], list[dict]]:
    """Undo the entries ``seqs``, in that order (newest first). Returns (the
    entries undone; the skipped ones as blocked items, each with its seq).
    An entry undone already is passed over, so a run that stopped part way
    can run again. An entry that does not match the disk, or whose file
    cannot be changed, is skipped and the rest still run."""
    disk = Disk()
    done, skipped = [], []
    for entry in by_seq(session_id, seqs):
        if not entry.get("applied"):
            continue
        problem = undo_problem(entry, session_id, disk)
        if problem is None:
            try:
                _restore(session_id, entry)
            except OSError as e:
                problem = f"the file could not be changed: {e.strerror or e}"
        if problem:
            skipped.append({**blocked_item(entry, problem), "seq": entry["seq"]})
            continue
        done.append(entry)
    return done, skipped


def redo(session_id: str, seqs) -> tuple[list[dict], list[dict]]:
    """Make the writes ``seqs`` again, oldest first. Returns (the entries
    redone; the skipped ones as blocked items, each with its seq). An entry
    whose change is on disk already is passed over."""
    disk = Disk()
    done, skipped = [], []
    for entry in by_seq(session_id, seqs):
        if entry.get("applied"):
            continue
        problem = redo_problem(entry, session_id, disk)
        if problem is None:
            try:
                _reapply(session_id, entry)
            except OSError as e:
                problem = f"the file could not be changed: {e.strerror or e}"
        if problem:
            skipped.append({**blocked_item(entry, problem), "seq": entry["seq"]})
            continue
        done.append(entry)
    return done, skipped


def undo_one(session_id: str, tool_use_id: str) -> dict:
    """Undo the one write of ``tool_use_id`` (the Undo of the diff dialog).
    Raises UndoRefused, with the reason for the user, when nothing was
    changed."""
    entry = find(session_id, tool_use_id)
    if entry is None:
        raise UndoRefused("No undo copy is kept for this change.", status=404)
    if not entry.get("applied"):
        raise UndoRefused("This change was undone already.", status=404)
    if not entry.get("stored"):
        raise UndoRefused(
            f"No undo copy was kept for {entry['path']}: {entry.get('reason') or 'unknown'}."
        )
    if not _changeable(entry, session_id):
        raise UndoRefused(f"{entry['path']} is outside the workspace now", status=403)
    current = Disk().sha(entry["full"])
    if current is None:
        raise UndoRefused(
            f"{entry['path']} was moved or deleted after this change. Undo did not change it."
        )
    if current != entry["after_sha"]:
        raise UndoRefused(
            f"{entry['path']} changed after this change was written. Undo did not change it, "
            "so that the later changes stay. Undo the later changes first, if they came "
            "from the assistant."
        )
    _restore(session_id, entry)
    return entry

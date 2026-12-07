"""Rewrite stored jobs and agent records in the one job vocabulary.

A job is pending, running, completed, failed or killed, and a run that ended
names why with one stop reason (server/agents/outcome.py). Before, a task row
could read 'stopped' or 'interrupted', and an agent record could name its
reason 'turn_limit' or 'error'. This rewrites:

- the ``agent_tasks`` rows: 'stopped' and 'interrupted' become 'killed';
- each agent journal (``<session folder>/subagents/<agent_id>/``): the
  status and stop reason in ``meta.json``, and the phase, status and stop
  reason of each event in ``events.jsonl``;
- the agent reports saved in session files: their stop reason.

A file that cannot be read or written is logged and left as it was, so one
broken file does not stop the app from starting.
"""

import json
import logging
import os
import sqlite3

VERSION = 32
DESCRIPTION = "Rewrite stored jobs and agent records in the one job vocabulary"

log = logging.getLogger("whisper-studio")

_STATUS = {"stopped": "killed", "interrupted": "killed"}
_REASON = {"turn_limit": "round_limit", "error": "failed"}


def _record(obj: dict) -> bool:
    """Rewrite one journal record (meta or event) in place. True on change."""
    changed = False
    if obj.get("phase") == "turn_limit":
        obj["phase"] = "killed"
        obj.setdefault("stop_reason", "turn_limit")
        changed = True
    elif obj.get("phase") == "stopped":
        obj["phase"] = "killed"
        changed = True
    status = obj.get("status")
    if isinstance(status, str) and status in _STATUS:
        obj["status"] = _STATUS[status]
        changed = True
    reason = obj.get("stop_reason")
    if isinstance(reason, str) and reason in _REASON:
        obj["stop_reason"] = _REASON[reason]
        changed = True
    return changed


def _agent_reports(value) -> bool:
    """Rewrite the stop reason of every agent report nested in ``value``.
    The walk uses a list, not recursion: a record that the JSON reader can
    parse is always walked to its end, at any depth."""
    changed = False
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            is_agent = "agent_id" in item or "agent_type" in item
            reason = item.get("stop_reason")
            # A stored value can be a list or an object (a tool input is
            # model text): only text is looked up.
            if is_agent and isinstance(reason, str) and reason in _REASON:
                item["stop_reason"] = _REASON[reason]
                changed = True
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    return changed


def _write(path: str, text: str) -> None:
    data = text.encode("utf-8")
    tmp = f"{path}.tmp"
    try:
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def _rewrite_session(path: str) -> None:
    """Rewrite the agent reports of one session file. The file must first
    read as a session with the app's own reader (session_store.read_file),
    the same check the later migrations make: a file it refuses (a record
    that is ``null`` or names no session line, for example) is damaged and
    keeps its bytes, also the records of it that this migration could
    convert."""
    from server.infrastructure import session_store

    try:
        session_store.read_file(path)
    except (OSError, ValueError, RecursionError) as e:
        log.warning("migration 032: %s is damaged and is left as it is (%s)", path, e)
        return
    _rewrite_lines(path, _agent_reports)


def _rewrite_lines(path: str, fix) -> None:
    """Rewrite the records of the JSONL file at ``path`` that ``fix``
    changes. Each record must be a JSON object. A record is one physical
    line: only a line feed ends it. A JSON string holds U+2028 and the other
    Unicode line separators as they are, so ``str.splitlines`` would cut a
    record in two. A record that does not
    change keeps its bytes.

    The whole file is read as records before one byte is written. A file
    with a record that is not JSON (a write that stopped part way, for
    example) is damaged: its path is logged and the file keeps its bytes,
    the records before the damaged one too. An empty line is not a record,
    as in the session reader (session_store.read_file), so the later
    migrations leave each session file that this one leaves."""
    try:
        with open(path, "rb") as f:
            records = f.read().decode("utf-8").split("\n")
    except (OSError, ValueError) as e:
        log.warning("migration 032: %s not read: %s", path, e)
        return
    changed = False
    for index, record in enumerate(records):
        if not record.strip():
            continue
        try:
            obj = json.loads(record)
            if not isinstance(obj, dict):
                raise ValueError("the record is not a JSON object")
            if not fix(obj):
                continue
            text = json.dumps(obj, ensure_ascii=False)
        except (ValueError, TypeError, RecursionError) as e:
            log.warning(
                "migration 032: %s is damaged and is left as it is (record %d: %s)",
                path,
                index + 1,
                e,
            )
            return
        records[index] = text + ("\r" if record.endswith("\r") else "")
        changed = True
    if changed:
        try:
            _write(path, "\n".join(records))
        except (OSError, ValueError) as e:
            log.warning("migration 032: %s not written: %s", path, e)


def _rewrite_meta(path: str) -> None:
    try:
        with open(path, encoding="utf-8") as f:
            meta = json.load(f)
    except (OSError, ValueError, RecursionError) as e:
        log.warning("migration 032: %s not read: %s", path, e)
        return
    if isinstance(meta, dict) and _record(meta):
        try:
            _write(path, json.dumps(meta, ensure_ascii=False))
        except (OSError, ValueError) as e:
            log.warning("migration 032: %s not written: %s", path, e)


def migrate(conn: sqlite3.Connection) -> None:
    from server.infrastructure import session_paths

    has_table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'agent_tasks'"
    ).fetchone()
    if has_table:
        conn.execute(
            "UPDATE agent_tasks SET status = 'killed' WHERE status IN ('stopped', 'interrupted')"
        )

    for root in session_paths.session_folders(session_paths.SUBAGENTS):
        try:
            agents = sorted(os.listdir(root))
        except OSError:
            continue
        for agent_id in agents:
            directory = os.path.join(root, agent_id)
            meta = os.path.join(directory, "meta.json")
            events = os.path.join(directory, "events.jsonl")
            if os.path.isfile(meta):
                _rewrite_meta(meta)
            if os.path.isfile(events):
                _rewrite_lines(events, _record)

    for _name, path in session_paths.session_files():
        _rewrite_session(path)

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
    if obj.get("status") in _STATUS:
        obj["status"] = _STATUS[obj["status"]]
        changed = True
    if obj.get("stop_reason") in _REASON:
        obj["stop_reason"] = _REASON[obj["stop_reason"]]
        changed = True
    return changed


def _agent_reports(value) -> bool:
    """Rewrite the stop reason of every agent report nested in ``value``."""
    changed = False
    if isinstance(value, dict):
        is_agent = "agent_id" in value or "agent_type" in value
        if is_agent and value.get("stop_reason") in _REASON:
            value["stop_reason"] = _REASON[value["stop_reason"]]
            changed = True
        for v in value.values():
            changed |= _agent_reports(v)
    elif isinstance(value, list):
        for v in value:
            changed |= _agent_reports(v)
    return changed


def _write(path: str, text: str) -> None:
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def _rewrite_lines(path: str, fix) -> None:
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except OSError as e:
        log.warning("migration 032: %s not read: %s", path, e)
        return
    out, changed = [], False
    for line in lines:
        try:
            obj = json.loads(line)
        except ValueError:
            out.append(line)
            continue
        if fix(obj):
            changed = True
            out.append(json.dumps(obj, ensure_ascii=False))
        else:
            out.append(line)
    if changed:
        try:
            _write(path, "\n".join(out) + "\n")
        except OSError as e:
            log.warning("migration 032: %s not written: %s", path, e)


def _rewrite_meta(path: str) -> None:
    try:
        with open(path, encoding="utf-8") as f:
            meta = json.load(f)
    except (OSError, ValueError) as e:
        log.warning("migration 032: %s not read: %s", path, e)
        return
    if isinstance(meta, dict) and _record(meta):
        try:
            _write(path, json.dumps(meta, ensure_ascii=False))
        except OSError as e:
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
                _rewrite_lines(events, lambda obj: isinstance(obj, dict) and _record(obj))

    for _name, path in session_paths.session_files():
        _rewrite_lines(path, _agent_reports)

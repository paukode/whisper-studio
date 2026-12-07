"""Repair what migrations 031 and 032 left in stored history.

Three repairs, for each session file of each home (``sessions/`` and every
project folder). A second run changes nothing.

- Row ids. Migration 031 gives an id to every stored chat row. For a time, a
  development build gave the number 031 to the job vocabulary migration (it
  is 032 now). The runner knows a migration by its number, so an install
  that ran that build has 31 in its ledger and never ran the row id
  migration. This gives an id to every chat row that has none. A row that
  has an id keeps it, so on an install where 031 did run, no file is
  written for it.
- The active path. Migration 032 converted the agent reports in the active
  path of each chat once. A version that was put away then and was made
  active again before this migration brings back the old stop reasons
  'turn_limit' and 'error'. This converts the agent reports of the active
  path again, in the same read and write as the row ids.
- Stored versions. The versions that are put away (the session's versions
  file, server/infrastructure/session_versions.py) and the journal of a
  versions operation that did not finish (its table becomes the versions
  file) kept the old stop reasons. This converts the agent reports in those
  rows too.

Each conversion uses server/infrastructure/old_stop_reasons.py, which never
changes the input of a tool call (the arguments of a workflow preview card,
for example).

A file that cannot be read or written is logged and left as it is, so one
broken file does not stop the app from starting.
"""

import json
import logging
import os
import sqlite3
import threading
from collections.abc import Iterator

from server.infrastructure.old_stop_reasons import convert_agent_reports

log = logging.getLogger("whisper-studio")

VERSION = 34
DESCRIPTION = "Give an id to chat rows that have none and convert stored agent reports"

# ── active path ──────────────────────────────────────────────────────────────


def _repair_session(name: str, path: str) -> None:
    """Give an id to each row of one session file that has none, and convert
    the agent reports of its active path. One read and one write, under the
    session's lock; a file that needs neither is not written."""
    from server.infrastructure import session_store

    with session_store.locked(name):
        try:
            session = session_store.read_file(path, name)
        except (OSError, ValueError, RecursionError) as e:
            log.error("migration 034: %s is not readable and is left as it is (%s)", path, e)
            return
        stamped = session_store.stamp_ids(session.chat_history)
        converted = convert_agent_reports(session.chat_history)
        if not (stamped or converted):
            return
        try:
            session_store.write_file(session, path)
        except (OSError, ValueError) as e:
            log.error("migration 034: %s was not written and is left as it is (%s)", path, e)


# ── stored versions ──────────────────────────────────────────────────────────


def _stored_row_lists(table) -> Iterator[list]:
    """The row list of each put-away version in a versions table."""
    forks = table.get("forks") if isinstance(table, dict) else None
    if not isinstance(forks, dict):
        return
    for fork in forks.values():
        tails = fork.get("tails") if isinstance(fork, dict) else None
        if not isinstance(tails, dict):
            continue
        for tail in tails.values():
            rows = tail.get("rows") if isinstance(tail, dict) else None
            if isinstance(rows, list):
                yield rows


def _replace(path: str, text: str) -> None:
    """Write ``text`` to ``path`` atomically, the way the versions store
    writes its files."""
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def _convert_versions(path: str, table_key: str | None) -> None:
    """Convert the agent reports in one versions file. ``table_key`` names
    the key that holds the versions table; None when the file is the table."""
    if not os.path.isfile(path):
        return
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        table = data if table_key is None else data.get(table_key)
        changed = False
        for rows in _stored_row_lists(table):
            changed |= convert_agent_reports(rows)
    except (OSError, ValueError, TypeError, AttributeError, RecursionError) as e:
        log.error("migration 034: %s is not readable and is left as it is (%s)", path, e)
        return
    if not changed:
        return
    try:
        _replace(path, json.dumps(data, ensure_ascii=False))
    except (OSError, ValueError) as e:
        log.error("migration 034: %s was not written and is left as it is (%s)", path, e)


def migrate(conn: sqlite3.Connection) -> None:
    from server.infrastructure import session_paths

    for name, path in session_paths.session_files():
        _repair_session(name, path)
        # The session's folder is next to its file, with the same name.
        folder = path[: -len(session_paths.SESSION_SUFFIX)]
        _convert_versions(os.path.join(folder, session_paths.VERSIONS_FILE), None)
        _convert_versions(os.path.join(folder, session_paths.VERSIONS_JOURNAL), "sidecar")

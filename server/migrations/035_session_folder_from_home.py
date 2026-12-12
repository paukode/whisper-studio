"""Give each session the folder its files are in.

Before this version a session's ``workspace_path`` was the folder its last
turn ran in, which could be another folder than the one its home is in (the
project of the folder that was connected when the session was first stored,
or ``sessions/``). Now the home decides: a session belongs to one folder and
works in it (server/infrastructure/session_paths.py). Each row of the
``sessions`` index gets the folder of its home ("" for ``sessions/``), so the
session list groups every old session under the folder it lives in. The
session files need no change: a read takes the folder from where the file
is (session_store.read_file).

A row whose session is not on disk is left as it is (the index sync at
startup removes it). A second run changes nothing.
"""

import logging
import sqlite3

from server.infrastructure import session_paths

log = logging.getLogger("whisper-studio")

VERSION = 35
DESCRIPTION = "Give each session the folder its files are in"


def migrate(conn: sqlite3.Connection) -> None:
    present = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='sessions'"
    ).fetchone()
    if present is None:
        return
    columns = {row[1] for row in conn.execute("PRAGMA table_info(sessions)").fetchall()}
    if "workspace_path" not in columns:
        return
    changed = 0
    for session_id, stored in conn.execute("SELECT id, workspace_path FROM sessions").fetchall():
        folder = session_paths.session_folder(session_id)
        if folder is None or folder == (stored or ""):
            continue
        conn.execute("UPDATE sessions SET workspace_path = ? WHERE id = ?", (folder, session_id))
        changed += 1
    if changed:
        log.info("Migration 035: %d sessions now show the folder their files are in", changed)

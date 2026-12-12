"""Give each row of the session index the time of its newest message.

The session list sorts and shows sessions by "Last message": the time of the
newest user or assistant row of the chat. The index keeps it in the
``last_message_at`` column (server/infrastructure/sessions.py), which a
session gets each time it is stored. A row that an older checkout made has
no value: this migration reads the session's file and fills it in.

A row whose file is not on disk or cannot be read keeps '' (the index sync
at startup removes a row with no file). A session with no message keeps ''.
A second run changes nothing.
"""

import logging
import sqlite3

log = logging.getLogger("whisper-studio")

VERSION = 37
DESCRIPTION = "Fill the last message time of each indexed session"


def migrate(conn: sqlite3.Connection) -> None:
    # Imported here: importing the sessions module opens its database, which
    # must not happen when the runner only lists the migrations.
    from server.infrastructure import session_store
    from server.infrastructure.sessions import last_message_at

    present = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='sessions'"
    ).fetchone()
    if present is None:
        return
    columns = {row[1] for row in conn.execute("PRAGMA table_info(sessions)").fetchall()}
    if "last_message_at" not in columns:
        conn.execute("ALTER TABLE sessions ADD COLUMN last_message_at TEXT DEFAULT ''")
    rows = conn.execute(
        "SELECT id FROM sessions WHERE last_message_at IS NULL OR last_message_at = ''"
    ).fetchall()
    filled = 0
    for (session_id,) in rows:
        try:
            session = session_store.load(session_id)
        except (OSError, ValueError) as e:
            log.warning("Migration 037: session %s is not readable (%s)", session_id, e)
            continue
        if session is None:
            continue
        value = last_message_at(session.chat_history)
        if value:
            conn.execute(
                "UPDATE sessions SET last_message_at = ? WHERE id = ?", (value, session_id)
            )
            filled += 1
    if filled:
        log.info("Migration 037: %d sessions got the time of their last message", filled)

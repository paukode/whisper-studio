"""Give every stored chat row an id.

The versions of a chat (server/infrastructure/session_versions.py) are keyed
by the ids of its rows, and every row the app writes now gets one
(server/infrastructure/session_store.py stamp_ids). A row from before has
none. This migration stamps one into every row of every session file, in
each home (``sessions/`` and every project folder), and writes the file
again atomically. A row that has an id keeps it, so a second run changes
nothing. A file that cannot be read as a session is logged and left as it
is, the way the session index leaves it out.
"""

import logging
import sqlite3

log = logging.getLogger("whisper-studio")

VERSION = 31
DESCRIPTION = "Stamp an id into every stored chat row"


def migrate(conn: sqlite3.Connection) -> None:
    from server.infrastructure import session_paths, session_store

    for name, path in session_paths.session_files():
        try:
            session = session_store.read_file(path, name)
        except (OSError, ValueError, RecursionError) as e:
            log.error("migration 031: %s is not readable and is left as it is (%s)", path, e)
            continue
        if not session_store.stamp_ids(session.chat_history):
            continue
        try:
            session_store.write_file(session, path)
        except (OSError, ValueError) as e:
            log.error("migration 031: %s was not written and is left as it is (%s)", path, e)

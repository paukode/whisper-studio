"""Move the sessions, their folders and memory to files in project folders.

Every session row becomes a .jsonl file in the folder of its project, the
scratch folders, agent journals, saved tool results and request snapshots
move into the session folders, and memory becomes a folder of plain files
for each project plus one global folder. The sessions table stays as the
index of the files: its content columns and the tasks table go.

The work is in server/infrastructure/storage_migration.py. It backs the
database up to one file first, and it writes a marker file when the files
are moved: a run that fails writes no marker, raises, and runs again on the
next start.
"""

import sqlite3

VERSION = 28
DESCRIPTION = "Move sessions, their folders and memory to files in project folders"


def migrate(conn: sqlite3.Connection) -> None:
    from server.infrastructure import storage_migration

    db_path = conn.execute("PRAGMA database_list").fetchone()[2]
    storage_migration.run(conn, db_path)

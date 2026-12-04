"""Delete the background-task rows of the removed CI watch.

The CI watch and its ``ci`` task kind are gone (GitHub Actions is read with
``gh`` through Bash). A stored row of that kind has no code to show it or to
stop it.
"""

import sqlite3

VERSION = 30
DESCRIPTION = "Delete the task rows of the removed CI watch"


def migrate(conn: sqlite3.Connection) -> None:
    has_table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'agent_tasks'"
    ).fetchone()
    if has_table:
        conn.execute("DELETE FROM agent_tasks WHERE kind = 'ci'")

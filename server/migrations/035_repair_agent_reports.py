"""Convert agent reports missed by the first version of migration 034.

That version stamped active row ids but only converted put-away reports.
An old report made active after 032 could survive 034, and a later edit or
switch could put it back into a versions file or pending journal. Check all
three places without restamping ids or changing tool inputs.
"""

import sqlite3

from server.migrations.stored_history import repair_stored_history

VERSION = 35
DESCRIPTION = "Convert agent reports missed by the first version of migration 034"


def migrate(conn: sqlite3.Connection) -> None:
    repair_stored_history(VERSION, stamp_ids=False)

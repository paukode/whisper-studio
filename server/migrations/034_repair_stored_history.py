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

import sqlite3

from server.migrations.stored_history import repair_stored_history

VERSION = 34
DESCRIPTION = "Give an id to chat rows that have none and convert stored agent reports"


def migrate(conn: sqlite3.Connection) -> None:
    repair_stored_history(VERSION, stamp_ids=True)

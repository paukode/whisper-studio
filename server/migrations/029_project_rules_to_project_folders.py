"""Move each project's WHISPER.md and rules into the folder of the project.

Before: ``<user root>/rules/<project>/WHISPER.md`` and
``<user root>/rules/<project>/*.md``. After: ``projects/<project>/WHISPER.md``
and ``projects/<project>/rules/*.md`` under the data root, next to the
project's memory and its sessions (server/infrastructure/session_paths.py).
The folder name of a project is the same in both places. The global files
(``WHISPER.md`` and ``rules/global/``) stay in the user root.

A file that is at the target already stays, and the source file of the same
name is left where it is, so a second run changes nothing.
"""

import os
import sqlite3

VERSION = 29
DESCRIPTION = "Move project WHISPER.md and rules into the project folders"


def migrate(conn: sqlite3.Connection) -> None:
    from server.infrastructure import session_paths
    from server.infrastructure.storage_migration import (
        _known_workspaces,
        _merge,
        _remove_if_empty,
    )
    from server.prompts.rules import GLOBAL_DIRNAME, PROFILE_FILENAME, rules_root

    root = rules_root()
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return
    for name in names:
        source = os.path.join(root, name)
        if name == GLOBAL_DIRNAME or not os.path.isdir(source):
            continue
        project = os.path.join(session_paths.projects_root(), name)
        for entry in sorted(os.listdir(source)):
            if entry == PROFILE_FILENAME:
                target = os.path.join(project, session_paths.PROFILE_FILE)
            else:
                target = os.path.join(project, session_paths.RULES_FOLDER, entry)
            _merge(os.path.join(source, entry), target)
        _remove_if_empty(source)
    # A project folder made here gets its project.json when its workspace is
    # one the app knows.
    for workspace in _known_workspaces(conn):
        folder = os.path.join(session_paths.projects_root(), session_paths.project_name(workspace))
        if os.path.isdir(folder):
            session_paths.project_dir(workspace)

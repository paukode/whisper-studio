"""Split the Ultracode switch from the thinking level: stored values follow.

Before this version "ultracode" was the top value of the thinking level. It
set the depth and it turned on workflow orchestration. Now the thinking level
holds real levels only, and Ultracode is a switch of its own (the config key
``ultracode``, the chat body field ``ultracode``, and ``ultracode`` in the
``turnSettings`` of a paused turn). No code reads the old label, so this
migration converts the stored values, once:

- the user's ``config.user.json``: ``effort_level`` "ultracode" becomes
  "max", and ``ultracode`` becomes true. Every other key keeps its value and
  its place. This is the one write of that file at startup: a numbered
  migration that converts a retired value once.
- ``workflow_runs`` in sessions.db: ``effort_label`` "ultracode" becomes
  "max", in the rows of nested runs too.
- every stored chat row that has a ``turnSettings`` object, in each session
  file of each home (``sessions/`` and every project folder) and in each
  session's versions file (and the journal of a versions operation that did
  not finish, whose table becomes the versions file): ``effort_level``
  "ultracode" becomes "max" with ``ultracode`` true, and every other
  ``turnSettings`` with no ``ultracode`` gets false. After this, every stored
  ``turnSettings`` has the switch, so the answer to a card runs the turn on
  the mode it started in.

A stored workflow preview card keeps its ``effort_label``. The client finds a
card that already launched by a hash that includes that value. A new value
would show Approve again, and one script could launch twice. The launch route
refuses a label it does not know, so the card sends "max" in place of the old
label when the user approves it (src/components/chat/WorkflowPreviewCard.tsx).

A file that cannot be read or written is logged and left as it is, so one
broken file does not stop the app from starting. A second run changes
nothing.
"""

import json
import logging
import os
import sqlite3
import threading
from collections import Counter
from collections.abc import Iterator

log = logging.getLogger("whisper-studio")

VERSION = 33
DESCRIPTION = "Split the Ultracode switch from the thinking level in stored values"

# The retired label, as a literal: the code that knew it is gone.
_OLD_LEVEL = "ultracode"
_NEW_LEVEL = "max"
_SWITCH = "ultracode"
_SETTINGS_KEY = "turnSettings"
# How the store writes that key. A file without these bytes holds no row to
# convert, and it is not parsed.
_SETTINGS_MARK = f'"{_SETTINGS_KEY}"'

# What the summary line counts.
_CONVERTED = "turn settings converted"
_STAMPED = "turn settings given the switch"
_SESSION_FILES = "session files written"
_VERSIONS_FILES = "versions files written"
_LEFT = "files left"


# ── config.user.json ─────────────────────────────────────────────────────────


def _with_switch_on(config: dict) -> dict:
    """``config`` with the level "max" and the switch on. Every key keeps its
    place; a new ``ultracode`` key goes directly after ``effort_level``."""
    out: dict = {}
    for key, value in config.items():
        if key == "effort_level":
            out[key] = _NEW_LEVEL
            if _SWITCH not in config:
                out[_SWITCH] = True
        elif key == _SWITCH:
            out[key] = True
        else:
            out[key] = value
    return out


def _migrate_config() -> bool:
    """Convert the user's config file. True when the file was written."""
    from server.infrastructure import config
    from server.infrastructure.paths import config_dir

    # Resolved now, not at import: the path follows the user root of this run.
    path = os.path.join(config_dir(), "config.user.json")
    with config.USER_CONFIG_LOCK:
        try:
            with open(path, encoding="utf-8") as f:
                raw = f.read()
            data = json.loads(raw)
        except FileNotFoundError:
            return False
        except (OSError, ValueError) as e:
            log.error("migration 033: %s is not readable and is left as it is (%s)", path, e)
            return False
        if not isinstance(data, dict):
            log.error("migration 033: %s holds no settings object and is left as it is", path)
            return False
        if data.get("effort_level") != _OLD_LEVEL:
            return False
        # The app writes this file with indent 2 (config.save_config). The
        # end of the file stays as it was: with a line break or with none.
        text = json.dumps(_with_switch_on(data), indent=2) + ("\n" if raw.endswith("\n") else "")
        try:
            config._atomic_write(path, text)
        except OSError as e:
            log.error("migration 033: %s was not written and is left as it is (%s)", path, e)
            return False
        config._invalidate_cache()
    return True


# ── sessions.db ──────────────────────────────────────────────────────────────


def _migrate_workflow_runs(conn: sqlite3.Connection) -> int:
    """Convert the level of the stored workflow runs. Returns how many rows
    changed. The table is made on first use, so an old database can have
    none."""
    has_table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'workflow_runs'"
    ).fetchone()
    if not has_table:
        return 0
    columns = {row[1] for row in conn.execute("PRAGMA table_info(workflow_runs)").fetchall()}
    if "effort_label" not in columns:
        return 0
    cursor = conn.execute(
        "UPDATE workflow_runs SET effort_label = ? WHERE effort_label = ?",
        (_NEW_LEVEL, _OLD_LEVEL),
    )
    return cursor.rowcount


# ── chat rows ────────────────────────────────────────────────────────────────


def _convert_rows(rows: list) -> Counter:
    """Convert the ``turnSettings`` of each chat row in ``rows`` in place.
    Returns what changed (empty when nothing did). Only the row's own
    ``turnSettings`` is read: a workflow preview card in the row's
    ``toolUse`` keeps what it says."""
    done: Counter = Counter()
    for row in rows:
        settings = row.get(_SETTINGS_KEY) if isinstance(row, dict) else None
        if not isinstance(settings, dict):
            continue
        if settings.get("effort_level") == _OLD_LEVEL:
            settings["effort_level"] = _NEW_LEVEL
            settings[_SWITCH] = True
            done[_CONVERTED] += 1
        elif _SWITCH not in settings:
            settings[_SWITCH] = False
            done[_STAMPED] += 1
    return done


def _holds_settings(path: str) -> bool:
    """Whether the file at ``path`` can hold a row to convert. A file that
    cannot be read answers yes, so its reader logs it."""
    try:
        with open(path, encoding="utf-8") as f:
            return _SETTINGS_MARK in f.read()
    except (OSError, ValueError):
        return True


def _migrate_session_files(counts: Counter) -> None:
    from server.infrastructure import session_paths, session_store

    for name, path in session_paths.session_files():
        if not _holds_settings(path):
            continue
        with session_store.locked(name):
            try:
                session = session_store.read_file(path, name)
            except (OSError, ValueError, RecursionError) as e:
                log.error("migration 033: %s is not readable and is left as it is (%s)", path, e)
                counts[_LEFT] += 1
                continue
            done = _convert_rows(session.chat_history)
            if not done:
                continue
            try:
                session_store.write_file(session, path)
            except (OSError, ValueError) as e:
                log.error("migration 033: %s was not written and is left as it is (%s)", path, e)
                counts[_LEFT] += 1
                continue
            counts.update(done)
            counts[_SESSION_FILES] += 1


# ── versions files ───────────────────────────────────────────────────────────


def _session_folders() -> Iterator[str]:
    """The folder of each session, in every home."""
    from server.infrastructure import session_paths

    not_sessions = (session_paths.MEMORY_FOLDER, session_paths.RULES_FOLDER)
    for home in session_paths.homes():
        try:
            names = sorted(os.listdir(home))
        except OSError:
            continue
        for name in names:
            folder = os.path.join(home, name)
            if name not in not_sessions and os.path.isdir(folder):
                yield folder


def _stored_row_lists(table) -> Iterator[list]:
    """The row list of each put-away version in a versions table
    (server/infrastructure/session_versions.py)."""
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


def _migrate_versions_file(path: str, table_key: str | None, counts: Counter) -> None:
    """Convert the rows in one versions file. ``table_key`` names the key
    that holds the versions table; None when the file is the table."""
    if not _holds_settings(path):
        return
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError, RecursionError) as e:
        log.error("migration 033: %s is not readable and is left as it is (%s)", path, e)
        counts[_LEFT] += 1
        return
    table = data if table_key is None else (data.get(table_key) if isinstance(data, dict) else None)
    done: Counter = Counter()
    for rows in _stored_row_lists(table):
        done.update(_convert_rows(rows))
    if not done:
        return
    try:
        _replace(path, json.dumps(data, ensure_ascii=False))
    except (OSError, ValueError) as e:
        log.error("migration 033: %s was not written and is left as it is (%s)", path, e)
        counts[_LEFT] += 1
        return
    counts.update(done)
    counts[_VERSIONS_FILES] += 1


def _migrate_versions_files(counts: Counter) -> None:
    from server.infrastructure import session_paths

    for folder in _session_folders():
        versions = os.path.join(folder, session_paths.VERSIONS_FILE)
        if os.path.isfile(versions):
            _migrate_versions_file(versions, None, counts)
        journal = os.path.join(folder, session_paths.VERSIONS_JOURNAL)
        if os.path.isfile(journal):
            _migrate_versions_file(journal, "sidecar", counts)


def migrate(conn: sqlite3.Connection) -> None:
    counts: Counter = Counter()
    config_written = _migrate_config()
    runs = _migrate_workflow_runs(conn)
    _migrate_session_files(counts)
    _migrate_versions_files(counts)
    log.info(
        "migration 033: config.user.json %s; %d workflow run(s) set to %s; "
        "%d turn settings converted and %d given the switch (off), in %d session file(s) "
        "and %d versions file(s); %d file(s) left as they were",
        "converted" if config_written else "not changed",
        runs,
        _NEW_LEVEL,
        counts[_CONVERTED],
        counts[_STAMPED],
        counts[_SESSION_FILES],
        counts[_VERSIONS_FILES],
        counts[_LEFT],
    )

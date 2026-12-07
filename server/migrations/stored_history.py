"""Repair active, put-away and pending chat history for migrations 034 and 035."""

import json
import logging
import os
import threading

from server.infrastructure.old_stop_reasons import convert_agent_reports

log = logging.getLogger("whisper-studio")

# ── active path ──────────────────────────────────────────────────────────────


def _convert_rows(rows: list) -> bool:
    changed = False
    for row in rows:
        changed |= convert_agent_reports(row)
    return changed


def _repair_session(name: str, path: str, version: int, stamp_ids: bool) -> None:
    """Convert active agent reports, and optionally stamp missing row ids, in
    one locked pass. A file that needs neither is not written."""
    from server.infrastructure import session_store

    with session_store.locked(name):
        try:
            session = session_store.read_file(path, name)
        except (OSError, ValueError, RecursionError) as e:
            log.error(
                "migration %03d: %s is not readable and is left as it is (%s)", version, path, e
            )
            return
        stamped = stamp_ids and session_store.stamp_ids(session.chat_history)
        converted = _convert_rows(session.chat_history)
        if not (stamped or converted):
            return
        try:
            session_store.write_file(session, path)
        except (OSError, ValueError) as e:
            log.error(
                "migration %03d: %s was not written and is left as it is (%s)", version, path, e
            )


# ── stored versions ──────────────────────────────────────────────────────────


def _list_of(record: dict, key: str, item_type: type, *, optional: bool = False) -> list:
    values = record.get(key, [] if optional else None)
    # These are JSON types: a boolean is not a rewind sequence number.
    if not isinstance(values, list) or not all(type(v) is item_type for v in values):
        raise ValueError(f"invalid {key} list")
    return values


def _stored_rows(data, *, journal: bool) -> list:
    """Collect rows only after checking the structure used by versions and recovery.

    Never yield a repairable prefix of a file with a damaged later tail.
    Row payloads and unknown fields are opaque to this check.
    """
    if not isinstance(data, dict):
        raise ValueError("expected a versions object")
    if journal:
        if type(data.get("rev")) is not int:
            raise ValueError("invalid journal revision")
        for key in ("undo", "redo", "drop"):
            _list_of(data, key, int, optional=True)
        _list_of(data, "forget", str, optional=True)
    table = data.get("sidecar") if journal else data
    if not isinstance(table, dict) or not isinstance(forks := table.get("forks"), dict):
        raise ValueError("expected a forks table")
    rows = []
    for fork in forks.values():
        if not isinstance(fork, dict) or not isinstance(tails := fork.get("tails"), dict):
            raise ValueError("expected a fork with a tails table")
        _list_of(fork, "order", str)
        if fork.get("selected") is not None and not isinstance(fork["selected"], str):
            raise ValueError("invalid selected head")
        for tail in tails.values():
            if not isinstance(tail, dict):
                raise ValueError("expected a tail object")
            rows.extend(_list_of(tail, "rows", dict))
            for key in ("writes", "kept"):
                _list_of(tail, key, int, optional=True)
    if journal and data.get("tail") is not None:
        ref = _list_of(data, "tail", str)
        if len(ref) != 2 or ref[0] not in forks or ref[1] not in forks[ref[0]]["tails"]:
            raise ValueError("invalid journal tail reference")
        # If an undo is skipped, session_versions._finish moves its seq from
        # this tail's writes to kept. Other tails need no writes list.
        if data.get("undo") and "writes" not in forks[ref[0]]["tails"][ref[1]]:
            raise ValueError("missing writes on journal undo tail")
    return rows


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


def _convert_versions(path: str, version: int, *, journal: bool = False) -> None:
    """Convert the agent reports in one versions file or pending journal."""
    if not os.path.isfile(path):
        return
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        rows = _stored_rows(data, journal=journal)
    except (OSError, ValueError, RecursionError) as e:
        log.error("migration %03d: %s is not readable and is left as it is (%s)", version, path, e)
        return
    if not _convert_rows(rows):
        return
    try:
        _replace(path, json.dumps(data, ensure_ascii=False))
    except (OSError, ValueError, RecursionError) as e:
        log.error("migration %03d: %s was not written and is left as it is (%s)", version, path, e)


def repair_stored_history(version: int, *, stamp_ids: bool) -> None:
    from server.infrastructure import session_paths

    for name, path in session_paths.session_files():
        _repair_session(name, path, version, stamp_ids)
        # The session's folder is next to its file, with the same name.
        folder = path[: -len(session_paths.SESSION_SUFFIX)]
        _convert_versions(os.path.join(folder, session_paths.VERSIONS_FILE), version)
        _convert_versions(
            os.path.join(folder, session_paths.VERSIONS_JOURNAL), version, journal=True
        )

"""The one-time move of the app's data to project folders (migration 028).

Before: every session was a row of sessions.db (its transcript in a JSON
column), and its files were spread over the data root and the storage root:

    <data>/scratch/<session>/              <storage>/agents/<session>/<agent>/
    <data>/tool-results/<session>/         <data>/tool_results/<session>.jsonl
    <data>/request_snapshots/<session>/    <data>/session_memory/<session>.md
    <data>/global_memory/                  <data>/memory/<project>/

After: the layout of server/infrastructure/session_paths.py. A session is a
.jsonl file in the folder of its project, with its own folder next to it, and
memory is a folder of plain files for each project and one global folder.

The steps, in order:

1. Copy sessions.db to one backup file next to it. A backup that is there
   already (an earlier run that did not finish) is kept.
2. Write every session row to its file, its goal and its task list to its
   folder. A session whose file is there already is not written again.
3. Move the scratch folders, the agent journals, the saved tool results and
   the request snapshots into the session folders. A move is a rename.
4. Move the memory folders and make each MEMORY.md.
5. Write the marker file.
6. Build the index of the sessions table from the files, then drop the
   columns and the table the files replace.

A run that fails writes no marker. The next start runs it again: each step
skips what an earlier run finished. Nothing is deleted but the bookkeeping
files of the removed background memory writers.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import sqlite3
from datetime import UTC, datetime

from server.infrastructure import session_paths, session_store
from server.infrastructure.paths import data_root, storage_root
from server.infrastructure.session_store import Session

log = logging.getLogger("whisper-studio")

MARKER = "storage-migration.json"
BACKUP = "sessions.db.before-project-folders"
OLD_SESSION_COLUMNS = ("segments", "chat_history", "speaker_names", "goal", "goal_state")
UNREADABLE = "unreadable-in-database.json"
SESSION_NOTES = "session-notes.md"

_SAFE_JOURNAL = re.compile(r"[^A-Za-z0-9._-]+")


def marker_path() -> str:
    return os.path.join(data_root(), MARKER)


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


# ── 1. the backup ────────────────────────────────────────────────────────────


def backup_database(db_path: str) -> str:
    """Copy the database to one file next to it and return the path."""
    target = os.path.join(os.path.dirname(db_path), BACKUP)
    if os.path.exists(target):
        return target
    tmp = f"{target}.tmp"
    source = sqlite3.connect(db_path)
    try:
        dest = sqlite3.connect(tmp)
        try:
            source.backup(dest)
        finally:
            dest.close()
    finally:
        source.close()
    os.replace(tmp, target)
    return target


# ── 2. the sessions ──────────────────────────────────────────────────────────


def _home_for(session_id: str, workspace: str) -> str:
    """Give a session that is not on disk its home: the project of the
    workspace its last turn ran in, or ``sessions/`` with none."""
    found = session_paths.find_home(session_id)
    if found:
        return found
    home = session_paths.project_dir(workspace) if workspace else session_paths.sessions_root()
    os.makedirs(os.path.join(home, session_paths.safe_id(session_id)), exist_ok=True)
    return home


def _parsed(raw, kind):
    """A JSON column as ``kind``. Raises ValueError when it is not one."""
    value = json.loads(raw) if raw else kind()
    if not isinstance(value, kind):
        raise ValueError(f"expected {kind.__name__}")
    return value


def _one_step(tool: dict) -> None:
    """A stored Browser step from before the list form, as a call of one
    step, and its one screenshot as a list of one."""
    name = tool.get("toolName")
    if isinstance(name, str) and name.startswith("Browser."):
        given = tool.get("input") if isinstance(tool.get("input"), dict) else {}
        step = {"action": name.split(".", 1)[1]}
        step.update({k: v for k, v in given.items() if k != "session_name"})
        tool["toolName"] = "Browser"
        tool["input"] = {"session_name": given.get("session_name", ""), "actions": [step]}
    # A trace row names its call by ``name`` and holds no input.
    if isinstance(tool.get("name"), str) and tool["name"].startswith("Browser."):
        tool["name"] = "Browser"
    shot = tool.pop("previewImage", None)
    if isinstance(shot, dict) and "previewImages" not in tool:
        tool["previewImages"] = [{**shot, "caption": tool.get("result") or "Screenshot"}]


def _to_current_shapes(history: list) -> None:
    """Bring the tool rows of a stored transcript to the shapes the app
    reads now (the Browser list of steps, the list of screenshots)."""
    for message in history:
        if not isinstance(message, dict):
            continue
        for key in ("toolUse", "traces"):
            rows = message.get(key)
            if isinstance(rows, list):
                for tool in rows:
                    if isinstance(tool, dict):
                        _one_step(tool)


def _old_folders(session_id: str) -> dict[str, str]:
    """Where the files of a session were before, by the folder they move to."""
    data = data_root()
    journal = _SAFE_JOURNAL.sub("_", session_id or "").strip("_") or "no-session"
    saved = re.sub(r"[^A-Za-z0-9_.-]", "_", (session_id or "").strip()).lstrip("._")[:120]
    return {
        session_paths.SCRATCH: os.path.join(data, "scratch", session_id.strip() or "default"),
        session_paths.SUBAGENTS: os.path.join(storage_root(), "agents", journal),
        session_paths.TOOL_RESULTS: os.path.join(data, "tool-results", saved or "_no_session"),
        session_paths.REQUESTS: os.path.join(data, "request_snapshots", session_id),
    }


def _with_new_paths(session: Session) -> None:
    """Rewrite the paths of the session's old scratch and saved-result
    folders inside its transcript, so a link or a saved result the transcript
    names is found where the files are now."""
    old = _old_folders(session.id)
    folder = session_paths.session_dir(session.id)
    pairs = [
        (old[name], os.path.join(folder, name))
        for name in (session_paths.SCRATCH, session_paths.TOOL_RESULTS)
    ]
    text = json.dumps(session.chat_history, ensure_ascii=False)
    changed = text
    for before, after in pairs:
        changed = changed.replace(before + "/", after + "/").replace(f'{before}"', f'{after}"')
    if changed != text:
        session.chat_history = json.loads(changed)


def export_sessions(conn: sqlite3.Connection) -> int:
    """Write every row of the old sessions table to a session file. Returns
    the number of files written."""
    columns = _columns(conn, "sessions")
    if "chat_history" not in columns:
        return 0
    wanted = [
        "id",
        "title",
        "custom_title",
        "generated_title",
        "created_at",
        "updated_at",
        *(
            c
            for c in ("workspace_path", "pinned", "archived", *OLD_SESSION_COLUMNS)
            if c in columns
        ),
    ]
    tasks = _old_tasks(conn)
    written = 0
    for values in conn.execute(f"SELECT {', '.join(wanted)} FROM sessions").fetchall():
        row = dict(zip(wanted, values, strict=True))
        session_id = row["id"]
        if session_store.exists(session_id):
            continue
        workspace = row.get("workspace_path") or ""
        _home_for(session_id, workspace)
        unreadable: dict[str, str] = {}

        def column(name: str, kind, row=row, unreadable=unreadable):
            try:
                return _parsed(row.get(name), kind)
            except ValueError:
                unreadable[name] = row.get(name)
                return kind()

        session = Session(
            id=session_id,
            title=row["title"] or "Untitled Session",
            custom_title=bool(row["custom_title"]),
            generated_title=bool(row["generated_title"]),
            created_at=row["created_at"] or "",
            updated_at=row["updated_at"] or "",
            workspace_path=workspace,
            pinned=bool(row.get("pinned")),
            archived=bool(row.get("archived")),
            speaker_names=column("speaker_names", dict),
            segments=column("segments", list),
            chat_history=column("chat_history", list),
        )
        _to_current_shapes(session.chat_history)
        _with_new_paths(session)
        folder = session_paths.session_dir(session_id)
        if unreadable:
            # The text stays with the session, and in the backup.
            log.error("storage migration: %s has columns that are not JSON", session_id)
            _write_json(os.path.join(folder, UNREADABLE), unreadable)
        _write_goal(folder, row)
        if tasks.get(session_id):
            _write_json(os.path.join(folder, "tasks.json"), tasks[session_id])
        session_store.save(session)
        written += 1
    return written


def _write_json(path: str, value) -> None:
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(value, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


def _write_goal(folder: str, row: dict) -> None:
    goal = (row.get("goal") or "").strip()
    try:
        state = _parsed(row.get("goal_state"), dict)
    except ValueError:
        state = {}
    if goal or state.get("active"):
        _write_json(os.path.join(folder, "goal.json"), {"goal": goal, "state": state})


def _old_tasks(conn: sqlite3.Connection) -> dict[str, list[dict]]:
    """The task list of each session from the old tasks table."""
    if "tasks" not in _tables(conn):
        return {}
    by_session: dict[str, list[dict]] = {}
    rows = conn.execute(
        "SELECT session_id, subject, status, created_at, updated_at FROM tasks "
        "WHERE status != 'deleted' ORDER BY created_at ASC, rowid ASC"
    ).fetchall()
    for session_id, subject, status, created_at, updated_at in rows:
        items = by_session.setdefault(session_id, [])
        items.append(
            {
                "id": str(len(items) + 1),
                "subject": subject,
                "status": status
                if status in ("pending", "in_progress", "completed")
                else "pending",
                "created_at": created_at,
                "updated_at": updated_at,
            }
        )
    return by_session


# ── 3. the folders of each session ───────────────────────────────────────────


def _merge(source: str, target: str) -> None:
    """Move ``source`` to ``target``. An entry that is at the target already
    stays, and the source entry of the same name is left where it is."""
    if not os.path.exists(source):
        return
    if not os.path.exists(target) or (os.path.isdir(target) and not os.listdir(target)):
        if os.path.isdir(target):
            os.rmdir(target)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        shutil.move(source, target)
        return
    if not (os.path.isdir(source) and os.path.isdir(target)):
        log.warning("storage migration: %s stays, %s is there already", source, target)
        return
    for name in os.listdir(source):
        _merge(os.path.join(source, name), os.path.join(target, name))
    if not os.listdir(source):
        os.rmdir(source)


def _remove_if_empty(folder: str) -> None:
    """Remove ``folder`` when it holds nothing but the Finder's own file."""
    try:
        if os.listdir(folder) == [".DS_Store"]:
            os.remove(os.path.join(folder, ".DS_Store"))
        os.rmdir(folder)
    except OSError:
        pass


def _session_ids(conn: sqlite3.Connection) -> list[str]:
    known = [r[0] for r in conn.execute("SELECT id FROM sessions").fetchall()]
    names = {session_paths.safe_id(i) for i in known}
    # A session written to a file in an earlier run, and gone from the table.
    return known + [name for name, _path in session_store.stored() if name not in names]


def move_session_folders(conn: sqlite3.Connection) -> None:
    """Move the old per-session folders into the session folders, then the
    folders of ids that are no session (a deleted session, a scheduled run)
    into ``sessions/`` under the same name."""
    data, storage = data_root(), storage_root()
    for session_id in _session_ids(conn):
        _move_one(session_id)
    leftovers = {
        session_paths.SCRATCH: os.path.join(data, "scratch"),
        session_paths.SUBAGENTS: os.path.join(storage, "agents"),
        session_paths.TOOL_RESULTS: os.path.join(data, "tool-results"),
        session_paths.REQUESTS: os.path.join(data, "request_snapshots"),
    }
    staging = os.path.join(data, "scratch", "_staging")
    _merge(staging, os.path.join(data, "staging"))
    for folder, root in leftovers.items():
        if not os.path.isdir(root):
            continue
        for name in sorted(os.listdir(root)):
            source = os.path.join(root, name)
            if os.path.isdir(source):
                _home_for(name, "")
                _merge(source, os.path.join(session_paths.session_dir(name), folder))
        _remove_if_empty(root)
    kept_root = os.path.join(data, "tool_results")
    if os.path.isdir(kept_root):
        for name in sorted(os.listdir(kept_root)):
            if name.endswith(".jsonl"):
                _home_for(name[:-6], "")
                _merge(
                    os.path.join(kept_root, name),
                    os.path.join(session_paths.tool_results_dir(name[:-6]), "kept.jsonl"),
                )
        _remove_if_empty(kept_root)
    notes_root = os.path.join(data, "session_memory")
    if os.path.isdir(notes_root):
        for name in sorted(os.listdir(notes_root)):
            if name.endswith(".md"):
                _home_for(name[:-3], "")
                _merge(
                    os.path.join(notes_root, name),
                    os.path.join(session_paths.session_dir(name[:-3]), SESSION_NOTES),
                )
        _remove_if_empty(notes_root)


def _move_one(session_id: str) -> None:
    if not session_paths.find_home(session_id):
        return
    target = session_paths.session_dir(session_id)
    for folder, source in _old_folders(session_id).items():
        _merge(source, os.path.join(target, folder))
    data = data_root()
    _merge(
        os.path.join(data, "tool_results", f"{session_id}.jsonl"),
        os.path.join(target, session_paths.TOOL_RESULTS, "kept.jsonl"),
    )


def repoint_agent_tasks(conn: sqlite3.Connection) -> None:
    """The task registry row of an agent names the events file of its
    journal: give it the path the journal has now."""
    if "agent_tasks" not in _tables(conn):
        return
    old_root = os.path.join(storage_root(), "agents") + os.sep
    rows = conn.execute(
        "SELECT task_id, output_path FROM agent_tasks WHERE output_path LIKE ?",
        (old_root.replace("%", "") + "%",),
    ).fetchall()
    for task_id, path in rows:
        parts = path[len(old_root) :].split(os.sep)
        if len(parts) != 3:
            continue
        for root in session_paths.session_folders(session_paths.SUBAGENTS):
            moved = os.path.join(root, parts[1], parts[2])
            if os.path.exists(moved):
                conn.execute(
                    "UPDATE agent_tasks SET output_path = ? WHERE task_id = ?", (moved, task_id)
                )
                break


# ── 4. memory ────────────────────────────────────────────────────────────────

_WRITER_STATE = (".cursor.json", ".dream_meta.json")


def _known_workspaces(conn: sqlite3.Connection) -> list[str]:
    """Workspace paths the app knows: the sessions, the recent list and the
    connected workspace."""
    found: list[str] = []
    if "workspace_path" in _columns(conn, "sessions"):
        found += [
            r[0] for r in conn.execute("SELECT DISTINCT workspace_path FROM sessions") if r[0]
        ]
    for name in ("recent_workspaces.json", "workspace_config.json"):
        try:
            with open(os.path.join(data_root(), name), encoding="utf-8") as f:
                value = json.load(f)
        except (OSError, ValueError):
            continue
        entries = value if isinstance(value, list) else [value]
        for entry in entries:
            path = entry.get("path") if isinstance(entry, dict) else entry
            if isinstance(path, str) and path:
                found.append(path)
    return list(dict.fromkeys(found))


def _fresh_index(folder: str) -> None:
    """Make MEMORY.md of a moved folder from its fact files. The old index
    was made by the app from the same headers, so nothing of the user's is
    lost with it."""
    from server.memory.memdir import ENTRYPOINT_NAME, sync_index

    for name in _WRITER_STATE:
        try:
            os.remove(os.path.join(folder, name))
        except FileNotFoundError:
            pass
    try:
        os.remove(os.path.join(folder, ENTRYPOINT_NAME))
    except FileNotFoundError:
        pass
    sync_index(folder)


def move_memory(conn: sqlite3.Connection) -> None:
    """Move the old project memory folders into the project folders (the
    folder names are the same), then the old global folder to its new place,
    and give each project folder that has a known workspace its project.json."""
    data = data_root()
    old_projects = os.path.join(data, "memory")
    old_global = os.path.join(data, "global_memory")
    if not os.path.isdir(old_global) and not _has_old_project_memory(old_projects):
        return
    moved: list[str] = []
    if os.path.isdir(old_projects):
        for name in sorted(os.listdir(old_projects)):
            source = os.path.join(old_projects, name)
            if not os.path.isdir(source):
                continue
            if name == "default":
                # Memory kept with no workspace: it is global memory.
                target = old_global
            else:
                target = os.path.join(
                    session_paths.projects_root(), name, session_paths.MEMORY_FOLDER
                )
                moved.append(target)
            _merge(source, target)
    global_dir = session_paths.global_memory_dir()
    _merge(old_global, global_dir)
    for folder in (global_dir, *moved):
        if os.path.isdir(folder):
            _fresh_index(folder)
    for folder in moved:
        # A project the old app made a memory folder for and never wrote to.
        _remove_if_empty(folder)
        _remove_if_empty(os.path.dirname(folder))
    for workspace in _known_workspaces(conn):
        if os.path.isdir(
            os.path.join(session_paths.projects_root(), session_paths.project_name(workspace))
        ):
            session_paths.project_dir(workspace)


def _has_old_project_memory(folder: str) -> bool:
    """Whether ``<data>/memory`` still holds the old project folders (a
    folder for each workspace) and not the new global memory (fact files)."""
    try:
        names = os.listdir(folder)
    except OSError:
        return False
    return any(os.path.isdir(os.path.join(folder, n)) for n in names)


def carry_memory_switch() -> None:
    """A user who had the old memory flag off keeps memory off."""
    from server.infrastructure import config

    with config.USER_CONFIG_LOCK:
        if not os.path.exists(config._user_config_path()):
            return
        user = config._load_user_config()
        flags = user.get("feature_flags")
        if isinstance(flags, dict) and flags.get("auto_memory") is False and "memory" not in user:
            user["memory"] = False
            config.save_config(user)


# ── 5 and 6. the marker and the schema ───────────────────────────────────────


def move_files(conn: sqlite3.Connection, db_path: str) -> dict:
    """Steps 1 to 5. Returns what the marker holds. A database made after
    the sessions moved to files has nothing to back up."""
    backup = ""
    if "chat_history" in _columns(conn, "sessions"):
        backup = backup_database(db_path)
    written = export_sessions(conn)
    move_session_folders(conn)
    repoint_agent_tasks(conn)
    move_memory(conn)
    carry_memory_switch()
    record = {
        "finished_at": datetime.now(UTC).isoformat(),
        "sessions_written": written,
        "backup": backup,
    }
    os.makedirs(data_root(), exist_ok=True)
    _write_json(marker_path(), record)
    return record


def drop_old_schema(conn: sqlite3.Connection) -> None:
    """Step 6, on the migration's own connection: the index rows are made
    from the files, then the columns and the table the files replace go."""
    from server.infrastructure.session_fts import clear as clear_search
    from server.infrastructure.sessions import _INDEX_COLUMNS, _index_row

    conn.row_factory = sqlite3.Row
    present = _columns(conn, "sessions")
    for column, typedef in _INDEX_COLUMNS:
        if column not in present:
            conn.execute(f"ALTER TABLE sessions ADD COLUMN {column} {typedef}")
    clear_search(conn)
    conn.execute("DELETE FROM sessions")
    for name, path in session_store.stored():
        try:
            _index_row(conn, session_store.read_session(path, name))
        except (OSError, ValueError) as e:
            log.error("storage migration: %s is not readable and is not indexed (%s)", path, e)
    present = _columns(conn, "sessions")
    for column in OLD_SESSION_COLUMNS:
        if column in present:
            conn.execute(f"ALTER TABLE sessions DROP COLUMN {column}")
    conn.execute("DROP TABLE IF EXISTS tasks")


def compact_database(db_path: str) -> bool:
    """Give the space of the dropped columns back to the disk. The columns
    held every transcript, so the file is mostly free pages after the move.
    Runs outside the migration (VACUUM needs no open transaction) and only
    when more than half of the file is free. Returns whether it ran."""
    conn = sqlite3.connect(db_path)
    try:
        free = conn.execute("PRAGMA freelist_count").fetchone()[0]
        pages = conn.execute("PRAGMA page_count").fetchone()[0]
        if not pages or free * 2 < pages:
            return False
        conn.execute("VACUUM")
        return True
    finally:
        conn.close()


def run(conn: sqlite3.Connection, db_path: str) -> None:
    """The whole migration. The file moves run once (the marker says so);
    the schema step runs on every call until the old columns are gone."""
    if not os.path.exists(marker_path()):
        record = move_files(conn, db_path)
        log.info(
            "storage migration: %d sessions written to files; the database backup is %s",
            record["sessions_written"],
            record["backup"] or "(none: the database held no session content)",
        )
    drop_old_schema(conn)

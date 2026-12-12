import asyncio
import logging
import os
import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import NamedTuple

from fastapi import APIRouter

from server.infrastructure import session_paths, session_settings, session_store
from server.infrastructure.paths import storage_root
from server.infrastructure.session_store import Session

log = logging.getLogger("whisper-studio")

router = APIRouter(tags=["sessions"])

STORAGE_DIR = storage_root()
DB_PATH = os.path.join(STORAGE_DIR, "sessions.db")

# Roles that are part of the *prompt* sent to Claude. Anything else
# (cron_event, future system_internal, etc.) is UI-only and must be
# filtered out before building the Bedrock messages array.
PROMPT_ROLES = frozenset({"user", "assistant"})

# Agent report rows (reports delivered outside a live turn) kept per session;
# the full records stay in the task registry and the on-disk journals.
MAX_AGENT_REPORTS_PER_SESSION = 20
# Background command results (server/tasks/wake.py) kept per session; the
# whole output stays in the task registry and its output file.
MAX_TASK_REPORTS_PER_SESSION = 50
# Hard cap on inline cron_event rows kept in chat_history per session.
# Older cron_events are dropped on append; the durable per-run record
# lives in the cron_runs table (see server/cron_history.py), so the
# Settings panel's history drawer never loses data when the cap trims.
MAX_CRON_EVENTS_PER_SESSION = 50

# Hard cap on inline session_message rows (cross-session messages) kept per
# session. Tighter than the cron cap: these are meant to be read promptly,
# and unlike cron there's no separate durable table backing them, so this
# doubles as the loop-protection backstop if two sessions keep messaging
# each other.
MAX_SESSION_MESSAGES_PER_SESSION = 50

# Well-known pinned session that catches cron runs whose owning session was
# deleted or archived, so a firing is never emitted into the void. Rendered
# in the sidebar like any pinned session; guarded from deletion.
CRON_INBOX_ID = "__cron_inbox__"
CRON_INBOX_TITLE = "Scheduled Reports"

# Per-session asyncio locks shared by append_message and the session
# save endpoints. Both writers must hold the lock to prevent the
# frontend's UPSERT from clobbering background cron appends.
_session_locks: dict[str, asyncio.Lock] = {}


def _lock_for(session_id: str) -> asyncio.Lock:
    # setdefault is a single atomic dict op, so two coroutines racing to create
    # the lock for a new session always get the SAME object (the throwaway
    # Lock() when the key already exists is negligible). A get/if-None/assign
    # would be a check-then-act that could hand out two different locks.
    return _session_locks.setdefault(session_id, asyncio.Lock())


# The sessions table is an index of the session files
# (server/infrastructure/session_store.py): what the session list and the
# search need, and nothing a file does not hold. Columns added after the base
# table are replayed in _ensure_db, so a table made by an older checkout ends
# up with the current shape; migration 028 moved the sessions to files and
# dropped the content columns the table had before.
_INDEX_COLUMNS = (
    ("workspace_path", "TEXT DEFAULT ''"),
    ("pinned", "INTEGER DEFAULT 0"),
    ("archived", "INTEGER DEFAULT 0"),
    ("segment_count", "INTEGER DEFAULT 0"),
    ("chat_count", "INTEGER DEFAULT 0"),
    # The time of the newest user or assistant row ('' for none). Migration
    # 037 fills it for the rows an older checkout made.
    ("last_message_at", "TEXT DEFAULT ''"),
)


def _ensure_db():
    os.makedirs(STORAGE_DIR, exist_ok=True)
    with _get_conn() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS sessions (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL DEFAULT 'Untitled Session',
                custom_title INTEGER NOT NULL DEFAULT 0,
                generated_title INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)
        present = {row["name"] for row in conn.execute("PRAGMA table_info(sessions)").fetchall()}
        for col, typedef in _INDEX_COLUMNS:
            if col not in present:
                conn.execute(f"ALTER TABLE sessions ADD COLUMN {col} {typedef}")
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_sessions_updated
            ON sessions(updated_at DESC)
        """)
        # Full-text mirror of the session files.
        from server.infrastructure.session_fts import ensure_fts

        ensure_fts(conn)


@contextmanager
def _get_conn():
    conn = sqlite3.connect(DB_PATH, timeout=5.0)
    conn.row_factory = sqlite3.Row
    # WAL allows readers and a single writer to proceed concurrently;
    # busy_timeout makes us wait (instead of raising) when the writer is held.
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA synchronous=NORMAL")
    except sqlite3.DatabaseError as e:
        log.warning("failed to set sqlite pragmas: %s", e)
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


# ── the session files and their index ────────────────────────────────────────


def load_session(session_id: str) -> Session | None:
    """The stored session, read from its file, or None."""
    return session_store.load(session_id) if session_id else None


def last_message_at(history: list) -> str:
    """The timestamp of the newest user or assistant row of ``history``, as
    the row stores it, or '' when there is none. Only a message moves it: a
    rename, a flag or a model change leaves the rows as they are."""
    newest: tuple[datetime, str] | None = None
    for row in history:
        if not isinstance(row, dict) or row.get("role") not in PROMPT_ROLES:
            continue
        at = _row_time(row)
        if at is not None and (newest is None or at > newest[0]):
            newest = (at, row["timestamp"])
    return newest[1] if newest else ""


def _index_row(conn, session: Session) -> None:
    """Write the index row and the search rows of ``session``."""
    conn.execute(
        """
        INSERT INTO sessions (id, title, custom_title, generated_title, created_at,
                              updated_at, workspace_path, pinned, archived,
                              segment_count, chat_count, last_message_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            title=excluded.title, custom_title=excluded.custom_title,
            generated_title=excluded.generated_title, created_at=excluded.created_at,
            updated_at=excluded.updated_at, workspace_path=excluded.workspace_path,
            pinned=excluded.pinned, archived=excluded.archived,
            segment_count=excluded.segment_count, chat_count=excluded.chat_count,
            last_message_at=excluded.last_message_at
        """,
        (
            session.id,
            session.title,
            int(session.custom_title),
            int(session.generated_title),
            session.created_at,
            session.updated_at,
            session.workspace_path,
            int(session.pinned),
            int(session.archived),
            len(session.segments),
            len(session.chat_history),
            last_message_at(session.chat_history),
        ),
    )
    from server.infrastructure.session_fts import reindex_session

    reindex_session(
        conn, session.id, session.chat_history, segments=session.segments, title=session.title
    )


def store_session(session: Session) -> None:
    """Write ``session`` to its file, then to the index. The file is written
    first: it is the session, and the index can be built from it again. A
    chat row with no ``id`` gets one here, whoever wrote the row."""
    session_store.stamp_ids(session.chat_history)
    session_store.save(session)
    with _get_conn() as conn:
        _index_row(conn, session)


def new_session(session_id: str, *, title: str = "New Session", now: str = "") -> Session:
    """A session that is not stored yet."""
    now = now or datetime.now(UTC).isoformat()
    return Session(id=session_id, title=title, created_at=now, updated_at=now)


def rebuild_index() -> int:
    """Build the index again from the session files: every row and every
    search row. Returns the number of sessions. A file that cannot be read
    is logged and left out; it stays on disk."""
    sessions: list[Session] = []
    for name, path in session_store.stored():
        try:
            sessions.append(session_store.read_session(path, name))
        except (OSError, ValueError) as e:
            log.error("session index: %s is not readable and is left out (%s)", path, e)
    with _get_conn() as conn:
        from server.infrastructure.session_fts import clear as _clear_fts

        _clear_fts(conn)
        conn.execute("DELETE FROM sessions")
        for session in sessions:
            _index_row(conn, session)
    return len(sessions)


def sync_index() -> tuple[int, int]:
    """Make the index agree with the files that are on disk now: a file with
    no row gets one, and a row with no file goes. Returns (added, removed).
    Run at startup, so a file that was copied in, restored or deleted while
    the app was closed shows in the session list."""
    on_disk = dict(session_store.stored())
    with _get_conn() as conn:
        indexed = {row["id"] for row in conn.execute("SELECT id FROM sessions").fetchall()}
    known = {session_paths.safe_id(i): i for i in indexed}
    added = removed = 0
    for name, path in on_disk.items():
        if name in known:
            continue
        try:
            session = session_store.read_session(path, name)
        except (OSError, ValueError) as e:
            log.error("session index: %s is not readable and is left out (%s)", path, e)
            continue
        with _get_conn() as conn:
            _index_row(conn, session)
        added += 1
    gone = [session_id for name, session_id in known.items() if name not in on_disk]
    if gone:
        from server.infrastructure.session_fts import drop_session as _drop_fts

        with _get_conn() as conn:
            for session_id in gone:
                conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
                _drop_fts(conn, session_id)
        removed = len(gone)
    return added, removed


def session_to_dict(session: Session) -> dict:
    """A session as the client reads it."""
    return {
        "id": session.id,
        "title": session.title,
        "customTitle": session.custom_title,
        "generatedTitle": session.generated_title,
        "createdAt": session.created_at,
        "date": session.updated_at,
        "segments": session.segments,
        "chatHistory": session.chat_history,
        "speakerNames": session.speaker_names,
        "workspacePath": session.workspace_path,
        "historyRev": session.history_rev,
        "modelSettings": dict(session.model_settings),
    }


def list_session_summaries() -> list[dict]:
    """Sidebar rows for every session, newest first, from the index alone:
    no session file is opened for the list. ``folderMissing`` marks a
    session whose folder is no longer on disk (moved or deleted).
    ``lastMessageAt`` is the time of the newest user or assistant message
    ('' for a session with none)."""
    exists: dict[str, bool] = {}

    def missing(path: str) -> bool:
        if not path:
            return False
        if path not in exists:
            exists[path] = os.path.isdir(path)
        return not exists[path]

    with _get_conn() as conn:
        rows = conn.execute(
            """
            SELECT id, title, custom_title, generated_title, created_at, updated_at,
                   workspace_path, pinned, archived, segment_count, chat_count,
                   last_message_at
            FROM sessions ORDER BY updated_at DESC
            """
        ).fetchall()
    return [
        {
            "id": r["id"],
            "title": r["title"],
            "customTitle": bool(r["custom_title"]),
            "generatedTitle": bool(r["generated_title"]),
            "createdAt": r["created_at"],
            "date": r["updated_at"],
            "segmentCount": int(r["segment_count"] or 0),
            "chatCount": int(r["chat_count"] or 0),
            "workspacePath": r["workspace_path"] or "",
            "folderMissing": missing(r["workspace_path"] or ""),
            "pinned": bool(r["pinned"]),
            "archived": bool(r["archived"]),
            "lastMessageAt": r["last_message_at"] or "",
        }
        for r in rows
    ]


def _session_message_prompt_view(msg: dict) -> dict:
    """Reshape a persisted session_message row into a valid API turn.

    The stored role is "session_message" (UI-only per PROMPT_ROLES, so it
    renders as a SessionMessageCard on resume and survives the frontend's
    save-merge like cron_event does). But unlike cron_event, this content IS
    meant to reach the model, and Claude only accepts "user"/"assistant" as a
    message role, so it's relabeled "user" here with the sender named inline,
    never mutating the stored row.
    """
    payload = msg.get("sessionMessage") or {}
    sender = payload.get("from_title") or payload.get("from_session_id") or "another session"
    content = payload.get("content", "")
    return {
        "role": "user",
        "content": f'[Message from session "{sender}"]\n{content}',
        "timestamp": msg.get("timestamp"),
    }


def _agent_report_prompt_view(msg: dict) -> dict:
    """Reshape a persisted agent_report row into a user turn. The row lands
    when agent work finished with no live turn to carry it (the parent was
    cancelled, a detached or resumed agent ended); the next turn must see the
    reports, or the work is lost a second time."""
    payload = msg.get("agentReport") or {}
    name = payload.get("team_name") or "agents"
    reason = payload.get("reason") or "finished while no turn was running"
    parts = [
        f'[Agent reports from "{name}": {reason}. These were not shown to the user; '
        "relay what matters and how confident each report is.]"
    ]
    for a in payload.get("agents") or []:
        if not isinstance(a, dict):
            continue
        head = f"## {a.get('name') or a.get('agent_id') or 'agent'} ({a.get('agent_type') or 'general'})"
        state = a.get("stop_reason") or a.get("status") or ""
        turns = a.get("turns_used")
        meta = ", ".join(x for x in (state, f"{turns} rounds" if turns else "") if x)
        if meta:
            head += f" [{meta}]"
        if a.get("agent_id"):
            head += f" record: Job (action output) {a['agent_id']}"
        parts.append(head + "\n" + str(a.get("result") or "").strip())
    return {
        "role": "user",
        "content": "\n\n".join(parts),
        "timestamp": msg.get("timestamp"),
    }


def _agent_answer_prompt_view(msg: dict) -> dict:
    """An agent_answer row is the assistant's own reply, written by the wake
    turn after agent reports landed with no live turn; the model reads it as
    its previous assistant message so the conversation stays coherent."""
    payload = msg.get("agentAnswer") or {}
    return {
        "role": "assistant",
        "content": str(payload.get("text") or "").strip() or "(no answer was produced)",
        "timestamp": msg.get("timestamp"),
    }


def _task_report_prompt_view(msg: dict) -> dict:
    """A task_report row is the result of a background command the chat
    started, which finished after the turn that started it had ended: the
    model reads it as data in a user turn (server/tasks/wake.py)."""
    from server.tasks.wake import report_text

    return {
        "role": "user",
        "content": report_text(msg.get("taskReport") or {}),
        "timestamp": msg.get("timestamp"),
    }


def _question_cards_prompt_view(msg: dict) -> dict:
    """An assistant row that carries question cards (AskUser): the
    model reads each question with the user's answer, or that it has none,
    after the prose of the row. Without this the row reads as an empty reply,
    and the model asks the same question again in the next turn."""
    lines = []
    for q in msg.get("userQuestions") or []:
        if not isinstance(q, dict):
            continue
        line = f'[You asked with AskUser: "{q.get("question") or ""}"'
        options = "; ".join(str(o) for o in q.get("options") or [])
        if options:
            line += f" (options: {options})"
        answer = q.get("answer")
        if answer:
            line += f'. The user answered: "{answer}"]'
        elif q.get("answered"):
            line += ". The user answered it.]"
        else:
            line += ". The user did not answer it.]"
        lines.append(line)
    content = msg.get("content")
    text = content.strip() if isinstance(content, str) else ""
    return {**msg, "content": "\n\n".join(p for p in (text, *lines) if p)}


def _is_empty_reply(msg: dict) -> bool:
    """An assistant row with no text: what the chat keeps of a round that
    made only tool calls."""
    content = msg.get("content")
    return msg.get("role") == "assistant" and isinstance(content, str) and not content.strip()


def visible_chat_history(history: list[dict]) -> list[dict]:
    """Drop non-prompt roles before building a Bedrock request.

    cron_event (and any future UI-only role) lives in chat_history so the
    chat renders it on resume, but it must not enter Claude's context.
    session_message is the one exception: it's UI-only in storage (see
    PROMPT_ROLES) but IS meant to reach the model, so it's translated into a
    user turn rather than dropped. An assistant row with question cards gets
    the questions and their answers as text (_question_cards_prompt_view).
    An assistant row with no text and no question card is a row of tool
    calls only: the model gets no empty message for it (the client leaves it
    out of its request too, src/hooks/chatStream/history.ts).
    """
    if not history:
        return history
    # A /compact summary stands in for every row before it
    # (server/chat/compact_route.py): the model reads the summary as a user
    # turn and then only what came after it.
    marks = [i for i, m in enumerate(history) if m.get("role") == "compact_summary"]
    held: set = set()
    if marks:
        history = history[marks[-1] :]
        # The rows below a turn-end summary that it already covers (the ones
        # its turn read, and the turn's reply): the summary holds them, so
        # the model does not read them again (_held_rows; the client drops
        # them too, src/hooks/chatStream/history.ts).
        summary = history[0].get("compactSummary")
        if isinstance(summary, dict) and isinstance(summary.get("held"), list):
            held = {i for i in summary["held"] if isinstance(i, str)}
    out = []
    for m in history:
        if held and m.get("id") in held:
            continue
        role = m.get("role")
        if role == "compact_summary":
            out.append({"role": "user", "content": m.get("content", "")})
        elif role in PROMPT_ROLES:
            if m.get("userQuestions"):
                out.append(_question_cards_prompt_view(m))
            elif not _is_empty_reply(m):
                out.append(m)
        elif role == "session_message":
            out.append(_session_message_prompt_view(m))
        elif role == "agent_report":
            out.append(_agent_report_prompt_view(m))
        elif role == "agent_answer":
            out.append(_agent_answer_prompt_view(m))
        elif role == "task_report":
            out.append(_task_report_prompt_view(m))
    return out


def _enforce_row_cap(history: list[dict], role: str, cap: int) -> list[dict]:
    """Keep at most ``cap`` rows of ``role``, dropping the oldest first.

    Rows of every other role are untouched.
    """
    positions = [i for i, m in enumerate(history) if m.get("role") == role]
    if len(positions) <= cap:
        return history
    drop = set(positions[: len(positions) - cap])
    return [m for i, m in enumerate(history) if i not in drop]


def _enforce_backend_row_caps(history: list[dict]) -> list[dict]:
    """Apply every backend-owned row's cap (cron_event, agent_report, agent_answer,
    task_report, session_message)."""
    history = _enforce_row_cap(history, "cron_event", MAX_CRON_EVENTS_PER_SESSION)
    history = _enforce_row_cap(history, "agent_report", MAX_AGENT_REPORTS_PER_SESSION)
    history = _enforce_row_cap(history, "agent_answer", MAX_AGENT_REPORTS_PER_SESSION)
    history = _enforce_row_cap(history, "task_report", MAX_TASK_REPORTS_PER_SESSION)
    history = _enforce_row_cap(history, "session_message", MAX_SESSION_MESSAGES_PER_SESSION)
    return history


def _ui_only_rows(history: list[dict]) -> list[dict]:
    """Return the subset of history that the backend owns (not the frontend).

    Used by save_session/beacon to merge cron_events written between the
    last frontend hydrate and the current PUT — otherwise the frontend's
    UPSERT would clobber them.
    """
    return [m for m in history if m.get("role") not in PROMPT_ROLES]


async def append_message(session_id: str, message: dict) -> bool:
    """Atomically append a message to a session's chat_history.

    Holds the per-session asyncio.Lock so a concurrent frontend PUT
    cannot interleave a read-modify-write. Returns False if the session
    does not exist.
    """
    async with _lock_for(session_id):
        return await asyncio.get_event_loop().run_in_executor(
            None, _append_message_sync, session_id, message
        )


def _append_message_sync(session_id: str, message: dict) -> bool:
    now = datetime.now(UTC).isoformat()
    with session_store.locked(session_id):
        # The frontend dispatches session creation fire-and-forget, so an
        # out-of-band writer (the cron scheduler firing into a session that
        # was just made) can land here before the session is stored. It is
        # stored now so the message lands; the next client save fills in the
        # title.
        session = load_session(session_id) or new_session(session_id, now=now)
        session.chat_history = _enforce_backend_row_caps([*session.chat_history, message])
        session.updated_at = now
        store_session(session)
    return True


def _row_time(row: dict) -> datetime | None:
    """A row's timestamp as an aware datetime (a naive one is UTC), or None."""
    value = row.get("timestamp")
    if not isinstance(value, str) or not value:
        return None
    try:
        at = datetime.fromisoformat(value)
    except ValueError:
        return None
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def _summary_limit(row: dict) -> tuple[datetime | None, frozenset]:
    """What a compact_summary row holds: the time the history it summarizes
    ended, and the ids of the earlier rows it does not hold.

    A background summary keeps both in its compactSummary: ``through`` (the
    start of the turn's last model call) and ``unread`` (the rows the turn
    did not read, server/chat/turn_end_compaction.py unread_rows). The
    row of /compact holds every row before its own time."""
    info = row.get("compactSummary")
    info = info if isinstance(info, dict) else {}
    through = _row_time({"timestamp": info.get("through")}) or _row_time(row)
    unread = info.get("unread")
    ids = [i for i in unread if isinstance(i, str)] if isinstance(unread, list) else []
    return through, frozenset(ids)


def _after_through(message: dict, through: datetime | None) -> bool:
    """A row the summary does not hold by its time: not an assistant row,
    and after the time the summarized history ended."""
    when = _row_time(message)
    return (
        through is not None
        and message.get("role") != "assistant"
        and when is not None
        and when > through
    )


def _summary_index(history: list[dict], row: dict) -> int:
    through, unread = _summary_limit(row)
    for i, message in enumerate(history):
        if message.get("id") in unread or _after_through(message, through):
            return i
    return len(history)


def _held_rows(history: list[dict], index: int, row: dict) -> list[str]:
    """The ids of the rows below a compact_summary row stored at ``index``
    that it holds all the same.

    The row goes before the first row it names as unread, so a row the
    summarized turn read (a result it took from its inbox, its own reply)
    can come after an unread one. Each row from ``index`` on, up to the
    first row after the time its history ended (_after_through), is held,
    unless the row names it as unread. The next request leaves out each row
    the summary names as held (src/hooks/chatStream/history.ts), and the
    next summary does not name it as unread (turn_end_compaction.unread_rows),
    so the model does not get it twice."""
    through, unread = _summary_limit(row)
    held = []
    for message in history[index:]:
        if _after_through(message, through):
            break
        row_id = message.get("id")
        if (
            isinstance(row_id, str)
            and row_id
            and row_id not in unread
            and message.get("role") != "compact_summary"
        ):
            held.append(row_id)
    return held


def place_compact_summary(history: list[dict], row: dict) -> list[dict]:
    """The history with a compact_summary row at its place.

    The row goes before the first row it does not hold (_summary_limit): a
    row it names as unread, or a row after the time its history ended that
    is not an assistant row (the reply of the summarized turn is an
    assistant row, written when its stream ended). Else it goes at the end.
    A message or a report the summary does not hold therefore stays after
    it: the summary stands in for every row before it
    (visible_chat_history), so a row placed before it that it does not hold
    would be lost to the model. The client places the row with the same
    rule (src/utils/compactSummaryPlace.ts)."""
    index = _summary_index(history, row)
    return [*history[:index], row, *history[index:]]


def _time_at(history: list[dict], index: int, now: datetime) -> str:
    """The time of a row stored now at ``index``: not older than the row
    before it and not newer than the row after it, so the times of the rows
    agree with their order."""
    before = next((t for m in reversed(history[:index]) if (t := _row_time(m))), None)
    after = next((t for m in history[index:] if (t := _row_time(m))), None)
    when = now
    if after is not None and when > after:
        when = after
    if before is not None and when < before:
        when = before
    return when.isoformat()


async def history_rev_of(session_id: str) -> int | None:
    """The stored session's history_rev, or None when there is no session."""
    session = await asyncio.to_thread(load_session, session_id)
    return None if session is None else session.history_rev


async def add_compact_summary(
    session_id: str, row: dict, *, history_rev: int, unread_of
) -> dict | None:
    """Store the compact_summary row of a turn at its place in the session's
    history (place_compact_summary) and return the stored row.

    ``history_rev`` is the revision of the chat the turn's history came
    from. ``unread_of`` gets the stored history and returns the ids of the
    rows the turn did not read (turn_end_compaction.unread_rows): the stored
    row names them, names the rows below it that it holds (_held_rows), and
    has the time of its position (_time_at).

    Returns None, and stores nothing, when the session does not exist (a
    summary never makes a session again) or when a versions operation
    changed the chat since (an edit, a delete, a switch or a Clear,
    server/infrastructure/session_versions.py): the summary can hold turns
    that are no longer in the chat."""
    async with _lock_for(session_id):
        return await asyncio.get_event_loop().run_in_executor(
            None, _add_compact_summary_sync, session_id, row, history_rev, unread_of
        )


def _add_compact_summary_sync(
    session_id: str, row: dict, history_rev: int, unread_of
) -> dict | None:
    with session_store.locked(session_id):
        session = load_session(session_id)
        if session is None or session.history_rev != history_rev:
            return None
        history = session.chat_history
        info = dict(row.get("compactSummary") or {})
        info["unread"] = unread_of(history)
        row = {**row, "compactSummary": info}
        index = _summary_index(history, row)
        info["held"] = _held_rows(history, index, row)
        now = datetime.now(UTC)
        row["timestamp"] = _time_at(history, index, now)
        session.chat_history = [*history[:index], row, *history[index:]]
        session.updated_at = now.isoformat()
        store_session(session)
    return row


def get_session_meta(session_id: str) -> dict | None:
    """Lightweight {title, archived} lookup, or None if the session is gone.

    Used by the cron scheduler to decide where a firing should land (owning
    session vs the Scheduled Reports inbox) and to label the settings panel.
    """
    if not session_id:
        return None
    with _get_conn() as conn:
        row = conn.execute(
            "SELECT title, archived FROM sessions WHERE id = ?", (session_id,)
        ).fetchone()
    if not row:
        return None
    return {"title": row["title"], "archived": bool(row["archived"])}


def ensure_cron_inbox() -> str:
    """Create (idempotently) the pinned Scheduled Reports inbox session and
    return its id. Cron routes orphaned/archived firings here."""
    with session_store.locked(CRON_INBOX_ID):
        session = load_session(CRON_INBOX_ID)
        if session is None:
            session = new_session(CRON_INBOX_ID, title=CRON_INBOX_TITLE)
            session.custom_title = True
        elif session.pinned:
            return CRON_INBOX_ID
        # Pinned, so it floats to the top of the sidebar.
        session.pinned = True
        store_session(session)
    return CRON_INBOX_ID


def move_stored_session(session_id: str, folder: str) -> Session:
    """Move a stored session to ``folder`` ("" for no folder) with all of its
    files (session_paths.move_session) and index it again. Returns the moved
    session. The caller makes sure no turn of the session runs."""
    with session_store.locked(session_id):
        if load_session(session_id) is None:
            raise FileNotFoundError(f"No stored session {session_id}")
        session_paths.move_session(session_id, folder)
        session = load_session(session_id)
        with _get_conn() as conn:
            _index_row(conn, session)
    return session


def update_session(session_id: str, change) -> Session | None:
    """Read the stored session, apply ``change(session)`` and store it.
    Returns the stored session, or None when there is none. ``change`` may
    return False to say it changed nothing: the session is then not written."""
    with session_store.locked(session_id):
        session = load_session(session_id)
        if session is None:
            return None
        if change(session) is not False:
            store_session(session)
        return session


class SaveResult(NamedTuple):
    """What a client save did to the stored chat history (_upsert_session)."""

    # The stored chat history is not the one the save sent: the client loads
    # it again.
    stale: bool
    # The stored version of each row the save changed or sent as stored
    # with another version, by row id (_with_stored_versions).
    revs: dict[str, int]


def _row_id(row) -> str | None:
    value = row.get("id") if isinstance(row, dict) else None
    return value if isinstance(value, str) and value else None


def _row_rev(row: dict) -> int:
    """The version of a row: how many times a save changed it. A row that
    was never changed has none."""
    rev = row.get("rev")
    return rev if isinstance(rev, int) and not isinstance(rev, bool) and rev > 0 else 0


def _carry_legacy_ids(saved: list, stored: list) -> None:
    """Give a saved row with no id the id of the stored row with the same
    role and time, when only one row can be meant: one saved row with no id
    and one stored row have that role and time, and no saved row holds the
    id of that stored row. Each stored row has an id (store_session), and
    the client stamps each row it adds, so only a copy of a row from before
    rows had ids comes with none. A row with no id that matches no stored
    row, or more than one, is a new row."""
    held = {_row_id(row) for row in saved}
    stored_at: dict[tuple, list] = {}
    for row in stored:
        if isinstance(row, dict) and row.get("timestamp"):
            stored_at.setdefault((row.get("role"), row["timestamp"]), []).append(row)
    saved_at: dict[tuple, list] = {}
    for row in saved:
        if isinstance(row, dict) and not _row_id(row) and row.get("timestamp"):
            saved_at.setdefault((row.get("role"), row["timestamp"]), []).append(row)
    for key, rows in saved_at.items():
        olds = stored_at.get(key, [])
        if len(rows) == 1 and len(olds) == 1 and _row_id(olds[0]) not in held:
            rows[0]["id"] = olds[0]["id"]


def _without_rev(row: dict) -> dict:
    return {k: v for k, v in row.items() if k != "rev"}


def _with_stored_versions(saved: list, stored: list) -> tuple[list, dict[str, int], bool]:
    """The rows of a client save, each one checked against the stored row
    with the same id. Returns the rows, the stored version of each row the
    save changed or sent as stored with another version, and whether a
    change was refused.

    A saved row that says the same as the stored row is the stored row. A
    saved row that says something else is a change of the row in place (an
    answer on a question card, the outcome of an approved action). The
    change is taken only when the save has the version of the stored row
    (``rev``): the window made the change on the row as it is stored, and
    the row then gets the next version. A save with another version comes
    from a window that holds an old copy of the row. The stored row stays,
    so an old copy without the answer does not take out a stored answer.

    A saved row that says the same as the stored row with another version
    (a retry of a save whose answer was lost) also gets the stored version:
    the window then holds the row as stored and can change it again. A
    refused row gets none, or the window could write its old copy over the
    stored row with the next save."""
    by_id: dict[str, dict] = {}
    for row in stored:
        if _row_id(row):
            by_id.setdefault(row["id"], row)
    rows: list = []
    revs: dict[str, int] = {}
    refused = False
    for row in saved:
        old = by_id.get(_row_id(row))
        if old is None:
            rows.append(row)
        elif _without_rev(row) == _without_rev(old):
            rows.append(old)
            if _row_rev(row) != _row_rev(old):
                revs[old["id"]] = _row_rev(old)
        elif _row_rev(row) == _row_rev(old):
            revs[old["id"]] = _row_rev(old) + 1
            rows.append({**row, "rev": revs[old["id"]]})
        else:
            rows.append(old)
            refused = True
    return rows, revs, refused


def _with_rows_the_save_lacks(saved: list, stored: list) -> tuple[list, bool]:
    """A client save of the stored revision, with each stored user or
    assistant row it does not hold put back at its place. Returns the
    history and whether a row was put back.

    A row is the same row only when it has the same id. Two windows can
    each add a user row in the same millisecond: the two rows have the same
    role and time and are two rows.

    A window takes a row out of the chat only through a versions operation,
    which raises the revision. A save of the same revision that lacks a
    stored row therefore comes from a window that never held it: another
    window wrote it. Each such row goes after the last stored row before it
    that the save holds, before the rows only the save has."""
    index_of: dict[str, int] = {}
    for i, row in enumerate(saved):
        if _row_id(row):
            index_of.setdefault(row["id"], i)
    lost: dict[int, list] = {}
    at = 0
    for row in stored:
        index = index_of.get(_row_id(row))
        if index is not None:
            at = max(at, index + 1)
        elif row.get("role") in PROMPT_ROLES:
            lost.setdefault(at, []).append(row)
    if not lost:
        return saved, False
    merged: list = []
    for i, row in enumerate(saved):
        merged.extend(lost.get(i, ()))
        merged.append(row)
    merged.extend(lost.get(len(saved), ()))
    return merged, True


def _upsert_session(
    session_id: str,
    *,
    title: str,
    custom_title: bool,
    generated_title: bool,
    created_at: str,
    updated_at: str,
    segments: list,
    chat_history_frontend: list,
    speaker_names: dict,
    history_rev: int = 0,
    folder: str = "",
    model_settings: dict | None = None,
) -> SaveResult:
    """Store a client save, merging backend-owned UI-only chat_history rows
    (e.g. cron_event entries appended by the cron daemon) into the
    frontend's submitted chat history so they survive the save.

    Only the client's own fields are written. The rest of the session is the
    server's (its folder, which is where its file is, and the sidebar flags)
    and stays as stored. ``folder`` is used only by the first save, which
    makes the session's home.

    ``updated_at`` is taken only when the save changes the session. The
    client re-saves every open session with its clock as updatedAt (on a
    timer, on switch, eviction and unload), so storing it unconditionally
    moved an untouched old session into Today just for being opened. A save
    that changes nothing writes nothing.

    ``model_settings`` only fills the keys the stored session lacks
    (session_settings.filled), and a fill alone never moves ``updated_at``.

    ``history_rev`` is the version count of the chat history the client
    held when it sent the save. A lower count than the stored one means the
    save left before a versions operation (an edit, a delete, a switch;
    server/infrastructure/session_versions.py) changed the history: its chat
    history is stale and is not written, or it would bring back the rows the
    operation took out. The other fields are still written.

    In a save of the stored revision, a saved row and a stored row are the
    same row when they have the same id (_carry_legacy_ids gives a row from
    before rows had ids its id). Three things can make the stored chat
    history differ from the one the save sent:

    - The save lacks a stored user or assistant row: a window that never
      held it sent the save (another window of the session wrote the row).
      The row stays, and the rows of the save are added
      (_with_rows_the_save_lacks).
    - The save changes a stored row and does not have its version: the
      stored row stays (_with_stored_versions).
    - The save lacks a row the server wrote (a report, a summary): the row
      stays, as before.

    ``stale`` is True in the first two cases and for a lower history_rev:
    the client loads the stored chat history again. ``revs`` has the stored
    version of each row the save changed, or sent as stored with another
    version, so the window that sent it can change the row again.
    """
    with session_store.locked(session_id):
        stored = load_session(session_id)
        merged_history = chat_history_frontend
        revs: dict[str, int] = {}
        stale = stored is not None and history_rev < stored.history_rev
        if stale:
            merged_history = stored.chat_history
        elif stored is not None:
            _carry_legacy_ids(chat_history_frontend, stored.chat_history)
            merged_history, revs, refused = _with_stored_versions(
                chat_history_frontend, stored.chat_history
            )
            merged_history, lacks = _with_rows_the_save_lacks(merged_history, stored.chat_history)
            stale = refused or lacks
            backend_owned = _ui_only_rows(stored.chat_history)
            if backend_owned:
                # Append all backend-owned rows that aren't already in
                # the frontend payload (frontend will start including
                # them once it re-hydrates). A compact_summary row goes to
                # its place instead: it stands in for every row before it.
                held = {_row_id(m) for m in merged_history}
                missing = [m for m in backend_owned if _row_id(m) not in held]
                merged_history = list(merged_history) + [
                    m for m in missing if m.get("role") != "compact_summary"
                ]
                for m in missing:
                    if m.get("role") == "compact_summary":
                        merged_history = place_compact_summary(merged_history, m)
        merged_history = _enforce_backend_row_caps(merged_history)
        written = {
            "title": title,
            "custom_title": bool(custom_title),
            "generated_title": bool(generated_title),
            "segments": segments,
            "chat_history": merged_history,
            "speaker_names": speaker_names,
        }
        settings = session_settings.filled(stored.model_settings if stored else {}, model_settings)
        edited = stored is None or any(getattr(stored, n) != v for n, v in written.items())
        if not edited and settings is None:
            return SaveResult(stale, revs)
        if stored is None:
            # The first save makes the session's home: the folder the client
            # started it in ("" for none). Later saves never move it.
            session = new_session(session_id, now=created_at)
            session.workspace_path = folder
        else:
            session = stored
        if edited:
            for name, value in written.items():
                setattr(session, name, value)
            session.updated_at = updated_at
        if settings is not None:
            session.model_settings = settings
        store_session(session)
        return SaveResult(stale, revs)


def _delete_session_sync(session_id: str) -> None:
    """Remove every trace of a session: its file and folder, its index row,
    all child rows, the on-disk speaker profile, and the per-session
    in-memory caches. The
    one exception is its cost rows: spend that was billed stays in the cost
    log (shown as "Deleted session"), so range totals keep matching the bill.

    The parent ``sessions`` row is deleted here;
    ``clear_session_tasks`` owns the ``tasks`` table (+ its cache). The
    remaining helpers each clear one in-memory cache. All are best-effort
    and self-guarding, so one failure can't block the rest. Imports are
    function-local to avoid import cycles (same pattern as get_session).
    """
    from server import cwd_tracker, diarization, file_state
    from server.infrastructure.config import unlatch_session
    from server.tasks_tracker import clear_session_tasks
    from server.workflows.launch_policy import drop_session_grants

    # The transcript names the calls whose stored edits go with it.
    stored = None
    try:
        stored = load_session(session_id)
    except ValueError:
        log.warning("session delete: the file of %s is not readable", session_id, exc_info=True)
    with _get_conn() as conn:
        conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
        from server.infrastructure.session_fts import drop_session as _drop_fts

        _drop_fts(conn, session_id)
        # session_costs rows are NOT deleted: they are the spend history the
        # Costs tab and the budget caps read, and a deleted session's calls
        # were still billed. They show as "Deleted session" there.
        conn.execute("DELETE FROM attachments WHERE session_id = ?", (session_id,))

    # The texts the assistant's writes kept for the diff dialog
    # (server/workspace/edits.py) are part of the session too: those of the
    # active path and those of the versions kept in the session's versions
    # file (server/infrastructure/session_versions.py), which goes with the
    # session's folder below, as do its rewind copies.
    # A versions file that cannot be read costs only the stored versions'
    # records (left to the age prune), never those of the active path.
    try:
        from server.workspace.edits import forget_session_edits

        forget_session_edits(list(stored.chat_history) if stored else [])
    except Exception:
        log.warning("session delete: edit records cleanup failed for %s", session_id, exc_info=True)
    try:
        from server.infrastructure.session_versions import read_sidecar, stored_rows
        from server.workspace.edits import forget_session_edits

        forget_session_edits(stored_rows(read_sidecar(session_id)))
    except Exception:
        log.warning(
            "session delete: stored versions' edit records cleanup failed for %s",
            session_id,
            exc_info=True,
        )

    # The session's file and its own folder go: its scratch files, the
    # journals of its agents, the tool results kept for the export and for
    # their size, and its request snapshots.
    try:
        session_store.delete(session_id)
    except Exception:
        log.warning("session delete: folder cleanup failed for %s", session_id, exc_info=True)

    # Cron jobs owned by this session must not silently die: disable + flag
    # them orphaned (re-homeable) and repoint their run history to the inbox
    # so nothing is lost. Function-local import avoids an import cycle.
    try:
        from server.cron_scheduler import on_session_deleted

        on_session_deleted(session_id)
    except Exception:
        log.warning(
            "session delete: cron cascade failed for %s",
            session_id,
            exc_info=True,
        )

    for fn in (
        clear_session_tasks,
        diarization.drop_session,
        cwd_tracker.clear_session,
        file_state.clear_session,
        unlatch_session,  # drops the latched config snapshot
        drop_session_grants,  # drops per-session workflow approval grants
    ):
        try:
            fn(session_id)
        except Exception:
            log.warning(
                "session delete: %s cleanup failed for %s",
                getattr(fn, "__name__", fn),
                session_id,
                exc_info=True,
            )


# HTTP handlers live in the sibling routes module; importing it registers them
# on ``router`` via decorator side-effects. Imported here (after router and the
# data-access helpers it depends on are defined) so ``from
# server.infrastructure.sessions import router`` yields a fully-wired router.
from server.infrastructure import (  # noqa: E402,F401
    session_versions_routes,
    sessions_routes,
)

_ensure_db()

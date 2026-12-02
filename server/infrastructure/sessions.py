import asyncio
import json
import logging
import os
import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime

from fastapi import APIRouter

from server.infrastructure.paths import storage_root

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


# Columns bolted onto the base sessions schema by later migrations. Tests
# (and any other importer) reach this module without the app's migration
# runner, so _ensure_db must produce the full current schema itself; the
# migrations stay the upgrade path for databases the app owns and tolerate
# these columns already existing.
_MIGRATED_SESSION_COLUMNS = (
    ("workspace_path", "TEXT DEFAULT ''"),  # migration 002
    ("pinned", "INTEGER DEFAULT 0"),  # migration 005
    ("archived", "INTEGER DEFAULT 0"),  # migration 005
    ("goal", "TEXT DEFAULT ''"),  # migration 009 (WS-E goal loop)
    ("goal_state", "TEXT DEFAULT '{}'"),  # migration 009 (WS-E goal loop)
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
                updated_at TEXT NOT NULL,
                segments TEXT NOT NULL DEFAULT '[]',
                chat_history TEXT NOT NULL DEFAULT '[]',
                speaker_names TEXT NOT NULL DEFAULT '{}'
            )
        """)
        # Replay the additive column migrations so a table created by an
        # older checkout (or by the CREATE above on a fresh database) ends
        # up with the current schema either way.
        present = {row["name"] for row in conn.execute("PRAGMA table_info(sessions)").fetchall()}
        for col, typedef in _MIGRATED_SESSION_COLUMNS:
            if col not in present:
                conn.execute(f"ALTER TABLE sessions ADD COLUMN {col} {typedef}")
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_sessions_updated
            ON sessions(updated_at DESC)
        """)
        # Full-text mirror of session messages (migration 019 backfills it).
        from server.infrastructure.session_search import ensure_fts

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


def _stored_history(session_id: str, raw) -> list:
    """A session's stored chat_history as a list. A value that does not parse
    raises ValueError naming the session, so a write never replaces a history
    it could not read."""
    try:
        history = json.loads(raw or "[]")
    except (TypeError, ValueError) as e:
        raise ValueError(
            f"Session {session_id}: stored chat history is not valid JSON ({e})."
        ) from e
    if not isinstance(history, list):
        raise ValueError(f"Session {session_id}: stored chat history is not a list.")
    return history


def _row_to_dict(row):
    return {
        "id": row["id"],
        "title": row["title"],
        "customTitle": bool(row["custom_title"]),
        "generatedTitle": bool(row["generated_title"]),
        "createdAt": row["created_at"],
        "date": row["updated_at"],
        "segments": json.loads(row["segments"]),
        "chatHistory": json.loads(row["chat_history"]),
        "speakerNames": json.loads(row["speaker_names"]),
        "workspacePath": row["workspace_path"],
        "goal": row["goal"],
        "goalState": json.loads(row["goal_state"] or "{}"),
    }


def _row_to_summary(row):
    return {
        "id": row["id"],
        "title": row["title"],
        "customTitle": bool(row["custom_title"]),
        "generatedTitle": bool(row["generated_title"]),
        "createdAt": row["created_at"],
        "date": row["updated_at"],
        "segmentCount": len(json.loads(row["segments"])),
        "chatCount": len(json.loads(row["chat_history"])),
        "workspacePath": row["workspace_path"],
        "pinned": bool(row["pinned"]),
        "archived": bool(row["archived"]),
    }


def list_session_summaries() -> list[dict]:
    """Sidebar rows for every session, cheapest first.

    The summary needs only counts from the two JSON columns, so they are
    measured in SQL instead of parsing every session's full chat history and
    transcript just to take len()."""
    with _get_conn() as conn:
        rows = conn.execute(
            """
            SELECT id, title, custom_title, generated_title, created_at, updated_at,
                   workspace_path, pinned, archived,
                   CASE WHEN json_valid(segments) THEN json_array_length(segments) ELSE 0 END
                       AS segment_count,
                   CASE WHEN json_valid(chat_history) THEN json_array_length(chat_history)
                        ELSE 0 END AS chat_count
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
            "pinned": bool(r["pinned"]),
            "archived": bool(r["archived"]),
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
            head += f" record: task_output {a['agent_id']}"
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
    """An assistant row that carries question cards (ask_user_question): the
    model reads each question with the user's answer, or that it has none,
    after the prose of the row. Without this the row reads as an empty reply,
    and the model asks the same question again in the next turn."""
    lines = []
    for q in msg.get("userQuestions") or []:
        if not isinstance(q, dict):
            continue
        line = f'[You asked with ask_user_question: "{q.get("question") or ""}"'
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


def visible_chat_history(history: list[dict]) -> list[dict]:
    """Drop non-prompt roles before building a Bedrock request.

    cron_event (and any future UI-only role) lives in chat_history so the
    chat renders it on resume, but it must not enter Claude's context.
    session_message is the one exception: it's UI-only in storage (see
    PROMPT_ROLES) but IS meant to reach the model, so it's translated into a
    user turn rather than dropped. An assistant row with question cards gets
    the questions and their answers as text (_question_cards_prompt_view).
    """
    if not history:
        return history
    # A /compact summary stands in for every row before it
    # (server/chat/compact_route.py): the model reads the summary as a user
    # turn and then only what came after it.
    marks = [i for i, m in enumerate(history) if m.get("role") == "compact_summary"]
    if marks:
        history = history[marks[-1] :]
    out = []
    for m in history:
        role = m.get("role")
        if role == "compact_summary":
            out.append({"role": "user", "content": m.get("content", "")})
        elif role in PROMPT_ROLES:
            out.append(_question_cards_prompt_view(m) if m.get("userQuestions") else m)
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
    with _get_conn() as conn:
        row = conn.execute(
            "SELECT chat_history FROM sessions WHERE id = ?", (session_id,)
        ).fetchone()
        if not row:
            # Race-safe upsert: the frontend dispatches session
            # creation fire-and-forget, so an out-of-band writer
            # (cron scheduler firing into a freshly created session,
            # for example) can land here before the session row
            # exists. Insert a placeholder row so the message lands. The next
            # session save will fill in title / metadata.
            try:
                conn.execute(
                    "INSERT INTO sessions (id, title, custom_title, generated_title, "
                    "created_at, updated_at, segments, chat_history, speaker_names) "
                    "VALUES (?, 'New Session', 0, 0, ?, ?, '[]', '[]', '{}')",
                    (session_id, now, now),
                )
                history: list = []
            except sqlite3.IntegrityError:
                # Another writer inserted in the gap; re-read.
                row = conn.execute(
                    "SELECT chat_history FROM sessions WHERE id = ?", (session_id,)
                ).fetchone()
                if not row:
                    log.warning("append_message: session %s vanished mid-insert", session_id)
                    return False
                history = _stored_history(session_id, row["chat_history"])
        else:
            history = _stored_history(session_id, row["chat_history"])
        history.append(message)
        history = _enforce_backend_row_caps(history)
        conn.execute(
            "UPDATE sessions SET chat_history = ?, updated_at = ? WHERE id = ?",
            (json.dumps(history), now, session_id),
        )
        from server.infrastructure.session_search import reindex_session

        reindex_session(conn, session_id, history)
    return True


def get_session_meta(session_id: str) -> dict | None:
    """Lightweight {title, archived} lookup, or None if the session is gone.

    Used by the cron scheduler to decide where a firing should land (owning
    session vs the Scheduled Reports inbox) and to label the settings panel.
    """
    if not session_id:
        return None
    with _get_conn() as conn:
        row = conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
    if not row:
        return None
    return {"title": row["title"], "archived": bool(row["archived"])}


def ensure_cron_inbox() -> str:
    """Create (idempotently) the pinned Scheduled Reports inbox session and
    return its id. Cron routes orphaned/archived firings here."""
    now = datetime.now(UTC).isoformat()
    with _get_conn() as conn:
        row = conn.execute("SELECT id FROM sessions WHERE id = ?", (CRON_INBOX_ID,)).fetchone()
        if row is None:
            try:
                conn.execute(
                    "INSERT INTO sessions (id, title, custom_title, generated_title, "
                    "created_at, updated_at, segments, chat_history, speaker_names) "
                    "VALUES (?, ?, 1, 0, ?, ?, '[]', '[]', '{}')",
                    (CRON_INBOX_ID, CRON_INBOX_TITLE, now, now),
                )
            except sqlite3.IntegrityError:
                pass
        # Pin it so it floats to the top of the sidebar.
        conn.execute("UPDATE sessions SET pinned = 1 WHERE id = ?", (CRON_INBOX_ID,))
    return CRON_INBOX_ID


def record_session_workspace(session_id: str, path: str) -> None:
    """Remember the folder a session's chat turn ran in, which the sidebar's
    "Open workspace in" opens. This is the column's only writer: client saves
    never touch it. It writes only on a change, leaves updated_at alone, and
    never adds a row, so an id with no session row records nothing."""
    with _get_conn() as conn:
        conn.execute(
            "UPDATE sessions SET workspace_path = ? WHERE id = ? AND workspace_path IS NOT ?",
            (path, session_id, path),
        )


def _same_json(stored, text: str) -> bool:
    """Whether a stored JSON column holds the same data as ``text``. Compared
    as data when the text differs: the browser re-serializes what it loaded,
    so a float stored as 1.0 comes back as 1 and is still the same value."""
    if stored == text:
        return True
    try:
        return json.loads(stored) == json.loads(text)
    except (TypeError, ValueError):
        return False


def _saves_nothing(row, stored_history: list, history: list, **columns) -> bool:
    """Whether writing ``columns`` over ``row`` leaves the session as it is.
    ``stored_history`` and ``history`` are the parsed chat histories, so the
    largest column compares as data without being parsed a second time."""
    for column, value in columns.items():
        stored = row[column]
        if stored == value:
            continue
        if column == "chat_history" and stored_history == history:
            continue
        if column in ("segments", "speaker_names") and _same_json(stored, value):
            continue
        return False
    return True


def _upsert_session(
    session_id: str,
    *,
    title: str,
    custom_title: int,
    generated_title: int,
    created_at: str,
    updated_at: str,
    segments: str,
    chat_history_frontend: list,
    speaker_names: str,
) -> None:
    """UPSERT a session, merging backend-owned UI-only chat_history rows
    (e.g. cron_event entries appended by the cron daemon) into the
    frontend's submitted chat history so they survive the save.

    Only the client's own columns are written. The rest of the row is the
    server's (the folder record_session_workspace keeps, the goal, the
    sidebar flags) and stays as stored; a new row gets the table defaults.

    ``updated_at`` is taken only when the save changes the row. The client
    re-saves every open session with its clock as updatedAt (on a timer, on
    switch, eviction and unload), so storing it unconditionally moved an
    untouched old session into Today just for being opened.
    """
    with _get_conn() as conn:
        existing_row = conn.execute(
            "SELECT title, custom_title, generated_title, segments, chat_history, "
            "speaker_names, updated_at FROM sessions WHERE id = ?",
            (session_id,),
        ).fetchone()
        merged_history = chat_history_frontend
        existing: list = []
        if existing_row is not None:
            existing = _stored_history(session_id, existing_row["chat_history"])
            backend_owned = _ui_only_rows(existing)
            if backend_owned:
                # Append all backend-owned rows that aren't already in
                # the frontend payload (frontend will start including
                # them once it re-hydrates).
                seen_ts = {
                    m.get("timestamp")
                    for m in chat_history_frontend
                    if m.get("role") not in PROMPT_ROLES and m.get("timestamp")
                }
                merged_history = list(chat_history_frontend) + [
                    m for m in backend_owned if m.get("timestamp") not in seen_ts
                ]
        merged_history = _enforce_backend_row_caps(merged_history)
        # The columns this save writes. The same dict decides whether the
        # save changes anything and builds the statement, so a column is
        # compared exactly when it is written.
        written = {
            "title": title,
            "custom_title": custom_title,
            "generated_title": generated_title,
            "segments": segments,
            "chat_history": json.dumps(merged_history),
            "speaker_names": speaker_names,
        }
        if existing_row is not None and _saves_nothing(
            existing_row, existing, merged_history, **written
        ):
            updated_at = existing_row["updated_at"] or updated_at
        names = ", ".join(written)
        marks = ", ".join("?" for _ in written)
        updates = ", ".join(f"{name}=excluded.{name}" for name in written)
        conn.execute(
            f"""
            INSERT INTO sessions (id, created_at, updated_at, {names})
            VALUES (?, ?, ?, {marks})
            ON CONFLICT(id) DO UPDATE SET updated_at=excluded.updated_at, {updates}
            """,
            (session_id, created_at, updated_at, *written.values()),
        )
        from server.infrastructure.session_search import reindex_session

        reindex_session(conn, session_id, merged_history, segments=segments, title=title)


def _delete_session_sync(session_id: str) -> None:
    """Remove every trace of a session: the parent row, all child rows,
    the on-disk speaker profile, and the per-session in-memory caches. The
    one exception is its cost rows: spend that was billed stays in the cost
    log (shown as "Deleted session"), so range totals keep matching the bill.

    The parent ``sessions`` row is deleted here;
    ``clear_session_tasks`` owns the ``tasks`` table (+ its cache). The
    remaining helpers each clear one in-memory cache. All are best-effort
    and self-guarding, so one failure can't block the rest. Imports are
    function-local to avoid import cycles (same pattern as get_session).
    """
    from server import cwd_tracker, diarization, file_state
    from server.agents import journal as agent_journal
    from server.infrastructure.config import unlatch_session
    from server.memory import extract as memory_extract
    from server.memory import session_memory
    from server.tasks_tracker import clear_session_tasks
    from server.workflows.launch_policy import drop_session_grants

    with _get_conn() as conn:
        # The transcript names the calls whose stored edits go with it.
        history_row = conn.execute(
            "SELECT chat_history FROM sessions WHERE id = ?", (session_id,)
        ).fetchone()
        conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
        from server.infrastructure.session_search import drop_session as _drop_fts

        _drop_fts(conn, session_id)
        # session_costs rows are NOT deleted: they are the spend history the
        # Costs tab and the budget caps read, and a deleted session's calls
        # were still billed. They show as "Deleted session" there.
        conn.execute("DELETE FROM attachments WHERE session_id = ?", (session_id,))
        conn.execute("DELETE FROM grounding WHERE session_id = ?", (session_id,))

    # The texts the assistant's writes kept for the diff dialog
    # (server/workspace/edits.py) are part of the session too.
    try:
        from server.workspace.edits import forget_session_edits

        forget_session_edits(json.loads(history_row["chat_history"] or "[]") if history_row else [])
    except Exception:
        log.warning("session delete: edit records cleanup failed for %s", session_id, exc_info=True)

    # The whole tool results kept for the export go with the session.
    try:
        from server.infrastructure import tool_results

        tool_results.forget(session_id)
    except Exception:
        log.warning("session delete: kept tool results cleanup failed for %s", session_id)

    # So do the results saved to files for their size.
    try:
        from server.chat import result_store

        result_store.forget(session_id)
    except Exception:
        log.warning("session delete: saved tool results cleanup failed for %s", session_id)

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
        session_memory.drop_session,  # drops the update-cadence state
        memory_extract.drop_session,  # drops extraction cursor/throttle state
        drop_session_grants,  # drops per-session workflow approval grants
        agent_journal.drop_session,  # removes the session's agent journals on disk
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
from server.infrastructure import sessions_routes  # noqa: E402,F401

_ensure_db()

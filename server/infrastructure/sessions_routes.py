"""FastAPI HTTP handlers for /api/sessions/*.

Split out of server/infrastructure/sessions.py so that module can stay the
persistence/data-access layer. These handlers register on the shared
``sessions.router`` (imported below) via decorator side-effects; sessions.py
imports this module for those effects. The route-only helpers (content-search
snippets, the open-workspace command map) live here because nothing outside the
HTTP layer uses them.
"""

import asyncio
import json
import os
import re
from datetime import UTC, datetime

from fastapi import File, Request, UploadFile
from fastapi.responses import JSONResponse, Response, StreamingResponse

from server.infrastructure import session_paths, session_settings
from server.infrastructure import sessions as _s
from server.infrastructure.old_stop_reasons import convert_agent_reports
from server.infrastructure.sessions import (
    CRON_INBOX_ID,
    SaveResult,
    _delete_session_sync,
    _get_conn,
    _lock_for,
    _upsert_session,
    list_session_summaries,
    load_session,
    new_session,
    router,
    session_to_dict,
    store_session,
    update_session,
)


@router.get("/api/sessions")
async def list_saved_sessions():
    # Off the event loop: a SQLite read that waits on a writer (busy_timeout)
    # must never stall every other request with it.
    return await asyncio.to_thread(list_session_summaries)


def _message_text(content) -> str:
    """Text the user actually saw in a chat bubble.

    Plain-string content is returned as is; block-list content contributes
    only its text blocks. Tool payloads (tool_use/tool_result) are skipped
    on purpose: file dumps inside traces would make search match text the
    user never read as a message.
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            b["text"] for b in content if isinstance(b, dict) and isinstance(b.get("text"), str)
        )
    return ""


# NOTE: declared before GET /api/sessions/{session_id}; FastAPI matches in
# declaration order, so a later literal path would be captured as an id.
@router.get("/api/sessions/search")
async def search_sessions(q: str = "", limit: int = 50):
    """Full-text search over session content (prefix-matched words).

    Backs the sidebar's optional "Search message content" toggle: the
    title-only filter stays client-side, this endpoint reports which
    sessions ALSO match by message/transcript text, with a snippet
    explaining the hit.
    """
    needle = q.strip()
    if not needle:
        return {"results": [], "truncated": False}
    limit = max(1, min(limit, 200))
    # The same FTS5 index the model's SessionSearch tool uses.
    from server.infrastructure import session_fts as _fts

    hits = await asyncio.to_thread(
        _fts.search, needle, limit=limit, prefix=True, roles=_fts.SIDEBAR_ROLES
    )
    return {
        "results": [{"id": h["session_id"], "snippet": h["snippet"]} for h in hits],
        "truncated": len(hits) >= limit,
    }


def _load_session(session_id: str) -> dict | None:
    from server.goals.store import get_goal
    from server.infrastructure import session_store
    from server.infrastructure.session_versions import fork_index, read_sidecar, recover
    from server.tasks_tracker import get_session_tasks

    with session_store.locked(session_id):
        session = load_session(session_id)
        if session is None:
            return None
        # A versions operation that stopped part way is finished (or
        # dropped) before the client sees the session.
        recover(session_id, session.history_rev)
        sidecar = read_sidecar(session_id)
    data = session_to_dict(session)
    # The version switchers of the active path.
    data["forks"] = fork_index(session.chat_history, sidecar)
    goal = get_goal(session_id)
    data["goal"] = goal["goal"]
    data["goalState"] = goal["state"]
    data["tasks"] = get_session_tasks(session_id)
    return data


def _session_event_frame(ev: dict) -> dict | None:
    """Map an event-bus event to the SSE frame the UI renders, or None when it
    is nothing the UI shows live.

    Used by the multiplexed /api/sessions/events channel below. Agent runtime progress (server/agents/runtime.py _emit)
    is forwarded as ``agent_progress`` for the agent pane, which follows a run
    through this channel whichever session or private channel the run
    publishes on; the chat's own stream still folds the same events into the
    agent rows of the turn, and the client routes the two frames to those two
    consumers, so nothing renders twice.
    """
    kind = ev.get("type")
    if kind is None and ev.get("agent_id") and ev.get("phase"):
        return {"agent_progress": ev}
    if kind == "cron_event":
        return {"cron_event": ev.get("cronEvent") or {}}
    if kind == "agent_report":
        # A report that landed with no live turn to carry it (a cancelled
        # team, a background or resumed agent). Nothing else forwards this:
        # the chat SSE drainer only exists while a turn is running, so
        # without this branch the row only appears on the next hydrate.
        return {"agent_report": ev.get("agentReport") or {}}
    if kind == "agent_answer":
        # The wake turn's reply to those reports. Same story: this is the
        # only live path to a session that is open but idle.
        return {"agent_answer": ev.get("agentAnswer") or {}}
    if kind == "task_report":
        # A background command the chat started finished
        # (server/tasks/wake.py): the row the model reads, shown live.
        return {"task_report": ev.get("taskReport") or {}}
    if kind == "versions_changed":
        # A versions operation (server/infrastructure/session_versions_routes.py)
        # changed the chat history: another window of the session loads it
        # again.
        return {"versions_changed": ev.get("versionsChanged") or {}}
    if kind == "task_wake":
        # Live only: asks the window that has the session open to start a
        # turn for the finished commands it names.
        return {"task_wake": ev.get("taskWake") or {}}
    if kind == "terminal_show":
        # App-wide: the assistant runs a command in a visible terminal
        # (server/executors/terminal.py), so the panel opens on it.
        return {"terminal_show": ev.get("terminalShow") or {}}
    if kind == "agent_approval":
        # A background agent's approval card (server/approval/agent_asks.py):
        # the agent waits until the person in this chat answers it.
        return {"agent_approval": ev.get("agentApproval") or {}}
    if kind == "agent_approval_closed":
        # The card was answered or its run ended: every window drops it.
        return {"agent_approval_closed": ev.get("agentApprovalClosed") or {}}
    if kind == "task_event":
        # Background-task lifecycle (the unified registry), the only live
        # feed of the header's task list: a row starts, finishes or stops here
        # whether or not a chat turn is in flight.
        return {"task_event": ev.get("taskEvent") or {}}
    if kind == "cron_progress":
        # Live cron-run turn/tool frames. Forwarded in the team_progress
        # envelope so the existing agent-row fold shows a running cron job
        # with zero frontend changes.
        return {"team_progress": ev.get("event") or {}}
    if kind == "session_message":
        # Cross-session message (server/agent_tools/cross_session.py). This is
        # the ONLY delivery path when the target session has no turn in
        # flight, so a message sent to an idle (but open) session must land
        # here or it never appears live.
        return {"session_message": ev.get("sessionMessage") or {}}
    if kind == "compact_summary":
        # The summary a long turn left behind it, made in the background
        # after the turn ended (server/chat/turn_end_compaction.py). The
        # whole row, which the client puts at its place in the chat, and the
        # history_rev it was stored at: a window that holds another revision
        # of the chat does not add it.
        return {
            "compact_summary": {
                "row": ev.get("row") or {},
                "history_rev": ev.get("history_rev"),
            }
        }
    if kind == "mcp_changed":
        # App-wide, published with no session id: the MCP server list
        # changed (server/mcp.py::_bump), so every window refetches it.
        return {"mcp_changed": {"revision": ev.get("revision", 0)}}
    if kind == "workspace_changed":
        # App-wide: the connected folder changed on disk
        # (server/workspace/watcher.py). Names the folders whose listing may
        # differ and the files whose content changed; None means too many to
        # name, and the UI reloads everything it has loaded.
        return {
            "workspace_changed": {
                "root": ev.get("root", ""),
                "dirs": ev.get("dirs"),
                "files": ev.get("files"),
            }
        }
    return None


@router.get("/api/sessions/events")
async def all_session_events(request: Request):
    """One multiplexed SSE channel carrying every session's events, plus the
    app-wide ones (``mcp_changed``), whose ``session_id`` is empty.

    Declared before /api/sessions/{session_id} so the literal path wins the
    match. Each frame carries ``session_id`` and the client routes it to the
    right session itself.

    One stream serves every open session. Browsers cap concurrent
    connections per origin (about 6 on HTTP/1.1), and a stream per session
    plus the chat stream exhausted that budget: a file upload or a second
    session's first request then sat queued in the browser until a running
    turn released its socket, which silently defeated the app's own limit on
    parallel sessions.

    Sends a comment heartbeat every 15s so proxies do not time out.
    """
    from server.agents.event_bus import event_bus
    from server.utils import ndjson_dumps

    queue = event_bus.subscribe_all()

    async def stream():
        # A first byte at once: the browser announces the connection open
        # only when the body starts, and the client reloads the MCP and task
        # lists on every open, so without this a proxy that holds the headers
        # until the first chunk (the Vite dev proxy) delays both by a
        # heartbeat.
        yield ": connected\n\n"
        try:
            while True:
                if await request.is_disconnected():
                    return
                try:
                    session_id, ev = await asyncio.wait_for(queue.get(), timeout=15.0)
                except TimeoutError:
                    yield ": heartbeat\n\n"
                    continue
                frame = _session_event_frame(ev)
                if frame is None:
                    continue
                frame["session_id"] = session_id
                # The id of the chat row the event stored
                # (server/tasks/events.py emit_session_event): the client's
                # copy of the row takes the same one.
                if ev.get("row_id"):
                    frame["row_id"] = ev["row_id"]
                yield f"data: {ndjson_dumps(frame)}\n\n"
        finally:
            event_bus.unsubscribe_all(queue)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


@router.get("/api/sessions/{session_id}")
async def get_session(session_id: str):
    # A long session is megabytes of JSON; reading and decoding it stays off
    # the event loop so the rest of the UI keeps answering while it loads.
    data = await asyncio.to_thread(_load_session, session_id)
    if data is None:
        return JSONResponse(status_code=404, content={"error": "not found"})
    return data


async def _save_session_body(session_id: str, body: dict) -> SaveResult:
    """Write one client save, the PUT and the unload beacon alike, so both
    follow the same rules (see _upsert_session for when updated_at moves).
    The workspacePath of the first save is the folder the session starts in
    (session_paths.folder_from_client); later saves cannot move it. The result says
    if the stored chat history is the one the save sent, and gives the new
    version of each stored row the save changed (_upsert_session)."""
    title = body.get("title", "Untitled Session")
    custom_title = bool(body.get("customTitle"))
    generated_title = bool(body.get("generatedTitle"))
    # The frontend sends `updatedAt` (per the Session type). If absent, fall
    # back to "now" so the row is at least sortable.
    _now = datetime.now(UTC).isoformat()
    created_at = body.get("createdAt") or _now
    updated_at = body.get("updatedAt") or _now
    segments = body.get("segments") or []
    chat_history_frontend = body.get("chatHistory") or []
    speaker_names = body.get("speakerNames") or {}
    # The version count of the chat history the client holds (see
    # _upsert_session): a save without one counts as the first version.
    history_rev = body.get("historyRev")
    if not isinstance(history_rev, int) or isinstance(history_rev, bool):
        history_rev = 0

    async with _lock_for(session_id):
        return await asyncio.get_event_loop().run_in_executor(
            None,
            lambda: _upsert_session(
                session_id,
                title=title,
                custom_title=custom_title,
                generated_title=generated_title,
                created_at=created_at,
                updated_at=updated_at,
                segments=segments,
                chat_history_frontend=chat_history_frontend,
                speaker_names=speaker_names,
                history_rev=history_rev,
                folder=session_paths.folder_from_client(body.get("workspacePath")),
                # Fill only: a key the session holds is changed by the picker
                # (PATCH .../settings), never by a save.
                model_settings=body.get("modelSettings"),
            ),
        )


@router.put("/api/sessions/{session_id}")
async def save_session(session_id: str, request: Request):
    # ``stale``: the stored chat history is not the one this save sent. A
    # versions operation changed it after the client's copy, the save did
    # not hold rows that another window wrote, or it changed a row from an
    # old copy of it. The client loads it.
    # ``revs``: the new version of each stored row this save changed, by row
    # id. A later save that changes the row again sends it as the row's
    # ``rev``.
    result = await _save_session_body(session_id, await request.json())
    return {"ok": True, "stale": result.stale, "revs": result.revs}


@router.patch("/api/sessions/{session_id}/title")
async def patch_session_title(session_id: str, request: Request):
    body = await request.json()
    title = body.get("title", "")
    custom_title = bool(body.get("customTitle"))
    generated_title = bool(body.get("generatedTitle"))

    # A rename is an edit, so it moves updated_at; the full save the client
    # sends after it then finds the title stored and keeps this time. The
    # same title again changes nothing and moves nothing.
    def rename(session):
        new = (title, custom_title, generated_title)
        if (session.title, session.custom_title, session.generated_title) == new:
            return False
        session.title, session.custom_title, session.generated_title = new
        session.updated_at = datetime.now(UTC).isoformat()
        return True

    await asyncio.to_thread(update_session, session_id, rename)
    return {"ok": True}


@router.patch("/api/sessions/{session_id}/flags")
async def patch_session_flags(session_id: str, request: Request):
    """Update pinned/archived flags. Only fields present in the body change,
    so a pin toggle can't clobber a concurrent archive and vice versa."""
    body = await request.json()
    flags = {f: bool(body[f]) for f in ("pinned", "archived") if f in body}
    if not flags:
        return JSONResponse({"error": "no flags provided"}, status_code=400)

    def set_flags(session):
        if all(getattr(session, name) == value for name, value in flags.items()):
            return False
        for name, value in flags.items():
            setattr(session, name, value)
        return True

    await asyncio.to_thread(update_session, session_id, set_flags)
    return {"ok": True}


@router.patch("/api/sessions/{session_id}/settings")
async def patch_session_settings(session_id: str, request: Request):
    """Set the session's own model settings from its picker
    (server/infrastructure/session_settings.py). The body is a part of the
    modelSettings object: only the keys it names change, so a model change
    cannot undo a level change sent at the same time. Never moves
    updated_at: a settings change does not reorder the sidebar. 404 when the
    session is not stored yet; its first save then stores the settings."""
    try:
        body = await request.json()
    except ValueError:
        body = None
    given, reason = session_settings.checked(body)
    if reason:
        return JSONResponse({"error": reason}, status_code=400)

    def set_settings(session):
        settings = session_settings.merged(session.model_settings, given)
        if settings is None:
            return False
        session.model_settings = settings
        return True

    session = await asyncio.to_thread(update_session, session_id, set_settings)
    if session is None:
        return JSONResponse({"error": "not found"}, status_code=404)
    return {"ok": True, "modelSettings": dict(session.model_settings)}


# App allowlist for open-workspace. The workspace path comes from the index,
# never the client; the client only picks one of these names.
_OPEN_WORKSPACE_APPS = ("vscode", "kiro", "finder")


def _open_workspace_cmd(app: str, path: str) -> list[str]:
    return {
        "finder": ["open", path],
        "vscode": ["open", "-a", "Visual Studio Code", path],
        "kiro": ["open", "-a", "Kiro", path],
    }[app]


@router.post("/api/sessions/{session_id}/open-workspace")
async def open_session_workspace(session_id: str, request: Request):
    """Open the session's workspace folder in an external app."""
    import subprocess

    body = await request.json()
    app = (body.get("app") or "").strip().lower()
    if app not in _OPEN_WORKSPACE_APPS:
        return JSONResponse({"error": f"unknown app: {app or '(none)'}"}, status_code=400)
    with _get_conn() as conn:
        row = conn.execute(
            "SELECT workspace_path FROM sessions WHERE id = ?", (session_id,)
        ).fetchone()
    if row is None:
        return JSONResponse({"error": "not found"}, status_code=404)
    path = row["workspace_path"]
    if not path or not os.path.isdir(path):
        return JSONResponse({"error": "session has no workspace folder"}, status_code=400)
    try:
        # Off the event loop: launching an editor can take seconds.
        result = await asyncio.to_thread(
            subprocess.run,
            _open_workspace_cmd(app, path),
            capture_output=True,
            timeout=10,
        )
        if result.returncode != 0:
            return JSONResponse({"error": f"{app} not available"}, status_code=400)
    except (OSError, subprocess.TimeoutExpired):
        return JSONResponse({"error": f"{app} not available"}, status_code=400)
    return {"ok": True, "path": path}


def _move_refusal(session_id: str) -> str | None:
    """Why the session cannot move now, or None. Its files are in use while
    a turn runs, a card of a paused turn waits, or a job it started (an
    agent, a background command) has not ended."""
    from server.chat import stream_slot
    from server.chat.engine.pause import paused_sessions
    from server.tasks.registry import list_tasks

    if stream_slot.is_live(session_id):
        return "The session is running. Stop it or wait for the turn to end, then move it."
    if session_id in paused_sessions:
        return "The session waits for an answer to a card. Answer it first, then move it."
    if list_tasks(session_id=session_id, active=True, limit=1):
        return "A job of this session is still running. Wait for it to end, then move it."
    return None


@router.post("/api/sessions/{session_id}/move")
async def move_session(session_id: str, request: Request):
    """Move the session to another folder ({"path": ""} for no folder) with
    all of its files: the chat file, scratch, subagents, tool results,
    rewind copies and versions. Its next turn works in the new folder."""
    body = await request.json()
    raw = body.get("path")
    folder = session_paths.folder_from_client(raw)
    if isinstance(raw, str) and raw.strip() and not folder:
        return JSONResponse({"error": f"Folder not found: {raw}"}, status_code=404)
    refusal = await asyncio.to_thread(_move_refusal, session_id)
    if refusal:
        return JSONResponse({"error": refusal}, status_code=409)
    try:
        session = await asyncio.to_thread(_s.move_stored_session, session_id, folder)
    except FileNotFoundError:
        return JSONResponse({"error": "not found"}, status_code=404)
    except FileExistsError as e:
        return JSONResponse({"error": str(e)}, status_code=409)
    return {"ok": True, "workspacePath": session.workspace_path}


@router.post("/api/sessions/{session_id}/beacon")
async def beacon_save_session(session_id: str, request: Request):
    """Save via navigator.sendBeacon (POST with JSON body), the same write
    as PUT /api/sessions/{id}."""
    await _save_session_body(session_id, await request.json())
    return {"ok": True}


@router.post("/api/sessions/{session_id}/branch")
async def branch_session(session_id: str):
    """Fork the current session into a new session with the same history."""
    import uuid

    source = await asyncio.to_thread(load_session, session_id)
    if source is None:
        return JSONResponse(status_code=404, content={"error": "not found"})
    base_title = source.title
    # Pick a unique branch name
    with _get_conn() as conn:
        existing = conn.execute(
            "SELECT title FROM sessions WHERE title LIKE ?", (base_title + " (branch%",)
        ).fetchall()
    branch_num = len(existing) + 1
    new_title = base_title + (" (branch)" if branch_num == 1 else f" (branch {branch_num})")
    branch = new_session(str(uuid.uuid4()), title=new_title)
    # A branch starts in the folder of the session it comes from.
    branch.workspace_path = source.workspace_path
    branch.segments = source.segments
    branch.chat_history = source.chat_history
    branch.speaker_names = source.speaker_names
    # A branch goes on with the model and levels of the session it comes from.
    branch.model_settings = dict(source.model_settings)
    await asyncio.to_thread(store_session, branch)
    # Both sessions now hold the rows of the same calls: their edit records
    # (the diff dialog) are not removed with the rows of one of them.
    from server.workspace.edits import share

    await asyncio.to_thread(share, branch.chat_history)
    return {"new_session_id": branch.id, "name": new_title}


def _export_slug(text: str) -> str:
    """Lowercase, dash-separated, filename-safe slug (mirrors the same helper
    in server/model_browser/install.py)."""
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-") or "session"


def _with_whole_tool_results(session_id: str, chat_history: list) -> list:
    """The history with each tool result in full. The saved row holds a
    preview of a long result; the whole text the model received is kept apart
    (server/infrastructure/tool_results.py) and put back here, so an export
    is complete. A result with no kept text (a session older than the store)
    stays the preview it was saved as."""
    from server.infrastructure import tool_results

    kept = tool_results.load(session_id)
    if not kept:
        return chat_history
    whole = []
    for msg in chat_history:
        uses = msg.get("toolUse") if isinstance(msg, dict) else None
        if isinstance(uses, list) and any(
            isinstance(t, dict) and t.get("toolId") in kept for t in uses
        ):
            msg = {
                **msg,
                "toolUse": [
                    {**t, "result": kept[t["toolId"]]}
                    if isinstance(t, dict) and t.get("toolId") in kept
                    else t
                    for t in uses
                ],
            }
        whole.append(msg)
    return whole


def _session_export_lines(session_id: str, session) -> tuple[str, list[str]]:
    """Build one session's export as (title, jsonl lines) — one export_meta
    line, then one per transcript segment, then one per chat_history message.
    Shared by the single-session streaming export and the bulk zip export so
    both produce byte-identical per-session content."""
    from server.utils import ndjson_dumps

    segments = session.segments
    speaker_names = session.speaker_names
    title = session.title
    chat_history = _with_whole_tool_results(session_id, session.chat_history)

    lines = [
        ndjson_dumps(
            {
                "type": "export_meta",
                "session_id": session_id,
                "title": title,
                "exported_at": datetime.now(UTC).isoformat(),
                "speaker_names": speaker_names,
                "model_settings": session.model_settings,
            }
        )
    ]
    lines += [ndjson_dumps({"type": "segment", **seg}) for seg in segments if isinstance(seg, dict)]
    lines += [
        ndjson_dumps({"type": "message", **msg}) for msg in chat_history if isinstance(msg, dict)
    ]
    return title, lines


@router.get("/api/sessions/{session_id}/export")
async def export_session(session_id: str):
    """Stream a session as a portable JSONL artifact: one export_meta line,
    then one line per transcript segment, then one line per chat_history
    message: the same content /branch copies into a forked session,
    serialized for a bug report or an external backup.

    Round-trips through POST /api/sessions/import-transcript.
    """
    session = await asyncio.to_thread(load_session, session_id)
    if session is None:
        return JSONResponse(status_code=404, content={"error": "not found"})

    title, lines = _session_export_lines(session_id, session)

    def stream():
        for line in lines:
            yield line + "\n"

    filename = f"session-export-{_export_slug(title)}.jsonl"
    return StreamingResponse(
        stream(),
        media_type="application/x-ndjson",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/api/sessions/bulk-export")
async def bulk_export_sessions(request: Request):
    """Zip many sessions' portable JSONL exports into one download (sidebar
    multi-select 'Export'). Mirrors bulk-delete's id-list contract (JSON
    body, string list, 500 cap, de-dup preserving order); unknown ids are
    skipped rather than failing the whole batch, since the selection was
    made from a list snapshot that could have changed underneath it.

    Round-trips through POST /api/sessions/bulk-import: each entry is a
    plain single-session export, byte-identical to what GET .../export
    produces for that session.
    """
    import io
    import zipfile

    body = await request.json()
    ids = body.get("ids")
    if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
        return JSONResponse({"error": "ids must be a list of strings"}, status_code=400)
    if len(ids) > 500:
        return JSONResponse({"error": "too many ids (max 500)"}, status_code=400)

    buf = io.BytesIO()
    used_names: set[str] = set()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for session_id in dict.fromkeys(ids):
            session = load_session(session_id)
            if session is None:
                continue
            title, lines = _session_export_lines(session_id, session)
            slug = _export_slug(title)
            name = f"{slug}.jsonl"
            n = 2
            while name in used_names:  # de-dupe same-titled sessions within one zip
                name = f"{slug}-{n}.jsonl"
                n += 1
            used_names.add(name)
            zf.writestr(name, "\n".join(lines) + "\n")

    if not used_names:
        return JSONResponse({"error": "no matching sessions"}, status_code=404)

    filename = f"sessions-export-{datetime.now(UTC).strftime('%Y-%m-%d')}.zip"
    return Response(
        content=buf.getvalue(),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _parse_session_export(raw: str) -> tuple[str, list, list, dict]:
    """Parse an exported JSONL body back into (title, segments, chat_history,
    speaker_names). Raises ValueError with a user-facing message if ``raw``
    is neither a session export nor a Claude Code transcript (read by
    claude_code_import, which yields a chat history and no segments).

    Unknown line types are ignored rather than rejected, so a future export
    field can be added without breaking older exports on import.
    """
    from server.infrastructure import claude_code_import

    if claude_code_import.is_transcript(raw):
        title, chat_history = claude_code_import.parse(raw)
        return title, [], chat_history, {}

    title = "Imported Session"
    segments: list = []
    chat_history: list = []
    speaker_names: dict = {}
    saw_meta = False
    # Only a line feed ends a record: a JSON string can hold U+2028 as it is.
    for lineno, line in enumerate(raw.split("\n"), start=1):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except (TypeError, ValueError) as e:
            raise ValueError(f"line {lineno}: invalid JSON ({e})") from e
        if not isinstance(obj, dict):
            raise ValueError(f"line {lineno}: expected a JSON object")
        kind = obj.get("type")
        if kind == "export_meta":
            saw_meta = True
            title = obj.get("title") or title
            if isinstance(obj.get("speaker_names"), dict):
                speaker_names = obj["speaker_names"]
        elif kind == "segment":
            segments.append({k: v for k, v in obj.items() if k != "type"})
        elif kind == "message":
            row = {k: v for k, v in obj.items() if k != "type"}
            if row.get("turnSettings") is not None:
                settings = _imported_turn_settings(row["turnSettings"])
                if settings is None:
                    # A paused turn then continues on the composer's settings.
                    del row["turnSettings"]
                else:
                    row["turnSettings"] = settings
            # An imported file never passes migrations 032 and 034: give its
            # agent records the stop reasons of the one job vocabulary here.
            convert_agent_reports(row)
            chat_history.append(row)
    if not saw_meta:
        raise ValueError(
            "missing export_meta line: not a session export or a Claude Code transcript"
        )
    return title, segments, chat_history, speaker_names


def _export_model_settings(raw: str) -> dict:
    """The session model settings of a portable export: the valid keys of
    its export_meta line's ``model_settings`` (session_settings.valid). Empty
    for a Claude Code transcript and an export from before sessions had
    settings. Read apart from _parse_session_export, whose result its
    callers unpack."""
    from server.infrastructure import claude_code_import

    if claude_code_import.is_transcript(raw):
        return {}
    start = 0
    while start < len(raw):
        end = raw.find("\n", start)
        end = len(raw) if end < 0 else end
        line = raw[start:end].strip()
        start = end + 1
        if not line:
            continue
        try:
            obj = json.loads(line)
        except (TypeError, ValueError):
            return {}
        if isinstance(obj, dict) and obj.get("type") == "export_meta":
            return session_settings.valid(obj.get("model_settings"))
    return {}


def _imported_turn_settings(settings) -> dict | None:
    """The turn settings of an imported row as the app can send them again: a
    thinking level the app knows and the Ultracode switch as a boolean. None
    when the row holds neither.

    An export from before the switch is converted the way migration 033
    converts a stored row (an imported file never passes that migration): the
    old level "ultracode" becomes "max" with the switch on, and a level with
    no switch value gets the switch off. Each other key, the model of the
    turn among them, keeps its value."""
    from server.infrastructure.effort import known_effort_label

    if not isinstance(settings, dict):
        return None
    out = dict(settings)
    if out.get("effort_level") == "ultracode":
        out["effort_level"] = "max"
        out["ultracode"] = True
    elif "ultracode" not in out:
        out["ultracode"] = False
    if known_effort_label(out.get("effort_level")) is None:
        return None
    return out if isinstance(out["ultracode"], bool) else None


@router.post("/api/sessions/import-transcript")
async def import_session(request: Request):
    """Create a brand-new session from a portable export (see GET
    .../export). Same idea as /branch, but the source is an uploaded JSONL
    rather than an existing session id.

    Accepts either a raw JSONL body or a multipart upload (field name
    "file", following the frontend's FormData convention used by the skills
    local-folder importer in skills_routes.py). Branches on content-type
    instead of declaring a typed ``UploadFile`` parameter so the same route
    can take either shape.
    """
    content_type = request.headers.get("content-type", "")
    if content_type.startswith("multipart/form-data"):
        form = await request.form()
        upload = form.get("file")
        # Starlette's form parser hands back its own UploadFile, not
        # fastapi.UploadFile (they aren't the same class), so duck-type
        # instead of isinstance-checking against the imported alias.
        if upload is None or not hasattr(upload, "read"):
            return JSONResponse({"error": "file field required"}, status_code=400)
        raw = (await upload.read()).decode("utf-8", errors="replace")
    else:
        raw = (await request.body()).decode("utf-8", errors="replace")

    if not raw.strip():
        return JSONResponse({"error": "empty file"}, status_code=400)
    try:
        title, segments, chat_history, speaker_names = _parse_session_export(raw)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)

    new_id = _insert_imported_session(
        title, segments, chat_history, speaker_names, _export_model_settings(raw)
    )
    return {"new_session_id": new_id, "title": title}


def _insert_imported_session(
    title: str,
    segments: list,
    chat_history: list,
    speaker_names: dict,
    model_settings: dict | None = None,
) -> str:
    """Store one new session from parsed export data, returning its id.
    Shared by the single-file and bulk import routes."""
    import uuid

    session = new_session(str(uuid.uuid4()), title=title)
    session.segments = segments
    session.chat_history = chat_history
    session.speaker_names = speaker_names
    session.model_settings = dict(model_settings or {})
    store_session(session)
    return session.id


@router.post("/api/sessions/bulk-import")
async def bulk_import_sessions(files: list[UploadFile] = File(...)):
    """Create many new sessions from multiple uploaded files in one request
    (sidebar 'Import', multi-file picker). Each file is either a plain
    .jsonl export (imported directly) or a .zip bundle — as produced by
    POST /api/sessions/bulk-export, detected by content rather than
    filename so a renamed file still works — whose .jsonl entries are each
    imported individually. Mirrors the skills local-folder importer's
    list[UploadFile] convention (server/skills_routes.py) rather than the
    single-file route's content-type branching, since a browser file input
    with multiple files always posts multipart.
    """
    import io
    import zipfile

    MAX_FILES = 200
    imported: list[dict] = []
    failed: list[dict] = []
    count = 0

    def _import_one(name: str, raw_bytes: bytes) -> None:
        nonlocal count
        count += 1
        if count > MAX_FILES:
            failed.append({"filename": name, "error": f"too many files (> {MAX_FILES})"})
            return
        raw = raw_bytes.decode("utf-8", errors="replace")
        if not raw.strip():
            failed.append({"filename": name, "error": "empty file"})
            return
        try:
            title, segments, chat_history, speaker_names = _parse_session_export(raw)
        except ValueError as e:
            failed.append({"filename": name, "error": str(e)})
            return
        new_id = _insert_imported_session(
            title, segments, chat_history, speaker_names, _export_model_settings(raw)
        )
        imported.append({"new_session_id": new_id, "title": title, "filename": name})

    for f in files or []:
        name = f.filename or "upload"
        data = await f.read()
        if zipfile.is_zipfile(io.BytesIO(data)):
            try:
                with zipfile.ZipFile(io.BytesIO(data)) as zf:
                    entries = [
                        e
                        for e in zf.infolist()
                        if not e.is_dir() and e.filename.lower().endswith(".jsonl")
                    ]
                    if not entries:
                        failed.append({"filename": name, "error": "zip has no .jsonl entries"})
                    for entry in entries:
                        _import_one(entry.filename, zf.read(entry))
            except zipfile.BadZipFile:
                failed.append({"filename": name, "error": "corrupt zip file"})
        else:
            _import_one(name, data)

    return {"imported": imported, "failed": failed}


@router.delete("/api/sessions/{session_id}")
async def delete_session(session_id: str):
    # The Scheduled Reports inbox is a fixture, not a user session — deleting
    # it would strand orphaned cron runs. Refuse.
    if session_id == CRON_INBOX_ID:
        return JSONResponse(
            {"error": "The Scheduled Reports inbox can't be deleted."},
            status_code=400,
        )
    # Hold the per-session lock so the cascade can't interleave with an
    # in-flight save/append/beacon (all of which take the same lock).
    async with _lock_for(session_id):
        await asyncio.get_event_loop().run_in_executor(None, _delete_session_sync, session_id)
    # Drop the now-unused lock so the map doesn't grow without bound.
    _s._session_locks.pop(session_id, None)
    return {"ok": True}


@router.post("/api/sessions/bulk-delete")
async def bulk_delete_sessions(request: Request):
    """Delete many sessions in one call (sidebar multi-select).

    Runs the exact same per-session locked cascade as the single-delete
    endpoint, sequentially — bulk delete is rare and correctness beats
    parallel speed here. The 500-id cap is a sanity bound, far above any
    real session list.
    """
    body = await request.json()
    ids = body.get("ids")
    if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
        return JSONResponse({"error": "ids must be a list of strings"}, status_code=400)
    if len(ids) > 500:
        return JSONResponse({"error": "too many ids (max 500)"}, status_code=400)
    deleted = 0
    for session_id in dict.fromkeys(ids):  # de-dup, preserve order
        if session_id == CRON_INBOX_ID:
            continue  # the inbox fixture is never bulk-deletable
        async with _lock_for(session_id):
            await asyncio.get_event_loop().run_in_executor(None, _delete_session_sync, session_id)
        _s._session_locks.pop(session_id, None)
        deleted += 1
    return {"ok": True, "deleted": deleted}

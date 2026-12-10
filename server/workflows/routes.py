"""HTTP + SSE API for workflow runs.

Run detail/stop, a launch endpoint used by the approval card and the /workflow
command, and a per-run SSE stream (event_bus channel ``workflow:{run_id}``).
"""

from __future__ import annotations

import asyncio
import json

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse

from server.security.permissions import bypass_now
from server.workflows import manager, store
from server.workflows.launch_policy import grant_session, is_session_granted

router = APIRouter(prefix="/api/workflows", tags=["workflows"])


def _is_run_terminal(ev: dict) -> bool:
    """True only for the RUN-level completion event.

    manager._finalize publishes the run terminal wrapped as
    ``type="workflow_event"`` with ``phase="completed"``. Each sub-agent ALSO
    emits a raw ``phase:"completed"`` (no ``type``) on the same
    ``workflow:{run_id}`` channel; those must not end the stream, or the first
    agent to finish would cut off the whole run's live events.
    """
    return ev.get("type") == "workflow_event" and ev.get("phase") == "completed"


def _default_model():
    """(key, id) of the model a run with none named uses. Local mode never
    starts one on the cloud default: it takes the on-device default, or no model
    at all (run_agent then says why the agents cannot run)."""
    from server.infrastructure.config import load_config
    from server.infrastructure.model_mode import current_mode, mode_default_model

    cfg = load_config()
    models = cfg.get("chat_models", {}) or {}
    # default_chat_model names a chat_models entry whenever chat_models is not
    # empty; with every model hidden there is none, and run_agent says why.
    key = cfg["default_chat_model"]
    if current_mode(cfg) == "local":
        meta = cfg.get("chat_model_meta") or {}
        key = mode_default_model(list(models), meta, "local", key)
        return key, models.get(key, "")
    return key, models.get(key, "")


@router.get("/runs/{run_id}")
async def get_run(run_id: str):
    run = manager.get_run(run_id)
    if not run:
        return JSONResponse({"error": "not found"}, status_code=404)
    return run


@router.post("/runs")
async def launch_run(request: Request):
    """Launch a run from the approval card (new script) or by saved name.

    Approving IS trusting: this route is only reached by an explicit user
    action (the card's Approve button, or the /workflow command), so the
    approved script is remembered for the session, and when it byte-matches a
    SAVED workflow that workflow becomes durably trusted — no separate trust
    step exists anywhere."""
    body = await request.json()
    script = (body.get("script") or "").strip()
    name = (body.get("name") or "").strip()
    session_id = body.get("session_id", "")
    args = body.get("args")
    budget_tokens = body.get("budget_tokens")
    from server.workflows.tools import budget_error as _budget_check

    budget_error = _budget_check(budget_tokens)
    if budget_error:
        return JSONResponse({"error": budget_error}, status_code=400)
    if budget_tokens is None:
        from server.workflows.runtime import DEFAULT_WORKFLOW_BUDGET_TOKENS

        budget_tokens = DEFAULT_WORKFLOW_BUDGET_TOKENS
    # Honor the session's model, given either way round: the approval card
    # echoes back the `model_id` the tool put on the preview, while the slash
    # command knows only the config KEY (the frontend never sees Bedrock ids).
    # Fall back to the configured default only when the caller supplied neither.
    model_id = (body.get("model_id") or "").strip()
    model_key = (body.get("model_key") or "").strip()
    if model_key:
        from server.chat.infra import _get_chat_models

        resolved = (_get_chat_models() or {}).get(model_key)
        if resolved:
            model_id = resolved
        else:
            model_key = ""
    if not model_key and model_id:
        from server.workflows.tools import _model_key_for

        # A miss returns "" — an id we cannot reverse (a workspace-only model, a
        # renamed or removed entry, a stale card) must not resolve its effort
        # against a guessed key. Keep the id the caller gave us and take the
        # configured default key below.
        model_key = _model_key_for(model_id)
        if not model_key:
            model_key = _default_model()[0]
    if not model_key:
        model_key, model_id = _default_model()
    # Same for the effort: the approval card and the /workflow slash command
    # both pass the session's level, so an approved run reasons exactly like an
    # auto-approved one. Omitted ⇒ start_run resolves the configured default.
    # A label the app does not know is refused: start_run would run it at the
    # default level without a word. A preview card stored before Ultracode
    # became a switch can still hold the old label: the card sends "max" in
    # its place (src/components/chat/WorkflowPreviewCard.tsx).
    from server.infrastructure.effort import unknown_effort_message

    raw_effort = body.get("effort_label")
    if isinstance(raw_effort, str):
        raw_effort = raw_effort.strip()
    effort_refusal = unknown_effort_message(raw_effort)
    if effort_refusal:
        return JSONResponse({"error": effort_refusal}, status_code=400)
    effort_label = raw_effort or None
    # And the workspace: the card echoes back the exact root it resolved and
    # showed at preview time — re-validated here (it must still exist) but
    # never swapped for a fresh snapshot, or the card would have shown the
    # user one folder and launched against another. A caller with no card
    # value at all (the /workflow slash command) pins to whatever is
    # connected right now, same as the tool path's own no-card-shown case.
    #
    # "The key is present" (even as "") and "the key is absent" are NOT the
    # same thing here: a card previewed with nothing connected legitimately
    # echoes back "" (stay unpinned), which must not be treated as "no card
    # was involved, snapshot whatever is connected now" — that would let a
    # workspace connected during the approval delay silently become the run's
    # root, on a run whose card never showed a folder at all.
    if "workspace_path" in body:
        raw_ws = (body.get("workspace_path") or "").strip()
        workspace_path, ws_error = (
            manager.resolve_workflow_workspace(raw_ws, bypass=bypass_now())
            if raw_ws
            else (None, "")
        )
    else:
        workspace_path, ws_error = manager.resolve_workflow_workspace(None)
    if ws_error:
        return JSONResponse({"error": ws_error}, status_code=400)

    # A card that resumes a run: checked again here (the chat may have lost
    # the run since), and the run's own snapshot is what runs.
    resume_from = (body.get("resume_from_run_id") or "").strip()
    if resume_from:
        from server.workflows.resume import ResumeRefused, resume_source

        source = resume_source(resume_from, session_id)
        if isinstance(source, ResumeRefused):
            return JSONResponse({"error": source.message}, status_code=source.status)
        if script and script != source.script.strip():
            return JSONResponse(
                {"error": f"the card's script is not the script of run '{resume_from}'"},
                status_code=400,
            )
        script = source.script.strip()

    if not script and name:
        loaded = store.load_script(name)
        if not loaded:
            return JSONResponse({"error": f"no saved workflow '{name}'"}, status_code=404)
        # Trust is enforced HERE, not only in the model-facing Workflow.run
        # tool. This route is what /workflow <name> calls, so gating trust only
        # on the tool path let an untrusted saved script run with no preview at
        # all — the one thing "untrusted" is supposed to prevent. A session
        # grant (the user approved this exact script from a card earlier this
        # session) passes the same gate the tool path honors.
        if not loaded["trusted"] and not is_session_granted(session_id, loaded["script"]):
            return JSONResponse(
                {
                    "error": f"workflow '{name}' is not trusted",
                    "preview_required": True,
                    "detail": (
                        "Approve it once from its preview card in chat; after that it "
                        "stays trusted."
                    ),
                },
                status_code=403,
            )
        script = loaded["script"]

    if not script:
        return JSONResponse({"error": "script or name required"}, status_code=400)

    # Parse for phases/name (also a final syntax gate before launch). parse_workflow
    # spawns the Node harness (blocking) — keep it off the event loop.
    from server.workflows.runtime import NodeNotFoundError, parse_workflow

    try:
        meta = await asyncio.to_thread(parse_workflow, script)
    except NodeNotFoundError as e:
        return JSONResponse({"error": str(e)}, status_code=503)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)

    # Launching from here IS the user's approval (the card's Approve button and
    # the /workflow command both land on this route), so remember it for the
    # session: the same script re-proposed later this session skips the card.
    grant_session(session_id, script)

    # And when the approved bytes ARE a saved workflow, the approval trusts it
    # durably — there is no separate trust step. The byte-match guard means an
    # inline script that merely shares a saved workflow's name can never trust
    # bytes the user did not just approve; editing the saved script later drops
    # trust via its hash pin, exactly as before.
    trusted_as = None
    for slug in dict.fromkeys(
        s for s in (store.slugify(name), store.slugify(str(meta.get("name") or ""))) if s
    ):
        saved = store.load_script(slug)
        if saved and saved["script"].strip() == script and not saved["trusted"]:
            store.approve_script(slug)
            trusted_as = slug
            break

    run_id = manager.start_run(
        script,
        args=args,
        session_id=session_id,
        model_key=model_key,
        model_id=model_id,
        effort_label=effort_label,
        workspace_path=workspace_path,
        budget_tokens=budget_tokens,
        phases=meta.get("phases", []),
        name=name or meta.get("name", ""),
        resume_from=resume_from,
        wake_on_finish=bool(session_id),
    )
    return {"run_id": run_id, "status": "running", "trusted_as": trusted_as}


@router.post("/runs/{run_id}/stop")
async def stop_run(run_id: str):
    ok = await manager.stop_run(run_id)
    return {"stopped": ok}


@router.get("/runs/{run_id}/events")
async def run_events(run_id: str, request: Request):
    """SSE stream of live events for one run (re-attachable after reload)."""
    from server.agents.event_bus import event_bus

    queue = event_bus.subscribe(f"workflow:{run_id}")

    async def gen():
        # Prime with the current snapshot so a late subscriber isn't blank.
        snap = manager.get_run(run_id)
        if snap:
            yield f"data: {json.dumps({'type': 'snapshot', 'run': snap})}\n\n"
            # If the run already finished before this subscription, its completion
            # event fired earlier and will never arrive — end the stream now
            # instead of hanging until the client disconnects.
            if snap.get("status") in manager.TERMINAL_STATUSES:
                event_bus.unsubscribe(f"workflow:{run_id}", queue)
                return
        try:
            while True:
                if await request.is_disconnected():
                    break
                try:
                    ev = await asyncio.wait_for(queue.get(), timeout=15)
                    yield f"data: {json.dumps(ev)}\n\n"
                    if _is_run_terminal(ev):
                        break
                except TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            event_bus.unsubscribe(f"workflow:{run_id}", queue)

    return StreamingResponse(gen(), media_type="text/event-stream")

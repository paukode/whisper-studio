"""Bridge from the chat endpoint to the on-device runtime.

Keeps server/chat/routes.py lean (and under the file-size budget): the endpoint
calls ``local_chat_response(...)`` once, right after the system prompt + messages
are built. This function decides whether the turn is a local (on-device) one,
fresh or an approval resume, and returns the ``StreamingResponse``, or ``None``
to let the cloud Claude path proceed.

Local turns run on the unified turn engine (server/chat/engine) through the
LocalAdapter with the LOCAL policy: the completion gate runs only while a goal
is active, and its judge is this same resident model (server/goals/
local_judge.py); an empty tool-executor model id keeps the permission
explainer offline, and compaction summarizes via the resident on-device model.
In Local mode the turn stays offline end to end; in Hybrid mode the auto-mode
classifier uses a cloud model.
"""

from __future__ import annotations

from fastapi.responses import StreamingResponse


def local_chat_response(
    *,
    model_key: str,
    body: dict,
    thinking_level: str | None = None,
    messages: list[dict],
    session_id: str,
    approved_tool_result,
    transcript: str = "",
    whisper_md_context: str,
    memory_context: str,
    plan_mode: bool,
    mode: str,
    ws_path,
    session_approvals: dict,
    session_denials: dict,
    session_config: dict,
    heartbeat=None,
    is_disconnected=None,
    ws_latch=None,
    slot_token: float | None = None,
    turn_source=None,
) -> StreamingResponse | None:
    from server.local.runtime import build_local_system_prompt, is_local_model, local_model_meta

    if not is_local_model(model_key):
        return None

    # Approval continuations flow through the same generic branch as the
    # cloud paths: routes.py rebuilds the canonical messages from the unified
    # pause store before calling here, so a local resume is a normal engine
    # turn continuing from the restored history.

    from server.local.runtime import supports_tools

    # Like the cloud paths, a tool-capable local model always gets the full
    # pool: the capability flag in the model registry is the only switch. The
    # full pool is a stable prompt prefix, so llama-server's prefix cache
    # absorbs the prefill cost after the first turn (the 32K default context
    # accommodates it). Thinking follows the composer's level, which the chat
    # route resolved against this model's own levels (``thinking_level`` is
    # None when the model cannot think).
    local_tools_on = supports_tools(model_key)
    # Context size: the composer's CTX slider value rides on EVERY local turn,
    # so the chip is the source of truth and a lazy server start can never run
    # at a stale size. Without this, a backend restart wiped the in-memory
    # sticky value and the next turn silently relaunched llama-server at the
    # registry default while the UI showed the user's larger choice (64K chip,
    # n_ctx=32768 exceed_context_size errors). Clamped like the load endpoint,
    # never trust a client-supplied size. Recorded via set_requested_n_ctx so
    # the non-chat callers (session summariser, index extraction) reuse the
    # same size instead of bouncing the server.
    n_ctx = body.get("local_context_window")
    if n_ctx is not None:
        # Ceiling is the model's own maximum (read from its weights), so a large
        # window loads at the size the model actually supports instead of a fixed
        # cap; 262144 is only the fallback when the max is not yet readable.
        from server.local.runtime import model_max_ctx

        ceiling = model_max_ctx(model_key) or 262144
        try:
            n_ctx = max(2048, min(int(n_ctx), ceiling))
        except (TypeError, ValueError):
            n_ctx = None
    if n_ctx:
        from server.local.runtime import set_requested_n_ctx

        set_requested_n_ctx(n_ctx)
    # Lean system prompt: the cloud one is tool/workspace-heavy (~2-2.5k tokens
    # the local model can't use), drop it to speed prefill and free n_ctx,
    # keeping only project/memory context plus, when tools are on, a short marker
    # that a workspace is connected (so the model reaches it via ws_* tools
    # instead of claiming no project was provided).
    local_system = build_local_system_prompt(
        whisper_md_context,
        memory_context,
        tools=local_tools_on,
        ws_path=ws_path or "",
    )

    async def _engine_turn():
        import asyncio

        # Cold start loads gigabytes; keep it off the event loop. serving
        # dispatches to the model's engine (llama-server or mlx_lm).
        # mark_busy registers this turn on the returned server atomically, so
        # a model switch (composer select, context slider) WAITS for the turn
        # instead of stopping the server mid-answer; end_turn in the finally
        # below releases it even when the client disconnects mid-stream.
        # serve_turn also releases it when Stop lands during the cold start.
        from server.attachment_store import load_session_attachments
        from server.chat import executor as tool_thread_pool
        from server.chat.engine import midturn_inbox
        from server.chat.engine.local import LocalAdapter
        from server.chat.engine.policy import LOCAL_POLICY
        from server.chat.engine.runner import TurnContext, run_turn
        from server.local import serving
        from server.utils import ndjson_dumps

        try:
            base_url = await serving.serve_turn(model_key, n_ctx)
        except Exception as e:
            # error_code marks a turn that never started (see routes.py's
            # setup failure frame).
            _load_error = {
                "error": str(e) or e.__class__.__name__,
                "error_code": "MODEL_LOAD_FAILED",
            }
            yield f"data: {ndjson_dumps(_load_error)}\n\n"
            # The turn ends before its round loop: what was queued for it
            # during the load is handed on here.
            for frame in midturn_inbox.close_and_announce(session_id, slot_token):
                yield frame
            yield "data: [DONE]\n\n"
            return

        try:
            adapter = LocalAdapter(
                model_key=model_key,
                base_url=base_url,
                system_prompt=local_system,
                thinking_level=thinking_level,
                tools_enabled=local_tools_on,
                wire_model=serving.wire_model(model_key),
                supports_tool_choice=serving.supports_tool_choice(model_key),
            )
            current_attachments = await asyncio.to_thread(load_session_attachments, session_id)
            turn_ctx = TurnContext(
                session_id=session_id,
                model_key=model_key,
                # The local memory/cost plumbing keys on the model KEY, and the
                # engine's generic hooks are overridden below anyway.
                model_id=model_key,
                messages=messages,
                adapter=adapter,
                policy=LOCAL_POLICY,
                loop=asyncio.get_running_loop(),
                executor=tool_thread_pool,
                cost_source="chat",
                plan_mode=plan_mode,
                mode=mode,
                ws_path=ws_path,
                # The chat route's workspace latch (see TurnContext.ws_latch).
                ws_latch=ws_latch,
                transcript=transcript,
                current_attachments=current_attachments,
                session_denials=session_denials,
                session_approvals=session_approvals,
                session_config=session_config,
                is_new_turn=approved_tool_result is None,
                # The chat route's busy slot: refreshed every round like a
                # cloud turn, and a closed tab ends the turn at the next round.
                heartbeat=heartbeat,
                is_disconnected=is_disconnected,
                midturn_inbox=True,
                progress_nudge=True,
                # The slot and the source the chat route bound to this turn.
                slot_token=slot_token,
                turn_source=turn_source,
                user_skill=body.get("force_skill") or None,
                # Offline invariants: no permission-explainer model, and the
                # local-aware memory hooks (model_mode gating) instead of the
                # generic cloud ones.
                tool_exec_model_id="",
                # Agents run on the model this chat runs on.
                agent_model_id=local_model_meta(model_key).get("id"),
                # No ultracode: an on-device turn never orchestrates, so the
                # field keeps its default and the Workflow tools stay out.
            )
            # The tools array of the first round is the array of every round
            # (the same rule as the cloud chat turn, server/chat/routes.py).
            from server.chat.engine.runner import _assemble_round_tools
            from server.chat.tool_pool import fixed_for_turn

            turn_ctx.tool_catalog = fixed_for_turn(lambda: _assemble_round_tools(turn_ctx))
            async for chunk in run_turn(turn_ctx):
                yield chunk
        finally:
            serving.end_turn()

    return StreamingResponse(_engine_turn(), media_type="text/event-stream")

"""``run_headless_turn``, a Python-callable, non-streaming primitive over the
shared agentic turn engine (server.chat.engine.runner.run_turn).

Backend code drives one turn to completion with no HTTP client involved:
the agent-report wake (server/agents/wake.py). There is no network route here;
this module is imported and awaited directly, the same way
server/agents/runtime.py's run_agent() is called in-process.

It mirrors server/agents/runtime.py's ``_run_agent_loop`` almost exactly: the
same ``unattended=True`` + fresh ``turn_scope_id`` + ``tool_catalog`` closure
construction of TurnContext, the same provider-adapter selection
(``_get_chat_model_meta`` -> Anthropic or OpenAI-on-Bedrock), and the same
"drain run_turn's pinned SSE ndjson frames" parsing loop. Read that function
first if you're touching this one.

Two differences from ``_run_agent_loop``, both deliberate:

  - The tool catalog is the same core pool interactive chat gets
    via progressive tool disclosure (``assemble_partitioned_pool``, built
    ONCE here rather than reassembled per round), no ``filter_tools_for_agent``
    narrowing and no ``get_agent_runtime_tools`` (Agent/SendMessage.agent):
    those are agent-hierarchy concepts a standalone
    headless run has no use for.
  - On-device (``local:...``) models are refused outright rather than wired
    up: the structured-output distillation (``distill_run_output``) goes
    through ``server.agents.providers.get_adapter``, which has no local
    branch: the exact reason ``_resolve_agent_model`` already excludes
    local candidates from its own fallback chain. Full local support
    additionally needs the llama-server cold-start dance (see
    server/local/route.py) and capability probing
    (supports_tools, the thinking levels) that is a materially separate piece of
    work, out of this primitive's scope.

Event vocabulary
-----------------
``run_headless_turn`` is an async generator yielding a small, STABLE dict
vocabulary, this function's OWN contract, deliberately distinct from
runner.py's pinned internal SSE frames (see that module's docstring on
golden-fixture pinning; those frames can reshape independently of this one):

    {"type": "text", "text": str}
        One flushed chunk of assistant text for a completed round (buffered
        per round, exactly like _run_agent_loop's own "text" progress event,
        not one per streamed delta). A ``Notify`` tool call is folded in
        here too (its message text), mirroring how _run_agent_loop's
        ``_finalize`` merges Notify into the agent's returned output.
    {"type": "tool_call", "name": str, "input": dict}
        A tool the model invoked, with its full (model-visible) input,
        unlike _run_agent_loop's progress events this is not preview-
        truncated, since the consumer here is code, not a UI card.
    {"type": "tool_result", "name": str, "output": str, "status": "ok" | "error"}
        That tool call's result.
    {"type": "team_progress", "event": dict}
        Live progress from an agent this turn spawned (Agent / run_agent):
        ``event`` is the untouched TeamProgressEvent dict the agent runtime
        publishes on server.agents.event_bus (phases team_started / started /
        turn_start / text / tool_call / tool_result / completed / failed /
        killed / team_completed, carrying agent_id, agent_name,
        agent_type, team_id, task, tool_name, tool_input_preview,
        output_preview, ...). The engine relays these while the spawning tool
        batch is still running, so they land between that round's "tool_call"
        and "tool_result" events, in publish order.
    {"type": "usage", "input_tokens": int, "output_tokens": int,
     "cache_read_tokens": int, "cache_creation_tokens": int, "cost_usd": float}
        Cumulative usage totals as of the latest completed round, with the
        cost the engine priced round by round (each at its own tier). Emitted
        once per round, and once more at the end if ``output_schema`` added
        an extra structured-output call, the LAST usage event is always the
        authoritative running total.
    {"type": "error", "message": str}
        A terminal round-level error surfaced by the engine, or a pre-flight
        failure (Local mode, unknown model_key, no cloud model configured,
        local model requested). Always followed by a "done" event with
        status="failed" for pre-flight failures.
    {"type": "structured", "output": dict}
        Present only when ``output_schema`` was given and the one-shot
        distillation call (_distill_structured) produced a schema-valid
        result. Absent (not an error) if validation failed twice.
    {"type": "folder_opened", "path": str}
        An approval executed inline switched the connected workspace.
    {"type": "done", "status": "completed" | "killed" | "failed",
     "stop_reason": "completed" | "round_limit" | "deadline" | "failed",
     "session_id": str}
        Always the last event, in the job vocabulary of
        server/agents/outcome.py. "killed" means a limit ended the run before
        a natural finish: "round_limit" when no rounds remained, "deadline"
        when its time ran out (mirrors AgentResult.stopped_early). "failed"
        means a pre-flight check stopped the run before any turn ran.

A raised exception from inside the turn itself (as opposed to a frame-level
"error") propagates to the caller rather than being swallowed, this mirrors
_run_agent_loop's own body (no broad try/except there either; that lives one
level up, in run_agent's orchestration shell, which this primitive has no
equivalent of).
"""

import asyncio
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

from server.agents.outcome import run_status

log = logging.getLogger("whisper-studio")

# Dedicated small pool for the blocking tool calls of headless runs, mirrors
# server.agents.runtime._agent_executor (its own dedicated pool), so a
# headless run never head-of-line-blocks the chat route's or the agent
# runtime's own executors. Model calls run on threads of their own
# (server/infrastructure/own_thread.py).
_HEADLESS_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="headless-exec")


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _round_catalog(session_id: str) -> list[dict]:
    """This round's advertised tools: the core pool, deduplicated by name.
    The chat-only core set stays deferred, since nobody attends."""
    from server.chat.tool_pool import assemble_partitioned_pool

    advertised, _deferred, _core = assemble_partitioned_pool(session_id=session_id, chat=False)
    seen: set[str] = set()
    tools: list[dict] = []
    for t in advertised:
        if t["name"] not in seen:
            seen.add(t["name"])
            tools.append(t)
    from server.tool_inputs import ToolCatalog

    return ToolCatalog(tools, available=[*advertised, *_deferred])


async def run_headless_turn(
    prompt: str,
    *,
    workspace_path: str | None = None,
    model_key: str | None = None,
    output_schema: dict | None = None,
    ephemeral: bool = False,
    session_id: str | None = None,
    max_rounds: int | None = None,
    system_hint: str | None = None,
    scope_id: str | None = None,
    cost_source: str = "headless",
    effort_level: str | None = None,
) -> AsyncIterator[dict]:
    """Run one full agentic turn headlessly and yield progress/result events.

    Args:
        prompt: The user-turn text handed to the model.
        workspace_path: Workspace to run against for this call only (via the
            same context-local override worktree-isolated agents already use,
            server.workspace.state.set_workspace_override), never mutates
            the process-wide connected workspace. None means the folder of
            the session (same as a chat turn of it).
        model_key: A ``chat_models`` config key. None resolves the user's
            default chat model via the exact fallback chain
            server.agents.runtime._resolve_agent_model already implements
            (skips on-device candidates). An on-device model, explicit or
            resolved, is refused, see the module docstring.
        output_schema: When given, one extra one-shot structured-output call
            runs after the turn via server.agents.runtime_support.distill_run_output
            (with its own single schema-repair retry).
        ephemeral: When True, this run's session id is never written to
            sessions.db, no row is created, no message is appended. When
            False (default), the prompt and the final answer are appended via
            server.infrastructure.sessions.append_message, the same
            out-of-band write path background tasks already use to persist
            into a session with no frontend attached (that helper lazily
            creates the row on first write, so a brand new session_id works).
        session_id: Reused verbatim if given; otherwise a fresh uuid4 hex.
            Note this is a real sessions.db key when ephemeral=False, so a
            caller-supplied id must not collide with a live chat session it
            doesn't intend to append into.
        max_rounds: Caps model rounds this turn gets. None takes the round
            limit from Settings (server/infrastructure/run_limits.py), and
            the run also gets the Settings time limit.
        system_hint: Extra paragraph appended to the system prompt (e.g. the
            agent-report wake's note on how to answer).
        scope_id: Keys this run's turn-scoped state (goal store, auto-mode
            breaker) as f"exec:{scope_id}" instead of f"exec:{session_id}".
            Lets several runs share one ``session_id`` (tool dispatch, agent
            registry and costs all stay keyed by
            session_id) while each keeps its own turn state. None keys it as
            f"exec:{session_id}".
        cost_source: The ``source`` recorded on this run's cost rows
            (server.costs.sources): the agent-report wake passes "wake".
        effort_level: The thinking level to run at, clamped to the model's
            ladder. None takes the configured ``effort_level``. The
            agent-report wake passes the level of its session.

    Yields:
        Event dicts per the vocabulary documented in this module's docstring.
    """
    from server.agents.config import get_agent_config
    from server.agents.providers import model_key_for_id
    from server.agents.runtime import _resolve_agent_model
    from server.agents.runtime_support import distill_run_output
    from server.chat.infra import _get_chat_model_meta
    from server.chat.tool_index import build_deferred_index
    from server.chat.tool_pool import assemble_partitioned_pool
    from server.infrastructure.config import load_config
    from server.local.runtime import is_local_model_id
    from server.workspace import get_workspace_path
    from server.workspace.state import reset_workspace_override, set_workspace_override

    session_id = session_id or uuid.uuid4().hex
    # Turn state is per run: a caller running several turns against one
    # session_id passes a distinct scope_id so their turn state never collides.
    turn_scope_id = f"exec:{scope_id or session_id}"

    # ── Local mode ────────────────────────────────────────────────────────
    # This runner serves cloud models only, and Local mode keeps every call on
    # this Mac: refuse before a model is resolved, so no caller (the agent
    # wake, anything later) can reach the cloud default through it.
    from server.infrastructure.cloud_guard import cloud_refusal

    refusal = cloud_refusal("A background assistant turn")
    if refusal:
        log.info("run_headless_turn: refused in Local mode")
        yield {"type": "error", "message": refusal}
        yield {
            "type": "done",
            "status": "failed",
            "stop_reason": "failed",
            "session_id": session_id,
        }
        return

    # ── Model resolution ──────────────────────────────────────────────────
    cfg = load_config()
    chat_models = cfg.get("chat_models", {})
    _agent_cfg = get_agent_config("general")

    if model_key:
        if model_key not in chat_models:
            log.warning("run_headless_turn: unknown chat model key %r", model_key)
            yield {"type": "error", "message": f"Unknown chat model key: {model_key!r}"}
            yield {
                "type": "done",
                "status": "failed",
                "stop_reason": "failed",
                "session_id": session_id,
            }
            return
        resolved_model_key = model_key
        model_id = chat_models[model_key]
    else:
        model_id = _resolve_agent_model(None, _agent_cfg)
        if not model_id:
            log.warning("run_headless_turn: cannot run, every configured chat model is on-device")
            yield {
                "type": "error",
                "message": (
                    "No cloud chat model configured: every chat_models entry is "
                    "on-device (local:*), which run_headless_turn cannot use."
                ),
            }
            yield {
                "type": "done",
                "status": "failed",
                "stop_reason": "failed",
                "session_id": session_id,
            }
            return
        resolved_model_key = model_key_for_id(model_id)

    if is_local_model_id(model_id):
        log.warning("run_headless_turn: refusing on-device model %r", model_id)
        yield {
            "type": "error",
            "message": (
                f"On-device model {model_id!r} is not supported by run_headless_turn "
                "(structured-output distillation has no local adapter branch, and full "
                "local support needs its own cold-start/capability wiring). Pick a cloud "
                "model_key."
            ),
        }
        yield {
            "type": "done",
            "status": "failed",
            "stop_reason": "failed",
            "session_id": session_id,
        }
        return

    # ── Workspace override (this call only; never touches the global one) ──
    _ws_token = set_workspace_override(workspace_path) if workspace_path is not None else None
    # An unpinned run works in the folder of its session, like a chat turn of
    # it (a session that is not stored has no folder).
    from server.infrastructure import session_paths
    from server.workspace.state import bind_session_folder, unbind_session_folder

    _folder_token = (
        bind_session_folder(session_id, session_paths.session_folder(session_id) or "")
        if workspace_path is None
        else None
    )
    if workspace_path is not None:
        # Same cwd-tracker scoping a worktree-isolated agent gets (see
        # server.agents.runtime.run_agent): without this, a shell tool call
        # made under this override stores its cwd under a key keyed to
        # `workspace_path`, and nothing below ever clears it, a guaranteed
        # per-call leak, not just a race, since this override has no worktree
        # teardown to piggyback cleanup on.
        from server.cwd_tracker import register_override

        register_override(workspace_path)
    try:
        # An unpinned run (the agent wake) works under a latch like a
        # chat turn's: once the user disconnects (or switches away from) the
        # workspace it started in, its workspace tools are refused instead of
        # pausing on a folder picker or acting on the folder connected in its
        # place. A pinned run keeps its own root and needs none.
        from server.workspace.state import latch_workspace

        ws_latch = latch_workspace(get_workspace_path) if workspace_path is None else None
        ws_path = get_workspace_path()

        if not ephemeral:
            from server.infrastructure.sessions import append_message

            await append_message(
                session_id,
                {"role": "user", "content": prompt, "timestamp": _utc_now_iso()},
            )

        # The turn's only user message; reused verbatim for the TurnContext.
        messages = [{"role": "user", "content": prompt}]

        # ── Tool catalog: the core set ───────────────────────────────────────
        # Progressive tool disclosure: assemble_partitioned_pool for this
        # session, but WITHOUT filter_tools_for_agent or
        # get_agent_runtime_tools (see the module docstring). The tools array
        # is the core set, like a chat turn's: a tool the model loads with
        # ToolSearch runs through the dispatcher (UseTool). Everything
        # deferred is folded into a compact index appended to the system
        # prompt below.
        _advertised0, deferred, _core_count = assemble_partitioned_pool(
            session_id=session_id, chat=False
        )
        from server.tool_dispatch import uses_dispatcher

        deferred_tool_index = build_deferred_index(
            deferred, dispatcher=uses_dispatcher(resolved_model_key)
        )

        from server.chat.tool_pool import fixed_for_turn

        _tool_catalog = fixed_for_turn(lambda: (_round_catalog(session_id), None))

        system = (
            "You are completing a single headless task with no human attending this "
            "session and no chat UI. Use the available tools directly, make reasonable "
            "assumptions instead of asking clarifying questions (nobody will answer), "
            "and give a complete, self-contained final answer."
        )
        if not ws_path:
            system += (
                "\n\nNo workspace folder is connected. File tools (Read, Grep, "
                "Glob, etc.) are not available."
            )
        if system_hint:
            system += "\n\n" + system_hint.strip()
        if deferred_tool_index:
            system += "\n\n" + deferred_tool_index

        # ── Provider adapter, same chat_model_meta.provider check
        # server/chat/routes.py and agents/runtime.py both use. ─────────────
        loop = asyncio.get_event_loop()
        _provider = _get_chat_model_meta().get(resolved_model_key, {}).get("provider", "anthropic")
        # Same rule as cron: a headless turn reasons at the configured effort
        # (or the caller's level), clamped to its model. None here meant no
        # ``thinking`` block at all, so headless work was quietly shallower
        # than the same prompt in chat.
        from server.chat.infra import effort_for_model

        _effort_label = effort_for_model(resolved_model_key, effort_level)
        if _provider == "openai_bedrock":
            from server.chat.engine.openai import OpenAIResponsesAdapter

            adapter = OpenAIResponsesAdapter(
                model_key=resolved_model_key,
                model_id=model_id,
                system_prompt=system,
                effort_label=_effort_label,
                session_id=session_id,
            )
        else:
            from server.chat.caching import agent_cache_args
            from server.chat.engine.anthropic import AnthropicAdapter

            adapter = AnthropicAdapter(
                model_key=resolved_model_key,
                model_id=model_id,
                system_prompt=system,
                **agent_cache_args(system),
                effort_label=_effort_label,
            )

        from server.chat.engine.policy import TurnPolicy
        from server.chat.engine.runner import TurnContext, run_turn
        from server.infrastructure.run_limits import round_limit, time_limit_seconds

        rounds = max_rounds or round_limit()
        deadline = time_limit_seconds()
        # The run's time ends here for the turn and for the structured-output
        # call after it: that call is paid work of the run, as for an agent
        # (server/agents/run_result.py). The engine reads the same rule.
        run_ends_at = (time.monotonic() + deadline) if deadline else None
        ctx = TurnContext(
            session_id=session_id,
            model_key=resolved_model_key,
            model_id=model_id,
            messages=messages,
            adapter=adapter,
            policy=TurnPolicy(
                max_rounds=rounds,
                deadline_seconds=deadline,
                completion_gate=False,
            ),
            loop=loop,
            executor=_HEADLESS_EXECUTOR,
            cost_source=cost_source,
            tool_exec_model_id=model_id,
            # Agents this run spawns inherit the same level.
            effort_label=_effort_label,
            unattended=True,
            mode="default",
            session_approvals={},
            session_config={},
            turn_scope_id=turn_scope_id,
            tool_catalog=_tool_catalog,
            ws_latch=ws_latch,
        )

        # ── Drain run_turn: an async generator yielding SSE-format ndjson
        # strings ("data: {...}\n\n" / "data: [DONE]\n\n" / ": hb\n\n"
        # heartbeat comments). THIS PARSING IS COUPLED TO runner.py's PINNED
        # SSE FRAME VOCABULARY, exactly like _run_agent_loop's own drain,
        # see that function's comment before touching this one. ────────────
        rounds_used = 0
        compaction_failed = False
        all_text_parts: list[str] = []
        round_text_parts: list[str] = []
        final_usage = {
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_tokens": 0,
            "cache_creation_tokens": 0,
            "cost_usd": 0.0,
        }

        def _flush_round_text() -> str | None:
            if not round_text_parts:
                return None
            text = "".join(round_text_parts)
            round_text_parts.clear()
            if not text.strip():
                return None
            all_text_parts.append(text)
            return text

        try:
            async for chunk in run_turn(ctx):
                for raw_line in chunk.splitlines():
                    if not raw_line.startswith("data: "):
                        continue  # heartbeat comments (": hb") and blank lines
                    payload = raw_line[len("data: ") :]
                    if payload == "[DONE]":
                        continue
                    try:
                        frame = json.loads(payload)
                    except json.JSONDecodeError:
                        continue

                    if "usage" in frame:
                        u = frame["usage"]
                        final_usage = {
                            "input_tokens": u.get("total_input", 0),
                            "output_tokens": u.get("total_output", 0),
                            "cache_read_tokens": u.get("total_cache_read", 0),
                            "cache_creation_tokens": u.get("total_cache_creation", 0),
                            "cost_usd": u.get("estimated_cost_usd", 0.0),
                        }
                        rounds_used += 1
                        flushed = _flush_round_text()
                        if flushed:
                            yield {"type": "text", "text": flushed}
                        yield {"type": "usage", **final_usage}
                    elif "text" in frame and isinstance(frame.get("text"), str):
                        round_text_parts.append(frame["text"])
                    elif "error" in frame:
                        compaction_failed |= frame.get("error_code") == "COMPACTION_FAILED"
                        yield {"type": "error", "message": frame["error"]}
                    elif "skill_input" in frame:
                        tool_name = frame["skill_input"]
                        tool_input = frame.get("input") or {}
                        yield {"type": "tool_call", "name": tool_name, "input": tool_input}
                    elif "skill_result" in frame:
                        tool_name = frame["skill_result"]
                        output = frame.get("output") or ""
                        yield {
                            "type": "tool_result",
                            "name": tool_name,
                            "output": output,
                            # The gate decided (tool_executor.tool_outcome).
                            "status": "error" if frame.get("is_error") else "ok",
                        }
                    elif "team_progress" in frame:
                        # Untouched TeamProgressEvent from the agent runtime; the
                        # engine relays it mid-batch, so it lands between this
                        # round's tool_call and tool_result events.
                        yield {"type": "team_progress", "event": frame["team_progress"]}
                    elif "notify" in frame:
                        msg = (frame["notify"] or {}).get("message", "")
                        if msg:
                            all_text_parts.append(msg)
                            yield {"type": "text", "text": msg}
                    elif "ws_folder_opened" in frame and frame["ws_folder_opened"]:
                        yield {"type": "folder_opened", "path": str(frame["ws_folder_opened"])}
        finally:
            flushed = _flush_round_text()  # catch trailing text with no following usage frame
            if flushed:
                yield {"type": "text", "text": flushed}

        # The engine already drained its terminal cleanup. Preserve any text
        # flushed above, but never distill or store a false successful answer.
        if compaction_failed:
            yield {
                "type": "done",
                "status": "failed",
                "stop_reason": "failed",
                "session_id": session_id,
            }
            return

        # Ended by a limit, not by the model: the round limit, or the soft time
        # limit at which the engine forced the last round. An answer the model
        # gave by itself is a completed run, also when the clock was late.
        time_up = bool(ctx.deadline_forced)
        stop_reason = "deadline" if time_up else "round_limit"
        stopped_early = rounds_used >= rounds or time_up
        collected_text = "\n\n".join(all_text_parts)

        structured = None
        if output_schema is not None:
            structured, final_usage = await distill_run_output(
                model_key=resolved_model_key,
                model_id=model_id,
                system=system,
                messages=ctx.messages,
                final_text=collected_text,
                stopped_early=stopped_early,
                schema=output_schema,
                config=_agent_cfg,
                usage=final_usage,
                session_id=session_id,
                source=cost_source,
                deadline=run_ends_at,
            )
            yield {"type": "usage", **final_usage}
            if structured is not None:
                yield {"type": "structured", "output": structured}

        if not ephemeral:
            from server.infrastructure.sessions import append_message

            final_message: dict = {
                "role": "assistant",
                "content": collected_text,
                "timestamp": _utc_now_iso(),
            }
            if structured is not None:
                final_message["structured_output"] = structured
            await append_message(session_id, final_message)

        reason = stop_reason if stopped_early else "completed"
        yield {
            "type": "done",
            "status": run_status(reason),
            "stop_reason": reason,
            "session_id": session_id,
        }
    finally:
        if _folder_token is not None:
            unbind_session_folder(_folder_token)
        if _ws_token is not None:
            reset_workspace_override(_ws_token)
        if workspace_path is not None:
            from server.cwd_tracker import clear_override

            clear_override(session_id, workspace_path)

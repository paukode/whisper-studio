"""
Tool router: pure dispatch layer.

Maps tool names to handler functions. No lifecycle management (hooks, permissions,
input cloning, abort): that belongs in tool_executor.py.

Each route returns (output_string, side_effects_list) where side_effects are dicts
ready for ndjson_dumps.
"""

import asyncio
import json
import logging
from concurrent.futures import ThreadPoolExecutor

log = logging.getLogger("whisper-studio")

# Side effect keys with special meaning for the executor layer
SIDE_EFFECT_PAUSE = "_pause"  # Signals stream should pause (AskUser)


def _submit(loop: asyncio.AbstractEventLoop, executor: ThreadPoolExecutor, fn):
    """run_in_executor with contextvars propagation.

    Plain run_in_executor drops the calling context, which would silently
    break the per-agent workspace override (worktree isolation) the moment a
    tool body runs on the thread pool. Copying the context at submission
    keeps get_workspace_path() honest on worker threads.
    """
    import contextvars

    ctx = contextvars.copy_context()
    return loop.run_in_executor(executor, ctx.run, fn)


async def route_tool(
    tool_name: str,
    tool_input: dict,
    *,
    loop: asyncio.AbstractEventLoop,
    executor: ThreadPoolExecutor,
    transcript: str,
    attachments: dict | None,
    session_id: str,
    model_id: str,
    tool_use_id: str,
    origin: str = "chat",
    effort_label: str | None = None,
    event_channel: str | None = None,
    tool_scope=None,
) -> tuple[str, list[dict]]:
    """Dispatch a tool call to its handler.

    ``event_channel`` is where agent progress for this turn is published
    (None: the session id). A nested agent's own channel takes precedence.

    ``tool_scope`` (server.agents.tool_access.ToolScope) is the calling agent
    run's entitlement, None outside an agent. The executor already refused
    every name outside it; here it bounds what ToolSearch finds and keys
    where its matches are recorded as found.

    Returns:
        (output, side_effects) where side_effects is a list of dicts.
        Each side effect dict is an SSE event payload (e.g. {"todo_update": ...}).
        A side effect with key "_pause" signals the stream should pause.
    """
    side_effects: list[dict] = []

    # --- MCP tools ---
    from server.mcp import mcp_manager

    if mcp_manager.is_mcp_tool(tool_name):
        from server.skills import execute_mcp_tool

        output = await execute_mcp_tool(tool_name, tool_input)
        return output, side_effects

    # --- Live preview tools ---
    # Async branch (not @register_executor's sync/thread-pool path): the
    # Playwright objects a preview session owns must stay bound to this one
    # running event loop.
    from server.preview.tools import PREVIEW_TOOL_NAMES

    if tool_name in PREVIEW_TOOL_NAMES:
        from server.preview.router import execute_preview_tool

        output = await execute_preview_tool(tool_name, tool_input)
        return output, side_effects

    # --- Task tools ---
    if tool_name in ("Tasks.create", "Tasks.update", "Tasks.list", "Tasks.get", "Tasks.remove"):
        from server.tasks_tracker import execute_task_tool, get_session_tasks

        output = await _submit(
            loop, executor, lambda ci=tool_input: execute_task_tool(tool_name, ci, session_id)
        )
        side_effects.append({"todo_update": get_session_tasks(session_id)})
        return output, side_effects

    # --- Background-task tools (unified registry; distinct from the todo
    # tracker's task_* family above) ---
    # A blocking wait runs on the loop (asyncio.sleep between reads), never on
    # a worker thread, so a long wait holds no thread.
    if tool_name == "Job.wait":
        from server.tasks.wait import execute_task_wait

        return await execute_task_wait(tool_input, session_id), side_effects

    from server.tasks.tools import BACKGROUND_TASK_TOOL_NAMES

    if tool_name in BACKGROUND_TASK_TOOL_NAMES:
        from server.tasks.tools import execute_background_task_tool

        output = await _submit(
            loop,
            executor,
            lambda ci=tool_input: execute_background_task_tool(tool_name, ci, session_id),
        )
        return output, side_effects

    # --- Cron tools ---
    if tool_name in ("Cron.create", "Cron.update", "Cron.run", "Cron.list", "Cron.delete"):
        from server.cron_scheduler import execute_cron_tool

        output = await _submit(
            loop,
            executor,
            lambda ci=tool_input: execute_cron_tool(tool_name, ci, session_id=session_id),
        )
        return output, side_effects

    # --- LSP tools ---
    if tool_name == "Diagnostics":
        from server.lsp import execute_lsp_tool

        output = await _submit(
            loop, executor, lambda ci=tool_input: execute_lsp_tool(tool_name, ci)
        )
        return output, side_effects

    # --- Sleep ---
    if tool_name == "Sleep":
        secs = min(float(tool_input.get("seconds", 3)), 30)
        await asyncio.sleep(secs)
        # The runner emitted the call's skill frame and the gate emits its
        # skill_result (with its meta), as for every other tool, so the
        # router adds no frame of its own.
        return f"Slept for {secs} seconds.", side_effects

    # --- Ask user question ---
    if tool_name == "AskUser":
        from server.ask_user import question_options_refusal

        question_text = tool_input.get("question", "")
        options = tool_input.get("options", [])
        refusal = question_options_refusal(options)
        if refusal:
            return refusal, side_effects
        side_effects.append(
            {
                "user_question": {
                    "question": question_text,
                    "options": options,
                    "tool_use_id": tool_use_id,
                }
            }
        )
        side_effects.append({SIDE_EFFECT_PAUSE: True})
        output = "[PAUSE] Waiting for user to answer the question. The user's reply will arrive as their next message."
        return output, side_effects

    # --- Artifact.create: emit a self-contained artifact card ---
    # (SSE key stays `program_artifact`: internal, decoupled from the tool name.)
    if tool_name == "Artifact.create":
        title = tool_input.get("title", "Untitled Artifact")
        html = tool_input.get("html", "")
        description = tool_input.get("description", "")
        side_effects.append(
            {
                "program_artifact": {
                    "title": title,
                    "html": html,
                    "description": description,
                    "tool_use_id": tool_use_id,
                }
            }
        )
        # Remember it so Artifact.read / Artifact.edit can change it in place
        # later in the session instead of regenerating it (server/artifacts.py).
        from server.artifacts import record_artifact

        record_artifact(
            session_id, title=title, html=html, description=description, tool_use_id=tool_use_id
        )
        output = (
            f"Artifact '{title}' added to the chat. The user can preview and download it. "
            "For later changes use Artifact (action read) and Artifact (action edit) (find them with "
            "ToolSearch) rather than regenerating."
        )
        return output, side_effects

    if tool_name == "Artifact.read":
        from server.artifacts import execute_read_artifact

        output = await _submit(
            loop, executor, lambda ci=tool_input: execute_read_artifact(ci, session_id)
        )
        return output, side_effects

    if tool_name == "Artifact.edit":
        from server.artifacts import execute_edit_artifact

        output, effects = await _submit(
            loop,
            executor,
            lambda ci=tool_input: execute_edit_artifact(ci, session_id, tool_use_id),
        )
        side_effects.extend(effects)
        return output, side_effects

    # --- Visual.diagram / Visual.chart: inline diagram or chart card ---
    # Both emit the same `viz_artifact` side effect (one card, two kinds) and
    # neither is approval-gated: nothing is written and nothing runs on the
    # host: the chart spec is evaluated in a sandboxed iframe.
    if tool_name in ("Visual.diagram", "Visual.chart"):
        from server.visuals import check_svg_geometry, validate_chart_spec, validate_svg

        title = tool_input.get("title", "Untitled")
        description = tool_input.get("description", "")

        if tool_name == "Visual.diagram":
            svg = tool_input.get("svg", "")
            # Geometry problems bounce at most once per session (the resubmit
            # renders regardless), so a sloppy model gets one repair round and
            # can never retry-loop.
            error = validate_svg(svg) or check_svg_geometry(svg, session_id)
            if error:
                return error, side_effects
            payload = {"kind": "svg", "source": svg}
        else:
            spec, error = validate_chart_spec(tool_input.get("spec"))
            if error:
                return error, side_effects
            payload = {"kind": "chart", "source": json.dumps(spec)}

        side_effects.append(
            {
                "viz_artifact": {
                    **payload,
                    "title": title,
                    "description": description,
                    "tool_use_id": tool_use_id,
                }
            }
        )
        noun = "Diagram" if tool_name == "Visual.diagram" else "Chart"
        return (
            f"{noun} '{title}' is now rendered in the chat, with download and copy "
            "buttons. Do not repeat its contents; add at most a short sentence of "
            "context.",
            side_effects,
        )

    # --- Plan: persist a plan doc + emit a plan card ---
    # Mirrors Artifact.create: the full markdown goes to data/plans/ (not the
    # chat), and a `plan_generated` side-effect renders a compact card that
    # opens the plan in the dock.
    if tool_name == "Plan":
        from server.plans.store import write_plan

        title = tool_input.get("title", "Plan")
        summary = tool_input.get("summary", "")
        markdown = tool_input.get("markdown", "")
        saved = await _submit(
            loop,
            executor,
            lambda: write_plan(session_id, title, markdown),
        )
        side_effects.append(
            {
                "plan_generated": {
                    "id": saved["id"],
                    "title": title,
                    "summary": summary,
                    "tool_use_id": tool_use_id,
                }
            }
        )
        output = (
            f"Plan '{title}' saved and opened in the side pane. "
            "Now reply with ONLY the one-line summary: do not repeat the plan here."
        )
        return output, side_effects

    # --- Workspace open folder ---
    if tool_name == "OpenFolder":
        from server.approval.markers import APPROVAL, is_app_request
        from server.workspace import execute_open_folder

        result = await _submit(loop, executor, lambda ci=tool_input: execute_open_folder(ci))
        if is_app_request(result, APPROVAL):
            return result, side_effects  # the folder_access card
        parsed = json.loads(result)
        if parsed.get("__ws_switch__"):
            side_effects.append({"ws_folder_opened": parsed["__ws_switch__"]})
        return result, side_effects

    # --- Notebook tools ---
    from server.notebook import NOTEBOOK_TOOL_NAMES, execute_notebook_tool

    if tool_name in NOTEBOOK_TOOL_NAMES:
        output = await _submit(
            loop, executor, lambda ci=tool_input: execute_notebook_tool(tool_name, ci)
        )
        return output, side_effects

    # --- Config tools ---
    if tool_name == "Config.get":
        from server.agent_tools import execute_config_get

        output = await _submit(loop, executor, lambda ci=tool_input: execute_config_get(ci))
        return output, side_effects

    if tool_name == "Config.set":
        from server.agent_tools import execute_config_set

        output = await _submit(loop, executor, lambda ci=tool_input: execute_config_set(ci))
        return output, side_effects

    # --- Skill list ---
    if tool_name == "Skill.list":
        from server.agent_tools import execute_skill_list

        output = await _submit(loop, executor, execute_skill_list)
        return output, side_effects

    if tool_name == "SkillManage":
        from server.agent_tools import execute_skill_manage

        output = await _submit(
            loop, executor, lambda ci=tool_input: execute_skill_manage(ci, session_id)
        )
        return output, side_effects

    if tool_name == "SessionSearch":
        from server.agent_tools import execute_session_search

        output = await _submit(
            loop, executor, lambda ci=tool_input: execute_session_search(ci, session_id)
        )
        return output, side_effects

    # --- Skill invoke (agent-powered) ---
    if tool_name == "Skill.run":
        from server.agents.runtime import run_agent

        skill_name = tool_input.get("skill_name", "")
        skill_input_text = tool_input.get("input", "")
        result = await run_agent(
            f"Use the {skill_name} skill to: {skill_input_text}",
            agent_type="general",
            session_id=session_id,
            model_id_override=model_id,
            # Same as Agent and Team.create below: the skill's agent runs
            # at the turn's effort. Omitting it ran skills at no effort at all.
            effort_label=effort_label,
        )
        output = f"[Skill Agent Result]\n{result.output}"
        return output, side_effects

    # --- Tool search ---
    if tool_name == "ToolSearch":
        from server.agent_tools import execute_tool_search
        from server.chat.tool_pool import assemble_full_catalog
        from server.infrastructure.effort import is_ultracode

        # The TRUE full catalog (pre-partition): every registered tool,
        # including the plan, preview, worktree and background-task tools.
        # A match comes back with its schema, to call through the dispatcher
        # (the executor resolves UseTool before this router is reached).
        # ultracode rides along so the catalog matches the
        # round's own: searching for "workflow" from an ultracode turn must not
        # come back empty for tools the very same turn can call.
        all_t = assemble_full_catalog(ultracode=is_ultracode(effort_label))
        if tool_scope is not None:
            # An agent finds only what it may run (a read-only agent is never
            # handed a write tool's schema).
            from server.tool_surface import surface_names

            offered = surface_names(tool_scope.permitted)
            all_t = [t for t in all_t if t["name"] in offered]
        output = execute_tool_search(tool_input, all_t)
        return output, side_effects

    # --- MCP resources ---
    if tool_name == "McpResources.list":
        from server.agent_tools import execute_list_mcp_resources

        output = await _submit(loop, executor, lambda ci=tool_input: execute_list_mcp_resources(ci))
        return output, side_effects

    if tool_name == "McpResources.read":
        from server.agent_tools import execute_read_mcp_resource

        output = await execute_read_mcp_resource(tool_input)
        return output, side_effects

    # --- Notify user ---
    if tool_name == "Notify":
        message = tool_input.get("message", "")
        side_effects.append(
            {
                "notify": {
                    "message": message,
                    "status": tool_input.get("status", "normal"),
                    "title": tool_input.get("title", ""),
                }
            }
        )
        # Durable record behind the header bell: the toast alone is lost on
        # a 5s timer if nobody is looking. Best-effort by design.
        try:
            from server.notifications import record_notification

            record_notification(
                session_id=session_id,
                source=origin,
                title=tool_input.get("title", ""),
                message=message,
                status=tool_input.get("status", "normal"),
            )
        except Exception as e:
            log.warning("Notify: durable record failed: %s", e)
        # Carry the delivered message in the tool_result itself, not a generic
        # ack: the side-effect dict above is invisible to the model's own
        # transcript and to any evaluator reading it (server.goals.tail.
        # render_tail renders tool_result content into the judged tail for
        # the completion gate and cron's verify-and-continue), where a plain
        # "sent." would make a delivered report look like missing work.
        if message.strip():
            return f"Notification sent to user: {message}", side_effects
        return "Notification sent to user.", side_effects

    # --- Workflow tools (ultracode runtime) ---
    if tool_name == "Workflow.run":
        from server.workflows.tools import execute_workflow_run

        output, extra = await execute_workflow_run(tool_input, session_id, model_id, effort_label)
        side_effects.extend(extra)
        return output, side_effects

    if tool_name == "Workflow.status":
        from server.workflows.tools import execute_workflow_status

        return execute_workflow_status(tool_input, session_id), side_effects

    if tool_name == "Workflow.wait":
        from server.workflows.tools import execute_workflow_wait

        return await execute_workflow_wait(tool_input, session_id), side_effects

    if tool_name == "Workflow.save":
        from server.workflows.tools import execute_workflow_save

        return await execute_workflow_save(tool_input, session_id), side_effects

    if tool_name == "Workflow.delete":
        from server.workflows.tools import execute_workflow_delete

        return execute_workflow_delete(tool_input), side_effects

    if tool_name == "Workflow.list":
        from server.workflows.tools import execute_workflow_list

        return execute_workflow_list(tool_input, session_id), side_effects

    # --- CI tools (watch + autofix) ---
    if tool_name == "CI.watch":
        from server.ci.tools import execute_ci_watch

        output, extra = await execute_ci_watch(tool_input, session_id)
        side_effects.extend(extra)
        return output, side_effects

    if tool_name == "CI.status":
        from server.ci.tools import execute_ci_status

        return await execute_ci_status(tool_input, session_id), side_effects

    if tool_name == "CI.autofix":
        from server.ci.tools import execute_ci_autofix

        output, extra = await execute_ci_autofix(tool_input, session_id, model_id, effort_label)
        side_effects.extend(extra)
        return output, side_effects

    # --- Agent tools ---
    # Agent / SendMessage.agent / receive_messages / complete_coordination
    # are dispatched from an agent's OWN turn too (server.agents.runtime's
    # unattended inner loop, ported onto this shared executor). Read the
    # ambient nesting context (None outside an agent's own loop, e.g.
    # interactive chat) so a nested call threads the calling agent's real
    # id/depth/team/event-channel through instead of behaving as a fresh,
    # unrelated top-level spawn every time.
    if tool_name in (
        "Agent",
        "SendMessage.agent",
        "receive_messages",
        "complete_coordination",
        "Team.create",
    ):
        from server.agents.runtime import agent_nesting_ctx

        _nesting = agent_nesting_ctx.get()
    else:
        _nesting = None

    if tool_name == "Agent":
        from server.agent_tools import execute_spawn_agent

        output = await execute_spawn_agent(
            tool_input,
            session_id,
            model_id,
            effort_label=effort_label,
            parent_agent_id=_nesting["agent_id"] if _nesting else None,
            depth=_nesting["depth"] if _nesting else 0,
            team_id=_nesting["team_id"] if _nesting else None,
            event_channel=(_nesting["event_channel"] if _nesting else None) or event_channel,
        )
        return output, side_effects

    if tool_name == "SendMessage.agent":
        from server.agent_tools import execute_send_message

        output = execute_send_message(
            tool_input, session_id, from_id=_nesting["agent_id"] if _nesting else "main"
        )
        return output, side_effects

    if tool_name == "receive_messages":
        # Agent-runtime-only tool (server.agents.tools.get_agent_runtime_tools):
        # never advertised outside an agent's own loop, so _nesting is
        # always set here in practice; degrade gracefully if it somehow isn't.
        if _nesting is None:
            return (
                "Error: receive_messages is only available inside an agent's own turn.",
                side_effects,
            )
        from server.agents.messaging import message_bus

        msgs = message_bus.receive(_nesting["agent_id"])
        if not msgs:
            return "No pending messages.", side_effects
        return "\n".join(f"[From {m.from_id}]: {m.content}" for m in msgs), side_effects

    if tool_name == "complete_coordination":
        # Agent-runtime-only tool. It resolves as a normal tool_result
        # carrying the summary; the coordinator's next round then ends the
        # turn once it has nothing further to do.
        return tool_input.get("summary", "Coordination complete."), side_effects

    if tool_name == "ListAgents":
        from server.agent_tools import execute_list_agents

        output = execute_list_agents(session_id)
        return output, side_effects

    if tool_name == "ListSessions":
        from server.agent_tools import execute_list_sessions

        output = execute_list_sessions(session_id)
        return output, side_effects

    if tool_name == "SendMessage.session":
        from server.agent_tools import execute_send_session_message

        output = execute_send_session_message(tool_input, session_id)
        return output, side_effects

    if tool_name == "Team.create":
        from server.agent_tools import execute_team_create

        output, team_payload = await execute_team_create(
            tool_input,
            model_id,
            session_id,
            effort_label=effort_label,
            parent_agent_id=_nesting["agent_id"] if _nesting else None,
            depth=_nesting["depth"] if _nesting else 0,
            event_channel=event_channel,
        )
        side_effects.append({"team_results": team_payload})
        return output, side_effects

    if tool_name == "Team.delete":
        from server.agent_tools import execute_team_delete

        output = await _submit(loop, executor, lambda ci=tool_input: execute_team_delete(ci))
        return output, side_effects

    if tool_name == "PromoteAgentType":
        from server.agent_tools import execute_promote_agent_type

        output = await _submit(
            loop, executor, lambda ci=tool_input: execute_promote_agent_type(ci, session_id)
        )
        return output, side_effects

    # --- Memory tools ---
    from server.memory.tools import MEMORY_TOOL_NAMES

    if tool_name in MEMORY_TOOL_NAMES:
        from server.executors import EXECUTORS

        _mem_fn = EXECUTORS.get(tool_name)
        if _mem_fn:
            output = await _submit(loop, executor, lambda ci=tool_input: _mem_fn(ci))
        else:
            output = f"Unknown memory tool: {tool_name}"
        return output, side_effects

    # --- Default: skill/executor fallback ---
    from server.skills import execute_tool

    output = await _submit(
        loop,
        executor,
        lambda ci=tool_input: execute_tool(tool_name, ci, transcript, attachments),
    )
    return output, side_effects

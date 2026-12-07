"""Programmatic tool calling (PTC): run one model-written JS program that
orchestrates READ-ONLY tools through a `tools` binding, so a tool-heavy task
runs as ONE turn with every intermediate result kept in the program's
variables instead of the model's context.

The program runs in the same hardened Node harness the workflow runtime uses
(server/workflows/harness), so it inherits vm isolation, the scrubbed env, and
`--disallow-code-generation-from-strings`. Each `tools.<name>(args)` call RPCs
back to the parent, which runs the tool through the real executor pipeline
behind a read-only gate (server/workflows/runtime.WorkflowRun._handle_tool):
a write or approval-requiring tool called from a script is refused, so a script
can never mutate anything or pause for an approval card. Bulky sub-results are
spilled into the run journal while the program keeps the full value.

Why read-only only: an interactive approval card cannot be shown mid-program
without wedging the script, so writes stay OUT of scope by design (call those
directly as normal tools). This is the honest boundary, not a temporary gap.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid

from server.approval.markers import approval_request
from server.executors import register_executor

log = logging.getLogger("whisper-studio")

# Wall-clock ceiling for one script. Generous enough for a real multi-file
# sweep, bounded so a runaway loop still ends.
_SCRIPT_TIMEOUT_S = 180


async def do_run_tool_script(payload: dict) -> tuple[bool, str]:
    """Run a previously-approved tool script and return (ok, output). The
    script's `return` value becomes the output; anything it printed via log()
    is folded in as context lines.

    A script that read outside content returns outside content, in its result
    and in its error text. The script runs here, after the approval gate, so
    the reads are counted around this run and the label goes on what it
    returns (server/security/outside_content.py). Only the reads of this run
    count: the collector follows the run's tasks and threads, not the chat's
    other work."""
    from server.security import outside_content
    from server.tool_surface import mention

    session_id = payload.get("session_id") or ""
    with outside_content.collect_sources() as sources:
        ok, text = await _run(payload)
    label = mention("ToolScript")
    return ok, outside_content.frame_collected(text, label, session_id, sources)


async def _run(payload: dict) -> tuple[bool, str]:
    source = (payload.get("code") or "").strip()
    if not source:
        return False, "code is required"

    from server.workflows.runtime import WorkflowRun

    async def _no_agent(prompt, opts):  # noqa: ARG001
        raise RuntimeError(
            "agent() is unavailable in ToolScript — it orchestrates read-only "
            "tools, not model calls. Use tools.<name>(args), or call Agent "
            "directly as a normal tool."
        )

    # The workflow harness requires a `meta` literal; supply one so the model
    # writes a plain body ending in `return`.
    wrapped = (
        'export const meta = {name:"tool_script",'
        'description:"programmatic read-only tool calling"}\n' + source
    )
    run_id = "toolscript-" + uuid.uuid4().hex[:12]

    from server.workspace import get_workspace_path

    run = WorkflowRun(
        run_id,
        wrapped,
        session_id=(payload.get("session_id") or ""),
        workspace_path=get_workspace_path(),
        agent_runner=_no_agent,
        raw_tool_data=True,
    )
    try:
        outcome = await asyncio.wait_for(run.run(), timeout=_SCRIPT_TIMEOUT_S)
    except TimeoutError:
        try:
            await run.cancel()
        except Exception as e:  # noqa: BLE001 - reported with the timeout
            log.exception("tool script %s could not be stopped after its timeout", run_id)
            return False, (
                f"tool script timed out after {_SCRIPT_TIMEOUT_S}s and could not be stopped: {e}"
            )
        return False, f"tool script timed out after {_SCRIPT_TIMEOUT_S}s"
    except Exception as e:  # noqa: BLE001
        return False, f"tool script failed to run: {e}"

    if outcome.get("status") != "done":
        return False, outcome.get("error") or "tool script did not complete"

    result = outcome.get("result")
    if result is None:
        text = "(script returned nothing — end it with `return <value>`)"
    elif isinstance(result, str):
        text = result
    else:
        text = json.dumps(result, ensure_ascii=False, indent=2, default=str)
    return True, text


@register_executor("ToolScript", read_only=False, concurrent_safe=False)
def _exec_run_tool_script(tool_input, transcript, current_attachments):
    """Emit an approval request. The script runs only after the user approves
    it (or 'Yes, all cli' is set) — the SCRIPT is approved once; its individual
    read-only tool calls are not separately gated."""
    session_id = tool_input.pop("__session_id__", "")
    code = (tool_input.get("code") or "").strip()
    if not code:
        return "Error: code is required."
    payload = json.dumps({"action": "ToolScript", "code": code, "session_id": session_id})
    return approval_request(payload)

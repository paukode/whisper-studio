"""
Streaming tool executor: lifecycle management, batching, and result processing.

Responsibilities:
  - Per-tool state tracking (queued → executing → completed | skipped)
  - Input mutation safety (three-copy pattern)
  - Batch partitioning for concurrent execution
  - Hook lifecycle (PreToolUse / PostToolUse / PostToolUseFailure)
  - Sibling abort on command errors
  - Permission and denial checks
  - Result post-processing (approvals, the size cap, SSE formatting)

This module has NO knowledge of individual tool handlers: that's tool_router.py.
"""

import asyncio
import copy
import json
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import NamedTuple

from server.approval.markers import (
    APPROVAL,
    PREVIEW_IMAGE,
    WORKSPACE_PROMPT,
    AppRequest,
    as_plain_text,
    is_app_request,
)
from server.hooks import run_hooks
from server.preview.start_policy import never_prompts
from server.security import outside_content
from server.security.permissions import BYPASS_KEY, MODE_BYPASS
from server.skills import ModelPrompt
from server.tool_approvals import PAUSE as APPROVAL_PAUSE
from server.tool_approvals import REPLY as APPROVAL_REPLY
from server.tool_approvals import gate_approval
from server.tool_meta import result_meta
from server.tool_router import SIDE_EFFECT_PAUSE, route_tool
from server.utils import ndjson_dumps

# What a paused AskUser's tool_result says until the answer arrives,
# and what the continuation puts there when it brought no answer for it
# (server/chat/resume.resume_messages).
ASK_PAUSE_MARKER = "[ASK_USER_PAUSE] Awaiting answer; will be replaced on continuation."
ASK_UNANSWERED = (
    "[No answer] The user did not answer this question. Ask it again if you still need the answer."
)
# What the row of a call that needed a workspace says while the folder card
# waits: the call never ran. The model's own placeholder for it is replaced
# by the card's answer on the continuation (server/chat/resume.resume_messages).
WS_PROMPT_NOT_RUN = "[Not executed] No workspace was connected, so this call did not run."

log = logging.getLogger("whisper-studio")

# Tools whose errors cascade to subsequent writes
_COMMAND_TOOLS = {"Bash", "Python"}

# Write tools blocked in plan mode. The app's own folder is not the
# workspace: a write or a delete in a memory folder keeps running in plan
# mode with no card (the user's rule, plan_mode_blocks), and Remember runs
# there behind an approval card it raises itself (server/rules_tools.py), so
# it is not listed.
_PLAN_MODE_BLOCKED = {
    "Write.replace",
    "Write.create",
    "Edit",
    "DeleteFile",
    "Bash",
    "Worktree.merge",
}


def plan_mode_blocks(tool_name: str, tool_input) -> bool:
    """Whether plan mode refuses this call. A shell command is the one
    listed tool with a use in planning: git and the other reads go through
    it. A command the read-only classifier passes runs (under the read-only
    OS profile of a read-only scope, server/sandbox.py); any other command
    is refused like the write tools."""
    if tool_name not in _PLAN_MODE_BLOCKED:
        return False
    if tool_name != "Bash":
        return not _in_memory_folder(tool_input)
    from server.workspace.read_only import _is_read_only_command

    command = (tool_input or {}).get("command") if isinstance(tool_input, dict) else None
    return not (isinstance(command, str) and _is_read_only_command(command.strip()))


def _in_memory_folder(tool_input) -> bool:
    """Whether a file tool call names a path in a memory folder of the turn
    (server/memory/memdir.py): the one place a file tool writes in plan
    mode."""
    import os

    raw = (tool_input or {}).get("path") if isinstance(tool_input, dict) else None
    if not isinstance(raw, str) or not os.path.isabs(os.path.expanduser(raw.strip())):
        return False
    from server.memory.memdir import in_turn_memory

    return in_turn_memory(os.path.expanduser(raw.strip()))


# Max denials before auto-blocking
MAX_AUTO_DENIALS = 2

# What a tool result opens with when the call did not do its job: the gate's
# own markers (a tool exception, a denial, a sibling skipped after a failed
# command, a tool outside an agent's scope, plan mode, a hook, the loop
# guard, a call canceled by another call's pause, a payload the gate could
# not read) and an executor's own error line. One list for the loop guard's
# repeated-failure count and the skill_result frame's is_error flag.
_ERROR_PREFIXES = (
    "[Tool Error]",
    "[Error]",
    "Error:",
    "Error ",
    "error:",
    "[Denied",
    "[Skipped]",
    "[Refused]",
    "[Plan Mode]",
    "[Hook denied]",
    "[Loop guard]",
    "[Not executed]",
)
# A finished Bash run returns what the command printed, and that can
# open with any word: a git hook's "Error opening log file" on a commit that
# succeeded. Its executor and the gate say a run failed with "Error:" or a
# bracketed marker in front, or with the exit code at the end, never with the
# bare "Error " or "error:" an executor's own line uses elsewhere.
_RUN_ERROR_PREFIXES = tuple(p for p in _ERROR_PREFIXES if p not in ("Error ", "error:"))
# Where a command tool writes its own exit status, one fixed place each, so a
# file, a diff or a log that merely mentions an exit code is never read as
# one. Bash (server/workspace/executors.py run_workspace_command)
# ends a finished run that failed with "(exit code N)" or "(exit code N:
# meaning)" on a line of its own, followed at most by its one-line notes on
# that run: a "[sandbox]" hint, the "[cwd]" folder it ran in, the "[Left
# running]" paragraph. A run that exited 0 says nothing.
_RUN_EXIT_RE = re.compile(
    r"\n\(exit code (-?\d+)(?::[^\n]*)?\)(?:\n\[(?:sandbox|cwd|Left running)\][^\n]*)*\Z"
)
# A Bash that never finished in the foreground has no exit status:
# a background start or handoff, no workspace (or one the user let go of),
# no command.
_RUN_UNFINISHED = ("[Background Task Started]", "No workspace connected", "No command provided")
# AwsCli (server/executors/code.py do_aws_cli) opens a failure with its exit
# status, after the gate's "Error: " when the gate ran it inline.
_AWS_EXIT_RE = re.compile(r"(?:Error: )?\(exit code (-?\d+)\)")
# What the gate appends after a tool returned: a PostToolUse hook's context
# (_append_hook_context), and the loop guard's note before it.
_HOOK_NOTE = "\n\n[Hook] "
_LOOP_NOTE_RE = re.compile(r"\n\n\[Loop guard note: [^\n]*\]\Z")


def _surface_mention(tool_id: str) -> str:
    """How a refusal names the tool to the model (server/tool_surface.py)."""
    from server.tool_surface import mention

    return mention(tool_id)


class ToolOutcome(NamedTuple):
    is_error: bool
    exit_code: int | None


def _executor_text(text: str) -> str:
    """``text`` without the notes the gate appended after the tool returned,
    so an exit status at the end of the executor's own text is found."""
    hook = text.rfind(_HOOK_NOTE)
    if hook != -1:
        text = text[:hook]
    note = _LOOP_NOTE_RE.search(text)
    return text[: note.start()] if note else text


def tool_outcome(tool_name: str, output) -> ToolOutcome:
    """Whether a tool result reports a failure, and the exit code it carries.

    Read on the FULL output, never a preview. ``is_error`` is true when the
    output opens with one of the gate's error markers or reports a non-zero
    exit code. Only a command tool reports an exit code, read where its
    executor writes it and nowhere else: Bash's last line (0 when
    a finished run has none and no error marker, since its executor only
    says so on failure; None when it never finished in the foreground) and
    AwsCli's first line on a failure. Every other tool's code is None, and
    its content never makes it an error. The loop guard and the skill_result
    frame share this one rule."""
    text = outside_content.unframe(output if isinstance(output, str) else str(output))
    markers = _RUN_ERROR_PREFIXES if tool_name == "Bash" else _ERROR_PREFIXES
    prefixed = text.startswith(markers)
    exit_code: int | None = None
    if tool_name == "Bash":
        found = _RUN_EXIT_RE.search(_executor_text(text))
        if found:
            exit_code = int(found.group(1))
        elif not prefixed and not text.startswith(_RUN_UNFINISHED):
            exit_code = 0
    elif tool_name == "AwsCli":
        found = _AWS_EXIT_RE.match(text)
        if found:
            exit_code = int(found.group(1))
    return ToolOutcome(prefixed or bool(exit_code), exit_code)


# How much of a tool result the chat shows and the session row saves. The
# whole text the model received is kept for the export when this cuts it
# (server/infrastructure/tool_results.py).
PREVIEW_CHARS = 2000


def _preview(state: "ToolState", text: str, session_id: str) -> str:
    """The preview of ``text`` for the chat; a cut text is kept whole for the
    session's export."""
    if len(text) <= PREVIEW_CHARS:
        return text
    from server.infrastructure import tool_results

    tool_results.record(session_id, state.tool_id, text)
    return text[:PREVIEW_CHARS] + "..."


def _result_frame(
    state: "ToolState", output: str, preview: str, *, sent: str | None = None, **extra
) -> str:
    """The skill_result frame: the preview the UI shows, the id that pairs it
    with its skill frame, the outcome read from the FULL output, and the meta
    (server/tool_meta.py). ``sent`` is the text the model receives when the
    output was over its cap and was saved to a file
    (server/chat/result_store.py); None means it received ``output``."""
    outcome = tool_outcome(state.tool_name, output)
    sent_output = output if sent is None else sent
    return ndjson_dumps(
        {
            "skill_result": state.tool_name,
            "output": outside_content.unframe(preview),
            "tool_use_id": state.tool_id,
            "is_error": outcome.is_error,
            "exit_code": outcome.exit_code,
            "meta": result_meta(state, output, sent_output, is_error=outcome.is_error),
            **extra,
        }
    )


def _reply(state: "ToolState", text: str, tool_results: list, sse_events: list) -> None:
    """Answer ``state`` with ``text`` as is (no cap, it is the gate's own
    line): the tool_result the model reads and the skill_result frame its row
    shows, so no call is left looking as if it ran."""
    sse_events.append(_result_frame(state, text, text))
    tool_results.append({"type": "tool_result", "tool_use_id": state.tool_id, "content": text})


def _append_hook_context(state: "ToolState", outcome) -> None:
    """Fold a PostToolUse[Failure] hook's additionalContext into the tool result
    so the model actually reads it next turn."""
    if not outcome.contexts:
        return
    note = "\n".join(f"[Hook] {c}" for c in outcome.contexts)
    state.output = f"{state.output}\n\n{note}" if state.output else note


# ---------------------------------------------------------------------------
# ToolState: per-tool tracking
# ---------------------------------------------------------------------------


@dataclass
class ToolState:
    """Tracks the lifecycle of a single tool execution.

    Status transitions:
      queued → executing → completed → yielded
                        → skipped (pre-execution checks failed)
    The 'yielded' status is set after the result has been emitted
    to the SSE stream, closing the full lifecycle.
    """

    tool_use: dict  # Original tool_use block from Bedrock
    status: str = "queued"  # queued | executing | completed | skipped | yielded
    output: str = ""
    side_effects: list[dict] = field(default_factory=list)
    # The connected workspace when the tool returned an approval sentinel:
    # the root its workspace-relative payload was resolved against. The gate
    # stamps it on the card (process_tool_results), so a workspace switch
    # before the gate runs cannot pair the payload with the new root.
    ws_root: str | None = None
    ws_root_taken: bool = False
    # How long route_tool took (skill_result meta.duration_ms); None for a
    # call that never ran.
    duration_ms: int | None = None
    # The diff stats of a write this gate ran inline (ApprovalOutcome.stats),
    # for the same meta; None for every other call.
    stats: dict | None = None
    # The kind of the result, read once when route_tool returns: True for a
    # model prompt (server.skills.ModelPrompt), which the size cap never cuts.
    model_prompt: bool = False

    @property
    def tool_id(self) -> str:
        return self.tool_use["id"]

    @property
    def tool_name(self) -> str:
        return self.tool_use["name"]


# ---------------------------------------------------------------------------
# Batch partitioning
# ---------------------------------------------------------------------------


def partition_batches(
    tool_uses: list[dict],
    is_concurrent_safe: callable,
) -> list[list[dict]]:
    """Split tool_uses into consecutive batches for execution.

    Consecutive concurrent-safe tools form a single parallel batch.
    Each non-safe tool becomes its own batch (executed serially).

    Example:
        [read, read, write, read, write] → [[read, read], [write], [read], [write]]
    """
    if not tool_uses:
        return []

    batches: list[list[dict]] = []
    current_batch: list[dict] = []
    current_is_safe = None

    for tu in tool_uses:
        safe = is_concurrent_safe(tu["name"])
        if safe and current_is_safe is True:
            # Continue the parallel batch
            current_batch.append(tu)
        else:
            # Flush previous batch and start a new one
            if current_batch:
                batches.append(current_batch)
            current_batch = [tu]
            current_is_safe = safe

    if current_batch:
        batches.append(current_batch)

    return batches


# ---------------------------------------------------------------------------
# Tool execution with lifecycle
# ---------------------------------------------------------------------------


def _guard_record(scope, tool_name, tool_input, output, *, annotate):
    """Record a tool's real result in the loop guard, returning the text to show.
    An empty scope records nothing; the direct and inline-approved paths share it."""
    if not scope:
        return output
    from server.chat import loop_guard

    return loop_guard.record_result(
        scope,
        tool_name,
        tool_input,
        output,
        is_error=tool_outcome(tool_name, output).is_error,
        annotate=annotate,
    )


async def execute_tool_batch(
    tool_uses: list[dict],
    *,
    is_concurrent_safe: callable,
    loop: asyncio.AbstractEventLoop,
    executor: ThreadPoolExecutor,
    transcript: str,
    attachments: dict | None,
    session_id: str,
    session_denials: dict,
    model_id: str,
    plan_mode: bool,
    tool_schemas: dict,
    mode: str = "default",
    # The model the agents these tools start run on, when it is not model_id
    # (TurnContext.agent_model_id).
    agent_model_id: str | None = None,
    effort_label: str | None = None,
    ultracode: bool = False,
    unattended: bool = False,
    guard_scope: str = "",
    event_channel: str | None = None,
    workspace_latch=None,
    tool_scope=None,
) -> list[ToolState]:
    """Execute a batch of tool_use blocks with full lifecycle management.

    ``tool_scope`` (server.agents.tool_access.ToolScope) is what an agent run
    may execute. A call to any name outside ``tool_scope.permitted`` is
    refused with a synthetic result before hooks, approvals or the router see
    it, whatever name the model emitted: the tools array only decides what
    the model is shown, and agents approve their own writes. A dispatcher
    call is judged by the tool it names, never by the dispatcher's own name.
    None (every non-agent turn) leaves calls unscoped.

    ``workspace_latch`` (server.workspace.state.WorkspaceLatch) is the
    workspace the turn was assembled against. Every call in the batch runs
    under it: if the user disconnected that workspace, or switched away from
    it, since the turn began, workspace tools see no workspace and are refused
    at execution with the reason (the tool catalog itself never changes).
    None runs the batch unlatched.

    ``guard_scope`` keys the per-turn loop guard (server.chat.loop_guard): a
    call that repeats identical arguments after identical results, repeats a
    failing call unchanged, cycles, or exceeds a per-turn cap is refused with
    a synthetic result instead of dispatched. Empty (the default, and every
    direct test caller) disables the guard.

    ``unattended`` marks every dispatched call as originating from a turn with
    no human present (subagents today). It stamps ``__agent__`` onto the call
    input, so high-blast-radius executors (GitHub mutations via
    ``refuse_if_agent``, MCP's elicitation callback) keep refusing to act or
    answer on a human's behalf.

    Returns ToolState objects in the same order as the input tool_uses.
    """
    from server.tool_inputs import ToolInputError, validate_call_ids, validate_tool_input

    # Preflight the argument round before any hooks, router or approvals.
    # Schemas are the issued round's snapshot, never rebuilt here.
    validate_call_ids(tool_uses)
    # A dispatcher call (server/tool_dispatch.py) becomes the call it stands
    # for here, before every other step: the scope, the hooks, plan mode, the
    # approvals, the loop guard, the batching and the result frame below all
    # see the real tool name and input, as for a direct call.
    from server.tool_dispatch import resolve_calls, schema_hint, with_job_schemas
    from server.tool_surface import in_scope

    tool_uses, undispatched, dispatched = resolve_calls(tool_uses, tool_schemas)
    # From here on a call has its id (server/tool_surface.py), so a job of a
    # merged tool is checked against the schema of that job.
    tool_schemas = with_job_schemas(tool_schemas)
    states = [ToolState(tool_use=tu) for tu in tool_uses]
    state_by_id = {s.tool_id: s for s in states}
    # A call whose arguments fail the check never runs; the other calls of the
    # round do. Refusing the whole round made the model send every call again:
    # a run resent a large file because another call's argument had the wrong
    # type.
    invalid: dict[str, str] = {}
    for state in states:
        if state.tool_id in undispatched:
            continue  # refused below: it names no tool to check arguments for
        if tool_scope is not None and not in_scope(state.tool_name, tool_scope.permitted):
            continue  # the scope refusal below needs no argument processing
        try:
            validate_tool_input(state.tool_name, state.tool_use.get("input"), tool_schemas)
        except ToolInputError as exc:
            invalid[state.tool_id] = str(exc)
            if state.tool_id in dispatched:
                # The model has this schema only from a ToolSearch result.
                invalid[state.tool_id] += " " + schema_hint(state.tool_name, tool_schemas)

    # Shared abort flag, set when a command tool fails.
    command_error: str | None = None

    async def _run_one(state: ToolState) -> None:
        """Execute a single tool with lifecycle guards. Mutates state in place."""
        nonlocal command_error
        tool_name = state.tool_name
        state.status = "executing"

        # A dispatcher call that named no tool of this session.
        if state.tool_id in undispatched:
            state.status = "skipped"
            state.output = f"[Refused] This call did not run. {undispatched[state.tool_id]}"
            if tool_scope is not None:
                tool_scope.refused()
            return

        # Agent tool scope: a name outside the run's entitlement never runs.
        if tool_scope is not None and not in_scope(tool_name, tool_scope.permitted):
            state.status = "skipped"
            state.output = (
                f"[Refused] {_surface_mention(tool_name)} is not one of this agent's tools, so it did "
                "not run. Continue with the tools you have."
            )
            log.info("agent tool scope refused %s", tool_name)
            tool_scope.refused()
            return

        if state.tool_id in invalid:
            state.status = "skipped"
            state.output = (
                f"[Refused] This call did not run. {invalid[state.tool_id]} "
                "Correct its arguments and send this call again; the other calls "
                "of the round were not affected."
            )
            return

        # Three copies: original history, observable hook input, dispatch input.
        # Server-owned context is stamped only after hook rewrite validation.
        hook_input = copy.deepcopy(state.tool_use["input"])
        call_input = copy.deepcopy(state.tool_use["input"])

        # Sibling abort: skip writes if a command tool failed
        if command_error and not is_concurrent_safe(tool_name):
            state.status = "skipped"
            state.output = f"[Skipped] Prior command failed: {command_error}"
            return

        # Plan mode block: emit SSE so frontend can offer the upgrade dialog
        if plan_mode and plan_mode_blocks(tool_name, state.tool_use.get("input")):
            state.status = "skipped"
            state.output = (
                f"[Plan Mode] {_surface_mention(tool_name)} is blocked while plan mode is "
                "active (a shell command runs only when it is read-only). Design the "
                "plan and call Plan instead; the user exits plan mode to apply it."
            )
            state.side_effects = [
                {
                    "plan_blocked": {
                        "tool_name": tool_name,
                        "tool_input": {
                            k: v
                            for k, v in state.tool_use.get("input", {}).items()
                            if k != "__session_id__"
                        },
                        "message": f"Plan mode is active. '{tool_name}' was blocked.",
                    }
                }
            ]
            return

        # Denial tracking (bypassPermissions is "no prompts, no blocks"; a stale
        # denial count from an earlier mode must not hold under it). The count
        # is of refused cards, so a call that starts with no card at all (an
        # approved launch.json preview with no floor or asking rule) is not
        # held back by it; one that would still show a card is. Its real
        # decision is still made in process_tool_results.
        if mode != MODE_BYPASS and not never_prompts(tool_name, state.tool_use.get("input") or {}):
            denials = session_denials.get(tool_name, 0)
            if denials >= MAX_AUTO_DENIALS:
                state.status = "skipped"
                state.output = f"[Denied] '{tool_name}' has been denied {denials} times. Re-enable in permissions settings to use again."
                return

        # --- Loop guard: identical repeats, repeated failures, cycles, caps ---
        if guard_scope:
            from server.chat import loop_guard

            _guard = loop_guard.before_call(guard_scope, tool_name, hook_input)
            if not _guard.allow:
                state.status = "skipped"
                state.output = _guard.message
                log.info("loop guard refused %s (%s)", tool_name, _guard.reason)
                if tool_scope is not None:
                    tool_scope.refused()
                return

        # --- Hook: PreToolUse (in-process plugins + shell hooks; can block/rewrite) ---
        pre = await run_hooks(
            "PreToolUse",
            {
                "event": "PreToolUse",
                "tool_name": tool_name,
                "tool_input": hook_input,
                "session_id": session_id,
                "model_id": model_id,
            },
            tool_name=tool_name,
        )
        if pre.blocked:
            state.status = "skipped"
            state.output = f"[Hook denied] {pre.reason}"
            # Plugin security denials carry findings → existing security_blocked UI.
            # Plain shell/project denials get the generic hook_blocked frame.
            if pre.findings is not None:
                state.side_effects.append(
                    {"security_blocked": {"reason": pre.reason, "findings": pre.findings}}
                )
            else:
                state.side_effects.append(
                    {"hook_blocked": {"tool_name": tool_name, "reason": pre.reason}}
                )
            return
        # A hook may rewrite arguments, never the server's authorization stamps.
        if pre.updated_input is not None:
            try:
                validate_tool_input(tool_name, pre.updated_input, tool_schemas)
            except ToolInputError as exc:
                state.status = "skipped"
                state.output = f"[Refused] Hook-rewritten input was not dispatched. {exc}"
                return
            call_input = copy.deepcopy(pre.updated_input)
        call_input["__session_id__"] = session_id
        call_input.pop("__agent__", None)
        if unattended:
            call_input["__agent__"] = True
        from server.security.secret_reads import SECRET_READS_KEY

        # Only the approval hub turns the credential stamp on (a person's yes).
        call_input[SECRET_READS_KEY] = False
        call_input[BYPASS_KEY] = mode == MODE_BYPASS

        # --- Dispatch ---
        if tool_scope is not None:
            tool_scope.ran()
        # An agent this call starts inherits the turn's plan mode (run_agent
        # makes it read-only); a read-only scope already on stays on. Reset
        # after, so the flag never outlives the call.
        from server.agents.tool_access import WAITS_ON_AGENTS, read_only_scope

        _ro_token = read_only_scope.set(plan_mode or read_only_scope.get())
        # An agent waiting on agents it started is not using its own time:
        # each of them has its own limits (ToolScope.waited).
        # A Job.wait on a shell command is the agent's own work
        # (server/tasks/wait.py::waits_on_agents).
        _waits = tool_scope is not None and tool_name in WAITS_ON_AGENTS
        if _waits and tool_name in ("Job.wait", "Workflow.wait"):
            from server.tasks.wait import waits_on_agents

            _waits = waits_on_agents(tool_name, call_input)
        # A skill called by its own name that runs in an agent.
        from server.skill_invoke import runs_in_agent

        _forked = runs_in_agent(tool_name)
        if tool_scope is not None and not _waits:
            _waits = _forked
        _started = time.monotonic()
        if _waits:
            tool_scope.begin_wait()
        # An agent's report that used outside content is outside content too
        # (server/security/outside_content.py). A tool script labels its own.
        _reads = outside_content.reads(session_id)
        try:
            try:
                output, side_effects = await route_tool(
                    tool_name,
                    call_input,
                    loop=loop,
                    executor=executor,
                    transcript=transcript,
                    attachments=attachments,
                    session_id=session_id,
                    model_id=model_id if agent_model_id is None else agent_model_id,
                    tool_use_id=state.tool_id,
                    effort_label=effort_label,
                    ultracode=ultracode,
                    event_channel=event_channel,
                    tool_scope=tool_scope,
                )
            finally:
                # Measured around the dispatch alone: the hooks and the gate
                # are not the tool's time. Kept on a failure too.
                _elapsed = time.monotonic() - _started
                state.duration_ms = int(_elapsed * 1000)
                if _waits:
                    tool_scope.waited(_elapsed)
            # Text from outside the app (an MCP server's reply, a file, a
            # saved tool result) that starts with an app marker stays text: only
            # an AppRequest the app made is a request (server/approval/markers.py).
            state.model_prompt = isinstance(output, ModelPrompt)
            output = as_plain_text(_explain_lost_workspace(output))
            _nested = _forked or outside_content.runs_nested(tool_name)
            if _nested and not isinstance(output, AppRequest):
                output = outside_content.frame_nested(output, tool_name, session_id, _reads)
            if is_app_request(output, APPROVAL):
                from server.workspace.state import connected_root

                state.ws_root = connected_root()
                state.ws_root_taken = True
            state.output = output
            state.side_effects = side_effects
            state.status = "completed"

            # An app request (approval card, folder picker, screenshot) is not the
            # call's result yet; the guard records one only once it resolves to a
            # real result (gate_approval's inline run), so a loop is still caught.
            request = isinstance(state.output, AppRequest)
            if not request:
                state.output = _guard_record(
                    guard_scope, tool_name, hook_input, state.output, annotate=True
                )

            # Hook: PostToolUse: additionalContext is fed back to the model by
            # appending it to the tool result the model reads next turn.
            post = await run_hooks(
                "PostToolUse",
                {
                    "event": "PostToolUse",
                    "tool_name": tool_name,
                    "tool_input": hook_input,
                    "tool_output": str(output)[:2000],
                    "session_id": session_id,
                    "model_id": model_id,
                },
                tool_name=tool_name,
                allow_rewrite=False,
            )
            if not request:
                _append_hook_context(state, post)

        except Exception as e:
            log.error("Tool execution error (%s): %s", tool_name, e, exc_info=True)
            state.output = f"[Tool Error] {e}"
            state.status = "completed"
            _guard_record(guard_scope, tool_name, hook_input, state.output, annotate=False)

            fail = await run_hooks(
                "PostToolUseFailure",
                {
                    "event": "PostToolUseFailure",
                    "tool_name": tool_name,
                    "tool_input": hook_input,
                    "tool_output": str(e),
                    "session_id": session_id,
                    "model_id": model_id,
                },
                tool_name=tool_name,
                allow_rewrite=False,
            )
            _append_hook_context(state, fail)

            # Command errors cascade to subsequent writes
            if tool_name in _COMMAND_TOOLS:
                command_error = f"{tool_name}: {e}"
        finally:
            read_only_scope.reset(_ro_token)

    # --- Execute batches ---
    from server.workspace.state import reset_turn_latch, set_turn_latch

    latch_token = set_turn_latch(workspace_latch)
    try:
        batches = partition_batches(tool_uses, is_concurrent_safe)
        for batch in batches:
            batch_states = [state_by_id[tu["id"]] for tu in batch]
            if len(batch_states) == 1:
                await _run_one(batch_states[0])
            else:
                await asyncio.gather(*[_run_one(s) for s in batch_states])
    finally:
        reset_turn_latch(latch_token)

    return states


def _explain_lost_workspace(output):
    """Give a bare "No workspace connected" the full reason when the turn's
    workspace was disconnected mid-turn, so the model stops retrying and tells
    the user instead. Executors keep their one-line refusal; the gate adds
    the why, the same way it adds plan-mode and loop-guard reasons."""
    if not isinstance(output, str) or not output.startswith(
        ("No workspace connected", "Error: No workspace connected")
    ):
        return output
    from server.workspace.state import workspace_lost_message

    return workspace_lost_message() or output


# ---------------------------------------------------------------------------
# Result post-processing
# ---------------------------------------------------------------------------


async def process_tool_results(
    states: list[ToolState],
    *,
    session_approvals: dict | None = None,
    config: dict | None = None,
    model_id: str = "",
    recent_messages: list[dict] | None = None,
    mode: str = "default",
    session_id: str = "",
    cost_session_id: str = "",
    unattended: bool = False,
    workspace_latch=None,
    ask_person=None,
    slot_token: float | None = None,
    card_calls: dict[str, str] | None = None,
) -> tuple[list[dict], list[str], bool, bool]:
    """Post-process completed tool states into Bedrock messages and SSE events.

    Args:
        states: Completed ToolState objects in request order.
        session_approvals: Category-level pre-approvals from frontend (e.g. {"write": "allow"}).
        session_id: Keys the auto-mode circuit breaker (server.security.permissions).
            Empty is treated as "no breaker tracking" (matches existing test callers
            that don't pass one). A turn scope (TurnContext.turn_scope_id), which
            is not the chat session for a scoped headless turn.
        cost_session_id: The chat session the classifier and explainer calls
            are billed to in the cost log, the one the turn's own rounds are
            logged under, so they count toward its budget and readout.
        unattended: True for a turn with no human present (subagents). Every
            pause-inducing outcome resolves to a refusal instead of a pause:
            [WS_APPROVAL] executes immediately (agent=True, unconditional:
            no category gate, no classifier), [WS_WORKSPACE_PROMPT] and any
            AskUser-style pause (SIDE_EFFECT_PAUSE) become a plain
            error tool_result. has_pending_approval/has_user_question stay
            False in this mode by construction: there is nothing to resume,
            since no continuation turn from a human is coming.

        ask_person: For a background agent a chat started, where a person
            decides its gated calls (server/approval/agent_asks.py); None
            for every other turn.

        workspace_latch: The turn's server.workspace.state.WorkspaceLatch, the
            same one execute_tool_batch ran the batch under. Everything here
            runs under it too: a pre-approved or unattended action executes
            in this call, and a workspace-bound one whose workspace the user
            let go of is refused with the reason instead of acting on the
            folder connected now (approval.spec.turn_workspace_refusal).

    Returns:
        (tool_results, sse_events, has_pending_approval, has_user_question)
        - tool_results: List of tool_result dicts for Bedrock messages
        - sse_events: List of SSE event strings (already ndjson-encoded)
        - has_pending_approval: True if any tool needs user approval before the LLM continues
        - has_user_question: True if any tool triggered a pause
    """
    from server.workspace.state import reset_turn_latch, set_turn_latch

    latch_token = set_turn_latch(workspace_latch)
    try:
        return await _process_tool_results(
            states,
            session_approvals=session_approvals,
            config=config,
            model_id=model_id,
            recent_messages=recent_messages,
            mode=mode,
            session_id=session_id,
            cost_session_id=cost_session_id,
            unattended=unattended,
            ask_person=ask_person,
            slot_token=slot_token,
            card_calls=card_calls if card_calls is not None else {},
        )
    finally:
        reset_turn_latch(latch_token)


async def _process_tool_results(
    states: list[ToolState],
    *,
    session_approvals: dict | None,
    config: dict | None,
    model_id: str,
    recent_messages: list[dict] | None,
    mode: str,
    session_id: str,
    cost_session_id: str,
    unattended: bool,
    ask_person=None,
    slot_token: float | None = None,
    card_calls: dict[str, str],
) -> tuple[list[dict], list[str], bool, bool]:
    """process_tool_results' body, run under the turn's workspace latch."""
    from server.chat import result_store
    from server.chat.engine.pause import present_card

    # The chat session owns the files of results saved for their size.
    store_session = cost_session_id or session_id
    # Where each call's skill_result frame sits, with the output it was read
    # from: a result the round cap saves at the end gets its frame again.
    frames: dict[str, tuple[int, ToolState, str]] = {}
    if session_approvals is None:
        session_approvals = {}

    if session_approvals:
        from server.security.permissions import decided_by

        log.info("process_tool_results: %s", decided_by(mode, session_approvals))

    tool_results: list[dict] = []
    sse_events: list[str] = []
    has_pending_approval = False
    has_user_question = False
    # The call the turn paused on for a card, and the folder card's frame:
    # it goes out last, after every row's result, since the client commits
    # the rows above the card when it arrives.
    paused_id: str | None = None
    prompt_frame: str | None = None

    for state in states:
        # Flush side effects as SSE events
        _pause_signaled = False
        for effect in state.side_effects:
            if SIDE_EFFECT_PAUSE in effect:
                _pause_signaled = True
                if not unattended:
                    has_user_question = True
                continue
            if "user_question" in effect and not unattended:
                question = present_card(card_calls, state.tool_id, effect["user_question"])
                effect = {"user_question": question}
            sse_events.append(ndjson_dumps(effect))

        tool_output = state.output
        model_note = ""

        # Unattended (agent) turns: a tool that signaled SIDE_EFFECT_PAUSE
        # (AskUser, or any future pause-inducing tool) has no human
        # to actually answer it. Replace its "[PAUSE] ..." placeholder output
        # with a refusal so the model can adapt and keep working instead of
        # stalling forever waiting for a reply that will never arrive.
        if unattended and _pause_signaled:
            tool_output = (
                "Error: cannot ask the user a question unattended. Make your "
                "best judgment, state your assumption, and continue."
            )

        # Workspace-prompt detection: a write-type tool fired without a
        # workspace to resolve its relative path against. Show a folder
        # picker to the user; stream resumes on continuation turn.
        if is_app_request(tool_output, WORKSPACE_PROMPT):
            if unattended:
                # No human to show a folder picker to: refuse and keep going.
                _reply(
                    state,
                    "Error: no workspace connected and cannot prompt "
                    "the user unattended. Open a workspace first, or "
                    "ask the parent to.",
                    tool_results,
                    sse_events,
                )
                continue
            prompt_data = tool_output[len(WORKSPACE_PROMPT) :]
            try:
                prompt_parsed = json.loads(prompt_data)
            except json.JSONDecodeError as e:
                log.error("Malformed [WS_WORKSPACE_PROMPT] payload: %s", e)
                _reply(
                    state,
                    f"[Error] Malformed workspace-prompt payload: {e}",
                    tool_results,
                    sse_events,
                )
                continue
            prompt_parsed = present_card(card_calls, state.tool_id, prompt_parsed)
            sse_events.append(_result_frame(state, WS_PROMPT_NOT_RUN, WS_PROMPT_NOT_RUN))
            prompt_frame = ndjson_dumps({"ws_workspace_prompt": prompt_parsed})
            has_pending_approval = True
            paused_id = state.tool_id
            break

        # Workspace approval detection. Tools signal "needs approval" by
        # returning an AppRequest: the [WS_APPROVAL] marker and a JSON payload
        # (server/approval/markers.py approval_request);
        # server/tool_approvals.py refuses it, runs it inline, denies it, or
        # emits the approval card the turn pauses on.
        if is_app_request(tool_output, APPROVAL):
            step = await gate_approval(
                state,
                tool_output,
                sse_events,
                session_approvals=session_approvals,
                config=config,
                model_id=model_id,
                recent_messages=recent_messages,
                mode=mode,
                session_id=session_id,
                cost_session_id=cost_session_id,
                unattended=unattended,
                ask_person=ask_person,
                slot_token=slot_token,
            )
            if step.kind == APPROVAL_PAUSE:
                if step.card_id:
                    card_calls[step.card_id] = state.tool_id
                has_pending_approval = True
                # Its row waits for the card's answer (the client patches it).
                paused_id = state.tool_id
                break  # Do not execute sibling tools in this batch.
            if step.kind == APPROVAL_REPLY:
                _reply(state, step.text, tool_results, sse_events)
                continue
            # An inline run's result or a refusal: processed like any output.
            tool_output = step.text
            model_note = step.model_note
            # Record the resolved result; the guard skipped it as a request.
            _input = (getattr(state, "tool_use", None) or {}).get("input")
            _guard_record(session_id, state.tool_name, _input, tool_output, annotate=False)

        # A result with pictures: a Browser call whose steps took screenshots
        # (server/preview/batch.py) is texts and images in step order. The
        # tool_result is then a list of content blocks, so the model sees the
        # pixels, the shape user-uploaded pictures have
        # (server/chat/routes.py). The texts get the size cap together; a
        # picture is never saved to a file in its place.
        if is_app_request(tool_output, PREVIEW_IMAGE):
            try:
                parts = json.loads(tool_output[len(PREVIEW_IMAGE) :])["parts"]
            except (json.JSONDecodeError, KeyError, TypeError) as e:
                log.error("Malformed [WS_PREVIEW_IMAGE] payload: %s", e)
                _reply(
                    state,
                    f"[Error] Malformed preview-image payload: {e}",
                    tool_results,
                    sse_events,
                )
                continue
            texts = [p.get("text", "") for p in parts if p.get("type") == "text"]
            images = [
                {
                    "media_type": p.get("media_type", "image/jpeg"),
                    "data": p.get("data", ""),
                    "caption": p.get("caption", "Screenshot"),
                }
                for p in parts
                if p.get("type") == "image"
            ]
            full_text = "\n\n".join(texts)
            sent_text = result_store.cap_call(store_session, state, full_text)
            if sent_text == full_text:
                # In step order: each picture after the text of its step.
                blocks = [
                    {"type": "text", "text": p.get("text", "")}
                    if p.get("type") == "text"
                    else {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": p.get("media_type", "image/jpeg"),
                            "data": p.get("data", ""),
                        },
                    }
                    for p in parts
                ]
            else:
                blocks = [{"type": "text", "text": sent_text}] + [
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": i["media_type"],
                            "data": i["data"],
                        },
                    }
                    for i in images
                ]
            sse_events.append(
                _result_frame(
                    state,
                    full_text,
                    _preview(state, sent_text, store_session),
                    sent=sent_text,
                    # Frontend-only field: the row shows these pictures;
                    # other skill_result readers ignore it.
                    preview_images=images,
                )
            )
            tool_results.append(
                {"type": "tool_result", "tool_use_id": state.tool_id, "content": blocks}
            )
            state.status = "yielded"
            continue

        # The size of the result is decided here, once: over its cap it is
        # saved to a file and the model receives the size, the path and a
        # preview (server/chat/result_store.py, which also exempts the file
        # read tool, and a model prompt by the kind of the result).
        if not isinstance(tool_output, str):
            tool_output = str(tool_output)
        full_output = tool_output
        tool_output = result_store.cap_call(store_session, state, tool_output)

        # Emit result preview as SSE; the outcome is read from the full
        # output, before the cap, and the meta sees both texts.
        preview = _preview(state, tool_output, store_session)
        # A write's formatter note is the model's alone: after the cap and
        # the preview, so the row shows the write like any other.
        if model_note:
            tool_output = f"{tool_output}\n\n{model_note}"
        frames[state.tool_id] = (len(sse_events), state, full_output)
        sse_events.append(_result_frame(state, full_output, preview, sent=tool_output))

        tool_results.append(
            {
                "type": "tool_result",
                "tool_use_id": state.tool_id,
                "content": tool_output,
            }
        )

        # Mark as yielded: result has been emitted to the stream
        state.status = "yielded"

    # Bedrock requires a tool_result for every tool_use in the preceding
    # assistant message. When we break early on pending approval OR when
    # AskUser pauses the stream, any remaining states must still
    # get a placeholder result so the next request's messages array stays
    # well-formed. The placeholder is later overwritten with the real
    # answer / approval outcome on the continuation turn.
    if has_pending_approval:
        emitted_ids = {r["tool_use_id"] for r in tool_results}
        not_executed_msg = (
            "[Not executed] A prior tool call in this turn is "
            "awaiting user approval. This tool call was canceled; "
            "re-issue it after the prior approval resolves."
        )
        for state in states:
            if state.tool_id in emitted_ids:
                continue
            out = state.output if isinstance(state.output, str) else str(state.output)
            # The tool that TRIGGERED the pause carries an internal approval
            # sentinel as its output and hasn't truly run: its real result
            # arrives on the continuation turn once the user approves. Keep the
            # not-executed placeholder for it.
            awaiting_approval = is_app_request(out, APPROVAL) or is_app_request(
                out, WORKSPACE_PROMPT
            )
            if state.status == "completed" and not awaiting_approval:
                # This sibling already executed with a real result before the
                # pause. Preserve its actual output so the model doesn't
                # re-issue work that already happened. (The resume path only
                # overwrites the approved tool's id, so a "[Not executed]"
                # placeholder here would never be corrected and would prompt a
                # duplicate call.)
                content = result_store.cap_call(store_session, state, out)
                preview = _preview(state, content, store_session)
                frames[state.tool_id] = (len(sse_events), state, out)
                sse_events.append(_result_frame(state, out, preview, sent=content))
                tool_results.append(
                    {
                        "type": "tool_result",
                        "tool_use_id": state.tool_id,
                        "content": content,
                    }
                )
            elif state.status == "skipped":
                # Refused before it ran (hook, plan mode, loop guard, scope):
                # its own refusal and frames, never "re-issue it", which
                # would invite the model to retry a refused call.
                for effect in state.side_effects:
                    if SIDE_EFFECT_PAUSE not in effect:
                        sse_events.append(ndjson_dumps(effect))
                _reply(state, out, tool_results, sse_events)
            elif state.tool_id == paused_id:
                # The paused call's row is answered by its card; the folder
                # card's call already has its frame.
                tool_results.append(
                    {
                        "type": "tool_result",
                        "tool_use_id": state.tool_id,
                        "content": not_executed_msg,
                    }
                )
            else:
                _reply(state, not_executed_msg, tool_results, sse_events)
        if prompt_frame:
            sse_events.append(prompt_frame)
    elif has_user_question:
        # For AskUser: the tool's output is already "[PAUSE] …"
        # text appended to tool_results, but Bedrock hasn't seen the user's
        # actual answer yet. Replace each AskUser placeholder with
        # an explicit "awaiting answer" marker that the resume path will
        # rewrite when the user submits.
        # The runner logs nothing for a paused round, so this is the one line
        # that tells a log reader where a question stopped the turn.
        log.info("Paused on a user question: %d tool result(s) await the answer", len(states))
        emitted_ids = {r["tool_use_id"] for r in tool_results}
        for r in tool_results:
            content = r.get("content", "")
            if isinstance(content, str) and content.startswith("[PAUSE]"):
                r["content"] = ASK_PAUSE_MARKER
        for state in states:
            if state.tool_id in emitted_ids:
                continue
            tool_results.append(
                {
                    "type": "tool_result",
                    "tool_use_id": state.tool_id,
                    "content": ASK_PAUSE_MARKER,
                }
            )

    # The results of the round together: over the round cap the largest are
    # saved too, and their rows say so.
    names = {s.tool_id: s.tool_name for s in states}
    prompts = {s.tool_id for s in states if result_store.is_prompt(s)}
    for tool_id in result_store.cap_round(store_session, tool_results, names, keep=prompts):
        if tool_id not in frames:
            continue
        index, state, full_output = frames[tool_id]
        sent = next(r["content"] for r in tool_results if r["tool_use_id"] == tool_id)
        sse_events[index] = _result_frame(
            state, full_output, _preview(state, sent, store_session), sent=sent
        )

    return tool_results, sse_events, has_pending_approval, has_user_question

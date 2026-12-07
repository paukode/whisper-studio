"""WorkflowRun — one harness subprocess + the RPC pump that enforces every
server-side limit the script cannot be trusted to honor.

Responsibilities:
  - spawn the Node harness (scrubbed env, own process group, 10MB line limit)
  - pump ndjson JSON-RPC: dispatch each ``agent`` request as its own task so
    parallel()/pipeline() get real concurrency, gated by a semaphore(16)
  - enforce the 1000-agent lifetime cap and the token budget BEFORE dispatch
  - consult the resume cache (instant, zero-cost hits) then run live via the
    injected agent runner (WS-C adapter in production, a fake in tests)
  - accumulate the token/cost ledger; journal every call; publish live events
  - cancel: tell the harness, cancel in-flight agents, kill the process group
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import os
import time
import uuid

from server.infrastructure.binaries import resolve
from server.workflows import rpc
from server.workflows.journal import Journal, call_hash

log = logging.getLogger("whisper-studio")

WORKFLOW_MAX_CONCURRENCY = 16
WORKFLOW_MAX_AGENTS = 1000
# Every run gets a hard budget in agent OUTPUT tokens (the work measure —
# input is dominated by cheap cache reads, and output is the number a user
# can read off any provider's pricing page). Callers that set no budget get
# this default.
DEFAULT_WORKFLOW_BUDGET_TOKENS = 600_000
# The smallest budget a run may ask for. Below it a run with a handful of
# agents runs out mid-run (one agent can write tens of thousands of output
# tokens), so Workflow.run refuses it up front with a message instead.
MIN_WORKFLOW_BUDGET_TOKENS = 100_000
_LINE_LIMIT = 10 * 1024 * 1024

_HARNESS = os.path.join(os.path.dirname(__file__), "harness", "harness.mjs")


class NodeNotFoundError(RuntimeError):
    """No node executable to run the workflow harness."""


def _node_bin() -> str:
    """The node that runs the harness: WHISPER_NODE_PATH when it names an
    executable, else the first node on PATH. Raises NodeNotFoundError when
    there is neither, so a run never starts on a guessed path."""
    node = resolve("node", "WHISPER_NODE_PATH")
    if not node:
        raise NodeNotFoundError(
            "Node.js was not found, so workflows cannot run. Install Node.js "
            "or set WHISPER_NODE_PATH to a node executable."
        )
    return node


# --disallow-code-generation-from-strings makes eval()/new Function() throw in
# EVERY realm, which closes the leaked-host-object escape: a script can no longer
# do `agent.constructor.constructor("return process")()` to reach the host
# process / fs / child_process. vm.runInContext (the harness's own mechanism) is
# unaffected. This is the primary isolation layer alongside the absent globals,
# the scrubbed env, and the upfront user approval of every new script.
_NODE_HARDENING = ["--disallow-code-generation-from-strings"]


def _node_argv(*extra: str) -> list[str]:
    return [_node_bin(), *_NODE_HARDENING, *extra]


def _scrubbed_env() -> dict:
    # The harness has no network/fs need — hand it a minimal env with NO cloud
    # credentials, so even a hostile script cannot exfiltrate them. The resolved
    # node's own directory is prepended so a node outside the hardcoded system
    # dirs (nvm, Homebrew, the app bundle) still finds itself and its helpers.
    path = "/usr/local/bin:/usr/bin:/bin:/sbin"
    node_dir = os.path.dirname(_node_bin())
    if node_dir and node_dir not in path.split(os.pathsep):
        path = node_dir + os.pathsep + path
    return {"PATH": path, "NODE_NO_WARNINGS": "1"}


def parse_workflow(source: str, *, timeout: float = 10) -> dict:
    """Synchronously run the harness in PARSE mode: syntax-check the script and
    extract+validate its ``meta`` literal WITHOUT executing it. Returns
    {name, description, phases}. Raises ValueError on a problem with the
    script and NodeNotFoundError when there is no node to run it. Safe to call
    from a worker thread (used by the Workflow.run tool for the approval
    preview)."""
    import json
    import subprocess

    start = rpc.dumps_line(rpc.control("start", {"mode": "parse", "source": source}))
    try:
        proc = subprocess.run(
            _node_argv(_HARNESS),
            input=start,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=_scrubbed_env(),
        )
    except subprocess.TimeoutExpired as e:
        raise ValueError("workflow parse timed out") from e
    except OSError as e:
        # The node that resolved cannot start (not executable, wrong CPU
        # type, removed since). Not a problem with the script.
        raise NodeNotFoundError(f"Node.js could not start: {e}") from e
    for line in (proc.stdout or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except (ValueError, TypeError):
            continue
        if msg.get("method") == "meta":
            return msg.get("params", {}).get("meta", {})
        if msg.get("method") == "fatal":
            raise ValueError(msg.get("params", {}).get("error", "parse failed"))
    raise ValueError("workflow script produced no meta (does it `export const meta = {...}`?)")


class WorkflowRun:
    def __init__(
        self,
        run_id: str,
        source: str,
        *,
        args=None,
        session_id: str = "",
        model_id: str = "",
        effort_label: str | None = None,
        workspace_path: str | None = None,
        budget_tokens: int = DEFAULT_WORKFLOW_BUDGET_TOKENS,
        depth: int = 0,
        journal: Journal | None = None,
        resume_cache: dict | None = None,
        agent_runner=None,
        nested_runner=None,
        on_event=None,
        raw_tool_data: bool = False,
    ):
        # True only for a run that labels what it returns (a tool script,
        # server/executors/tool_script.py): its program gets tool results
        # without the frame lines of outside content. A workflow script gets
        # the frame, which stays in the briefs and the result it builds.
        self.raw_tool_data = raw_tool_data
        self.run_id = run_id
        self.source = source
        self.args = args
        self.session_id = session_id
        self.model_id = model_id
        self.effort_label = effort_label
        # The canonical workspace root every agent this run spawns resolves
        # against, frozen at launch (server.workflows.manager.
        # resolve_workflow_workspace); None for a launch with nothing
        # connected and no explicit path.
        self.workspace_path = workspace_path
        self.budget_tokens = budget_tokens
        self.depth = depth
        self.journal = journal or Journal(run_id)
        self.resume_cache = resume_cache or {}
        self._agent_runner = agent_runner or self._default_agent_runner
        self._nested_runner = nested_runner
        self._on_event = on_event or (lambda ev: None)

        self.agents_spawned = 0
        self.tokens_in = 0
        self.tokens_out = 0
        self.cost_usd = 0.0
        self.cap_reached = False
        # Agents a limit stopped before they finished (status "incomplete").
        self.agents_incomplete = 0
        # Agent calls that hold a slot and have not finished, by seq: the
        # journal records a call only when it ends, so a page that reloads
        # mid-run lists these from here (manager.get_run).
        self.in_flight: dict[int, dict] = {}
        self._seq = 0
        # The phase the script last entered with phase(): an agent call with
        # no opts.phase of its own counts under it.
        self._phase = ""
        self._sem = asyncio.Semaphore(WORKFLOW_MAX_CONCURRENCY)
        self._write_lock = asyncio.Lock()
        self._cancelled = False
        self.proc: asyncio.subprocess.Process | None = None

    async def _default_agent_runner(self, prompt, opts):
        from server.workflows.agent_adapter import run_workflow_agent

        return await run_workflow_agent(
            prompt,
            opts,
            session_id=self.session_id,
            default_model_id=self.model_id,
            effort_label=self.effort_label,
            workspace_path=self.workspace_path,
            run_id=self.run_id,
            depth=self.depth + 1,
        )

    # ── lifecycle ────────────────────────────────────────────────────────────

    async def run(self) -> dict:
        try:
            self.proc = await asyncio.create_subprocess_exec(
                *_node_argv(_HARNESS),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=_scrubbed_env(),
                start_new_session=True,  # own process group for group-kill
                limit=_LINE_LIMIT,
            )
        except Exception as e:
            return self._result("failed", error=f"harness spawn failed: {e}")

        await self._send(
            rpc.control(
                "start",
                {
                    "mode": "run",
                    "source": self.source,
                    "run_id": self.run_id,
                    "args": {"value": self.args, "__budget_total__": self.budget_tokens},
                },
            )
        )

        outcome = await self._pump()
        await self._reap()
        return outcome

    async def cancel(self) -> None:
        self._cancelled = True
        if self.proc and self.proc.returncode is None:
            try:
                await self._send(rpc.control("cancel"))
            except Exception as e:  # noqa: BLE001 - the kill below ends it anyway
                log.debug("workflow %s: cancel message not sent: %s", self.run_id, e)
            await asyncio.sleep(2)
            self._kill()

    # ── pump ─────────────────────────────────────────────────────────────────

    async def _pump(self) -> dict:
        tasks: set[asyncio.Task] = set()
        outcome: dict | None = None
        assert self.proc and self.proc.stdout
        try:
            while True:
                try:
                    line = await self.proc.stdout.readline()
                except (ValueError, asyncio.LimitOverrunError):
                    outcome = self._result("failed", error="harness produced an oversized line")
                    break
                if not line:
                    break
                try:
                    msg = rpc.loads_line(line)
                except rpc.RpcError:
                    continue
                if rpc.is_request(msg):
                    t = asyncio.create_task(self._handle_request(msg))
                    tasks.add(t)
                    t.add_done_callback(tasks.discard)
                elif rpc.is_notification(msg):
                    outcome = self._handle_notification(msg)
                    if outcome is not None:
                        break
        finally:
            for t in tasks:
                t.cancel()
        if outcome is None:
            outcome = self._result("failed", error="harness exited without a result")
        return outcome

    def _handle_notification(self, msg: dict) -> dict | None:
        method = msg.get("method")
        params = msg.get("params") or {}
        if method == "phase":
            self._phase = str(params.get("name", ""))
            self.journal.phase(params.get("name", ""))
            self._emit({"type": "phase", "name": params.get("name", "")})
        elif method == "log":
            self.journal.log(params.get("message", ""))
            self._emit({"type": "log", "message": params.get("message", "")})
        elif method == "done":
            self.journal.done(params.get("result"))
            return self._result("done", result=params.get("result"))
        elif method == "fatal":
            self.journal.error(params.get("error", ""), params.get("stack", ""))
            return self._result("failed", error=params.get("error", "workflow crashed"))
        return None

    async def _handle_request(self, msg: dict) -> None:
        method = msg.get("method")
        mid = msg.get("id")
        params = msg.get("params") or {}
        try:
            if method == "agent":
                await self._handle_agent(mid, params)
            elif method == "tool":
                await self._handle_tool(mid, params)
            elif method == "budget_spent":
                await self._respond(mid, {"spent": self.tokens_out})
            elif method == "workflow":
                await self._handle_nested(mid, params)
            else:
                await self._error(mid, rpc.ERR_INTERNAL, f"unknown method {method}")
        except Exception as e:  # noqa: BLE001
            await self._error(mid, rpc.ERR_INTERNAL, str(e))

    # Bulky sub-call output kept inline in the DURABLE journal copy; past this
    # the journal stores a head preview and the path of the full text (a file
    # of the session, server/chat/result_store.py) while the running program
    # still receives the full value in its variables.
    _TOOL_LOG_PREVIEW = 2000
    # A single script may not fan out more read-only tool calls than this — a
    # runaway-loop backstop, generous for real orchestration.
    _TOOL_CALL_CAP = 500

    async def _handle_tool(self, mid, params: dict) -> None:
        """Programmatic tool calling: run ONE read-only host tool for a script.

        The read-only gate is the safety boundary — a script may orchestrate
        reads and searches but can never trigger a write or an approval prompt
        from inside code (those must be called directly as normal tools). Each
        sub-call is journaled (bulky output spilled in the log copy) and the
        full result is returned to the program.
        """
        name = str(params.get("name") or "")
        args = params.get("args")
        if self._cancelled:
            return await self._error(mid, rpc.ERR_CANCELLED, "run cancelled")
        if not isinstance(args, dict):
            return await self._error(mid, rpc.ERR_INTERNAL, "tool args must be an object")
        from server.chat.tool_pool import assemble_full_catalog
        from server.tool_dispatch import resolve_script_call
        from server.tool_inputs import ToolInputError, schemas_for_tools

        try:
            # The catalog with Ultracode on: the full one plus the workflow
            # tools, so a script may read a workflow's status and list. A
            # script names a tool as a model does (server/tool_surface.py);
            # from here on the call has its id.
            name, args = resolve_script_call(
                name, args, schemas_for_tools(assemble_full_catalog(ultracode=True))
            )
        except ToolInputError as exc:
            return await self._error(mid, rpc.ERR_INTERNAL, str(exc))

        from server.executors import is_read_only
        from server.mcp_read_only import is_mcp_tool, is_read_only_mcp_tool

        # An MCP tool is a read by the rule read-only agents use
        # (server/mcp_read_only.py): the user's mcp_servers.json, else the
        # server's readOnlyHint.
        mcp = is_mcp_tool(name)
        try:
            mcp_read = mcp and is_read_only_mcp_tool(name)
        except Exception:  # noqa: BLE001 - an unreadable registry reads as a write
            mcp_read = False
        if mcp and not mcp_read:
            return await self._error(
                mid,
                rpc.ERR_INTERNAL,
                f"tool '{name}' is an MCP tool its server does not mark read-only, so "
                "a tool script cannot call it. Call it directly as a normal tool. The "
                'user can mark it read-only in mcp_servers.json ("read_only": true '
                'on the server, or its name in "read_only_tools").',
            )
        if not mcp and not is_read_only(name):
            return await self._error(
                mid,
                rpc.ERR_INTERNAL,
                f"tool '{name}' is not read-only and cannot be called from a tool "
                "script. Read-only tools (file reads, greps, searches, git status/"
                "diff, web fetch/search, AwsRead, run status reads such as "
                "Workflow (action status), Job (action status) and Job (action output), MCP tools marked "
                "read-only) run "
                "here; anything that writes or needs approval must be called directly "
                "as a normal tool.",
            )

        seq = self._seq
        self._seq += 1
        if seq >= self._TOOL_CALL_CAP:
            return await self._error(
                mid, rpc.ERR_INTERNAL, f"tool-call cap {self._TOOL_CALL_CAP} reached"
            )

        from server.security.secret_reads import SECRET_READS_KEY
        from server.skills import execute_mcp_tool, execute_tool

        # A script's arguments are untrusted, including authorization stamps.
        # Script subcalls cannot prompt for credentials or impersonate a session.
        call_input = dict(args)
        call_input["__session_id__"] = self.session_id
        call_input["__agent__"] = True
        call_input[SECRET_READS_KEY] = False

        # Copy the current context into the worker thread: get_workspace_path()
        # and other tool state read ContextVars (e.g. the workspace override)
        # that asyncio's default executor does NOT propagate on its own, so a
        # ws_* tool would otherwise see "No workspace connected." off-thread.
        ctx = contextvars.copy_context()
        loop = asyncio.get_event_loop()
        try:
            if mcp:
                result = await execute_mcp_tool(name, call_input)
            else:
                result = await loop.run_in_executor(
                    None, lambda: ctx.run(execute_tool, name, call_input)
                )
        except Exception as e:  # noqa: BLE001 — surface as a JS throw, not a crash
            self.journal.tool_call({"seq": seq, "name": name, "status": "error", "error": str(e)})
            return await self._error(mid, rpc.ERR_INTERNAL, f"tool '{name}' failed: {e}")

        from server.approval.markers import APPROVAL, is_app_request

        if is_app_request(result, APPROVAL):
            # A read that needs a person (a credential store, a WebFetch held
            # by server/security/outside_content.py) cannot wait in a script.
            return await self._error(
                mid,
                rpc.ERR_INTERNAL,
                f"tool '{name}' needs the user's approval for this call, so a tool script "
                "cannot run it. Call it directly as a normal tool.",
            )
        result = "" if result is None else str(result)
        # Spill the DURABLE copy; the program keeps the full value.
        if len(result) > self._TOOL_LOG_PREVIEW:
            try:
                from server.chat import result_store

                saved_to = result_store.save_text(
                    self.session_id, f"workflow-{self.run_id}-{seq}-{name}", result
                )
            except OSError as e:  # the preview is still journaled
                log.warning("workflow %s: tool result %s not saved: %s", self.run_id, name, e)
                saved_to = ""
            preview = result[: self._TOOL_LOG_PREVIEW]
            self.journal.tool_call(
                {
                    "seq": seq,
                    "name": name,
                    "status": "ok",
                    "bytes": len(result),
                    "preview": preview,
                    "saved_to": saved_to,
                }
            )
        else:
            self.journal.tool_call(
                {"seq": seq, "name": name, "status": "ok", "bytes": len(result), "preview": result}
            )
        self._emit({"type": "tool", "seq": seq, "name": name, "bytes": len(result)})
        # A tool script gets the data without the frame lines of outside
        # content, so it can parse a result (the JSON of an MCP tool). The
        # source is in the chat's record, and the run's own result gets its
        # label from there (server/executors/tool_script.py). No code labels
        # what a workflow script builds, so that script keeps the frame.
        if self.raw_tool_data:
            from server.security import outside_content

            result = outside_content.data(result)
        await self._respond(mid, {"output": result})

    async def _handle_agent(self, mid, params: dict) -> None:
        prompt = params.get("prompt", "")
        opts = params.get("opts") or {}

        if self._cancelled:
            return await self._error(mid, rpc.ERR_CANCELLED, "run cancelled")

        # Caps/budget are checked BEFORE acquiring a slot so they fail fast.
        if self.agents_spawned >= WORKFLOW_MAX_AGENTS:
            self.cap_reached = True
            return await self._error(
                mid, rpc.ERR_AGENT_CAP, f"agent cap {WORKFLOW_MAX_AGENTS} reached"
            )
        if self.tokens_out >= self.budget_tokens:
            return await self._error(
                mid, rpc.ERR_BUDGET, f"budget {self.budget_tokens} output tokens exhausted"
            )

        self.agents_spawned += 1
        seq = self._seq
        self._seq += 1
        h = call_hash(prompt, opts)
        phase = opts.get("phase") or self._phase

        # Resume cache: an identical prior call replays instantly at zero cost.
        cached = self.resume_cache.get(h)
        if cached:
            result = cached.popleft()
            hit_at = time.time()
            self.journal.agent_call(
                {
                    "seq": seq,
                    "call_hash": h,
                    "phase": phase,
                    "label": opts.get("label", ""),
                    "status": "cache_hit",
                    "text": result.get("text", ""),
                    "output": result.get("output"),
                    "usage": result.get("usage"),
                    "started_at": hit_at,
                    "finished_at": hit_at,
                }
            )
            self._emit(
                {
                    "type": "agent",
                    "seq": seq,
                    "status": "cache_hit",
                    "label": opts.get("label", ""),
                    "phase": phase,
                }
            )
            return await self._respond(mid, result)

        async with self._sem:
            if self._cancelled:
                return await self._error(mid, rpc.ERR_CANCELLED, "run cancelled")
            # Re-check the budget AFTER acquiring a slot: tokens accrue only when
            # agents COMPLETE, so a burst of parallel() dispatches all pass the
            # pre-dispatch check at spend≈0. The semaphore serializes them to 16
            # at a time, and this re-check sees the tokens accrued by earlier
            # completions — bounding overshoot to the concurrency limit instead
            # of the whole 1000-agent cap.
            if self.tokens_out >= self.budget_tokens:
                return await self._error(
                    mid, rpc.ERR_BUDGET, f"budget {self.budget_tokens} output tokens exhausted"
                )
            # The id is chosen here, not by the agent runtime, so the call is
            # listed under the same id before and after it ends.
            agent_id = uuid.uuid4().hex[:10]
            started_at = time.time()
            self.in_flight[seq] = {
                "seq": seq,
                "phase": phase,
                "label": opts.get("label", ""),
                "status": "running",
                "agent_id": agent_id,
                "started_at": started_at,
            }
            self._emit(
                {
                    "type": "agent",
                    "seq": seq,
                    "status": "running",
                    "label": opts.get("label", ""),
                    "phase": phase,
                    "agent_id": agent_id,
                }
            )
            try:
                result = await self._agent_runner(prompt, {**opts, "_agent_id": agent_id})
            finally:
                self.in_flight.pop(seq, None)
            finished_at = time.time()

        self._account(result.get("usage") or {})
        if result.get("status") == "incomplete":
            self.agents_incomplete += 1
        self.journal.agent_call(
            {
                "seq": seq,
                "call_hash": h,
                "phase": phase,
                "label": opts.get("label", ""),
                "status": result.get("status", "completed"),
                # Why the agent ended ("round_limit", "deadline", ...): an
                # incomplete agent is never replayed by a resume, so the
                # journal says which limit stopped it.
                "stop_reason": result.get("stop_reason", ""),
                "text": result.get("text", ""),
                "output": result.get("output"),
                "usage": result.get("usage"),
                "agent_id": result.get("agent_id") or agent_id,
                # Non-empty when the script's opts.model was rejected (unknown
                # key, or on-device with no agent adapter) and the run's own
                # model was used instead — journaled so a script author can
                # see why their override did nothing.
                "model_warning": result.get("model_warning", ""),
                # Wall-clock span of the call: the run card reads how many
                # agents ran at the same time from these.
                "started_at": started_at,
                "finished_at": finished_at,
            }
        )
        self._emit(
            {
                "type": "agent",
                "seq": seq,
                "status": result.get("status", "completed"),
                "stop_reason": result.get("stop_reason", ""),
                "label": opts.get("label", ""),
                "phase": phase,
                "cost_usd": round(self.cost_usd, 4),
                "model_warning": result.get("model_warning", ""),
            }
        )
        await self._respond(mid, result)

    async def _handle_nested(self, mid, params: dict) -> None:
        if self.depth >= 1:
            return await self._error(mid, rpc.ERR_DEPTH, "nested workflow() is one level only")
        if not self._nested_runner:
            return await self._error(mid, rpc.ERR_INTERNAL, "nested workflows unavailable")
        if self.agents_spawned >= WORKFLOW_MAX_AGENTS:
            self.cap_reached = True
            return await self._error(mid, rpc.ERR_AGENT_CAP, "agent cap reached")
        # Pass THIS run so the child inherits the remaining budget/cap and its
        # spend is merged back — otherwise a nested workflow escapes the parent's
        # caps entirely.
        result = await self._nested_runner(params.get("name"), params.get("args"), self)
        await self._respond(mid, result)

    def absorb_child(self, child_outcome: dict) -> None:
        """Merge a nested run's spend/agents into this run so the parent's caps
        and ledger account for nested work."""
        self.agents_spawned += int(child_outcome.get("agents_spawned", 0) or 0)
        self.tokens_in += int(child_outcome.get("tokens_in", 0) or 0)
        self.tokens_out += int(child_outcome.get("tokens_out", 0) or 0)
        self.cost_usd += float(child_outcome.get("cost_usd", 0) or 0)
        self.agents_incomplete += int(child_outcome.get("agents_incomplete", 0) or 0)
        if child_outcome.get("cap_reached"):
            self.cap_reached = True

    # ── ledger ───────────────────────────────────────────────────────────────

    def _account(self, usage: dict) -> None:
        """Add one agent call to the ledger. Its cost is the one run_agent
        reports: the engine priced each round under the model that actually
        ran, at the round's own tier, so the ledger never prices summed
        counts again. An empty usage (a failed or replayed call) adds
        nothing."""
        self.tokens_in += int(usage.get("input_tokens", 0) or 0)
        self.tokens_out += int(usage.get("output_tokens", 0) or 0)
        self.cost_usd += float(usage.get("cost_usd", 0.0) or 0.0)

    # ── io ───────────────────────────────────────────────────────────────────

    async def _send(self, obj: dict) -> None:
        async with self._write_lock:
            if self.proc and self.proc.stdin and not self.proc.stdin.is_closing():
                self.proc.stdin.write(rpc.dumps_line(obj).encode("utf-8"))
                await self.proc.stdin.drain()

    async def _respond(self, mid, result) -> None:
        await self._send(rpc.response(mid, result))

    async def _error(self, mid, err_type: str, message: str) -> None:
        await self._send(rpc.error_response(mid, err_type, message))

    def _emit(self, ev: dict) -> None:
        try:
            self._on_event({"run_id": self.run_id, **ev})
        except Exception as e:  # noqa: BLE001 - a listener failure must not end the run
            log.warning("workflow %s: event listener failed: %s", self.run_id, e)

    def live_counters(self) -> dict:
        """The ledger as it stands mid-run. The workflow_runs row holds the
        counters only from the run's end, so Workflow.status reads these for
        a live run (it showed 0 agents and $0 while agents had finished)."""
        return {
            "agents_spawned": self.agents_spawned,
            "agents_incomplete": self.agents_incomplete,
            "tokens_in": self.tokens_in,
            "tokens_out": self.tokens_out,
            "cost_usd": round(self.cost_usd, 6),
            "cap_reached": self.cap_reached,
        }

    def _result(self, status: str, *, result=None, error: str = "") -> dict:
        return {
            "status": status,
            "result": result,
            "error": error,
            "agents_spawned": self.agents_spawned,
            "agents_incomplete": self.agents_incomplete,
            "tokens_in": self.tokens_in,
            "tokens_out": self.tokens_out,
            "cost_usd": round(self.cost_usd, 6),
            "cap_reached": self.cap_reached,
        }

    def _kill(self) -> None:
        if not self.proc or self.proc.returncode is not None:
            return
        # start_new_session=True made the harness its own process group leader
        # (pgid == pid), so one killpg reaps it and any children it spawned.
        import signal

        try:
            os.killpg(os.getpgid(self.proc.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                self.proc.kill()
            except Exception:
                pass

    async def _reap(self) -> None:
        if not self.proc:
            return
        if self.proc.returncode is None:
            try:
                await asyncio.wait_for(self.proc.wait(), timeout=3)
            except (TimeoutError, Exception):
                self._kill()

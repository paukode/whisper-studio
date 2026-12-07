"""Helpers for the agent runtime that need no access to the run loop:
worktree isolation and harvest, the structured-output distillation, and the
check of a stored record before its agent runs again (``saved_run``).
Split out of runtime.py to keep that module inside the file-size budget."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import TYPE_CHECKING

from server.agents.config import AgentConfig  # noqa: E402

if TYPE_CHECKING:
    from collections.abc import Callable

    from server.agents.run_result import AgentResult

log = logging.getLogger("whisper-studio")

_git_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="agent-git")


class RecoveryRefused(ValueError):
    """The stored record of an agent does not say, in full and without a
    contradiction, who owns the agent and how it may act. The agent does not
    run again."""


ISOLATIONS = ("none", "worktree")


@dataclass(frozen=True)
class SavedRun:
    """What the record of an agent says about its next run: the session that
    owns it, its type, and its restrictions."""

    session_id: str
    agent_type: str
    read_only: bool
    isolation: str
    asks_in_chat: bool
    model: str
    agent_name: str
    task: str


def saved_run(record: dict, agent_id: str, session_id: str) -> SavedRun:
    """Read from ``record`` (journal.load) how the agent ``agent_id`` may run
    again for the session ``session_id``, the session of the caller. Every
    path that starts an agent from its stored record calls this first
    (server/tasks/agents.py resume_agent, run_agent with resume_agent_id).

    Raises RecoveryRefused when the record does not name the caller's session
    as its owner, when a restriction is missing or is not of its type, or
    when the restrictions contradict each other. No default fills a gap: a
    missing ``read_only`` is not "may write", and a missing ``asks_in_chat``
    is not "approves its own calls"."""
    from server.agents.config import UnknownAgentType, get_agent_config
    from server.agents.fork import FORK_TYPE, NO_KEPT_REQUEST, kept_request
    from server.infrastructure import session_paths

    meta = record.get("meta")
    if not isinstance(meta, dict) or not meta:
        raise RecoveryRefused("its record has no readable meta.json")
    if meta.get("agent_id") != agent_id:
        raise RecoveryRefused("its record names another agent")
    owner = meta.get("session_id")
    if not isinstance(owner, str):
        raise RecoveryRefused("its record does not name the session that owns it")
    if owner != session_id:
        raise RecoveryRefused("it belongs to another session")
    home = session_paths.existing(owner, session_paths.SUBAGENTS)
    in_home = home and os.path.realpath(os.path.join(home, agent_id)) == os.path.realpath(
        str(record.get("dir") or "")
    )
    if not in_home:
        raise RecoveryRefused("its record is not in the folder of the session it names")
    from server.tasks import registry

    row = registry.get_task(agent_id)
    if row is not None and (row.get("kind") != "agent" or row.get("session_id") != owner):
        raise RecoveryRefused("its job row belongs to another owner")

    agent_type = meta.get("agent_type")
    if not isinstance(agent_type, str) or not agent_type:
        raise RecoveryRefused("its record does not name its agent type")
    # The job row is written when the run starts, apart from the journal. A
    # row that is still kept must name the same type: the run resumes as the
    # type it started as, never as a type its journal names later.
    row_meta = row.get("meta") if row is not None else None
    if row is not None and (
        not isinstance(row_meta, dict) or row_meta.get("agent_type") != agent_type
    ):
        raise RecoveryRefused("its record and its job row do not name the same agent type")
    if agent_type == FORK_TYPE:
        if kept_request(record["dir"]) is None:
            raise RecoveryRefused(NO_KEPT_REQUEST)
    else:
        try:
            get_agent_config(agent_type)
        except UnknownAgentType:
            raise RecoveryRefused(f"no agent type is named {agent_type!r} now") from None
    for key in ("read_only", "asks_in_chat"):
        if not isinstance(meta.get(key), bool):
            raise RecoveryRefused(f"its record does not say {key} as true or false")
    isolation = meta.get("isolation")
    if isolation not in ISOLATIONS:
        raise RecoveryRefused("its record does not say its isolation")
    if meta["asks_in_chat"] and not owner:
        raise RecoveryRefused(
            "its record says a person in its chat decides its gated calls, and it has no chat"
        )
    return SavedRun(
        session_id=owner,
        agent_type=agent_type,
        read_only=meta["read_only"],
        isolation=isolation,
        asks_in_chat=meta["asks_in_chat"],
        model=str(meta.get("model") or ""),
        agent_name=str(meta.get("agent_name") or ""),
        task=str(meta.get("task") or ""),
    )


def _enter_agent_worktree(agent_id: str, session_id: str, repo_root: str | None = None):
    """Create (or resume) an isolated git worktree for this agent.

    Only when the target is a git repo; failures degrade to the shared
    workspace with a warning (isolation is an optimization for parallel
    writes, not a correctness gate). Returns the WorktreeSession so run_agent
    can HARVEST it on completion: the agent's changes are applied uncommitted
    back to the originating working tree and the worktree + branch are
    removed (see server/git/worktree_harvest.py).

    ``repo_root`` lets a caller with its own pinned root (a workflow run) fork
    from that instead of whatever is globally connected. This runs on a
    worker thread via loop.run_in_executor, which does NOT propagate
    contextvars, so a caller cannot rely on set_workspace_override being
    visible here — it must pass the root explicitly.
    """
    try:
        import os as _os

        from server.git.worktree_session import enter_worktree
        from server.workspace.state import get_workspace_path

        repo_root = repo_root or get_workspace_path()
        if not repo_root or not _os.path.exists(_os.path.join(repo_root, ".git")):
            return None
        # Namespaced session key: enter_worktree records a session->worktree
        # mapping meant for CHAT sessions; an agent must never clobber the
        # user's own worktree state for the real session id.
        return enter_worktree(repo_root, f"agent-{agent_id}", f"agent:{agent_id}")
    except Exception as e:
        log.warning("agent worktree isolation failed (%s); using shared workspace", e)
        return None


def _spawned_by_released_turn(workspace_path: str | None) -> bool:
    """True when an agent with no pinned root is spawned by a turn whose
    workspace the user let go of (a disconnect, or a switch in the UI).

    Such an agent inherits that turn's latch, so its workspace tools are
    refused. It must not fork a worktree either: the fork runs on a worker
    thread that cannot see the latch, so it would fork, and later harvest
    into, whatever folder the user connected in its place."""
    if workspace_path:
        return False
    from server.workspace.state import workspace_lost_message

    return workspace_lost_message() is not None


def _agent_finished(result: AgentResult) -> bool:
    """True only when the agent genuinely completed its goal, so its worktree
    work is applied. A limit stop is "stopped" (server.agents.outcome): the
    work is partial and the worktree is kept for inspection instead."""
    return result.status == "completed"


async def _harvest_worktree(wt_session, agent_id: str, apply_changes: bool) -> str:
    """Run the worktree harvest off-loop (dedicated git pool) and return its
    user-facing note."""
    from functools import partial

    from server.git.worktree_harvest import harvest_agent_worktree

    call = partial(
        harvest_agent_worktree,
        wt_session.original_cwd,
        wt_session.worktree_path,
        wt_session.worktree_branch,
        f"agent:{agent_id}",
        apply_changes,
        base_commit=wt_session.original_head_commit,
    )
    outcome = await asyncio.get_running_loop().run_in_executor(_git_executor, call)
    return outcome.get("note", "")


def _record_distill_call(counts: dict, *, session_id: str, model_key: str, source: str) -> None:
    """One structured-output call in the cost log: the only agent spend the
    turn engine never sees, so it is recorded here, once per attempt, with
    the counts server.costs.capture took from its payload (or estimated as
    characters / 4, and marked so)."""
    try:
        from server.costs.calls import record_counts

        record_counts(
            counts, model_key=model_key or "unknown", source=source, session_id=session_id
        )
    except Exception as e:  # noqa: BLE001 - a cost write never breaks the run
        log.error("Cost log: could not record a structured-output call: %s", e)


def _may_start_request(deadline: float | None, clock: Callable[[], float], session_id: str) -> bool:
    """Whether a paid request of a run may start now. False once the
    session's cost cap is reached or the run's time is over. ``deadline`` is
    the value of ``clock`` at which the run's time ends (None: no time
    limit). The clock is read after the cost lookup, so time that the lookup
    took counts."""
    from server.costs.budget import check_budget

    over = check_budget(session_id)
    if over is not None:
        log.info("structured output: %s, no request is sent", over.message)
        return False
    if deadline is not None and clock() >= deadline:
        log.info("structured output: the run's time is over, no request is sent")
        return False
    return True


def _send_gate(deadline: float | None, clock: Callable[[], float]) -> Callable[[], None]:
    """The ``before_send`` hook of a structured-output request: the adapter
    calls it at the provider send, after any wait for a free slot, and it
    refuses the send once the run's time is over."""
    from server.agents.providers.base import SendRefused

    def gate() -> None:
        if deadline is not None and clock() >= deadline:
            raise SendRefused("the run's time ended before the request was sent")

    return gate


async def _distill_structured(
    adapter,
    system,
    messages,
    schema,
    config,
    total_usage,
    *,
    session_id,
    model_key,
    source,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
):
    """One structured-output call over the finished transcript, with a single
    repair retry, each attempt recorded in the cost log under the run's
    ``source`` by the adapter's counts hook (so an attempt that breaks after
    the request was accepted is recorded too).

    The requests are paid work of the run. ``deadline`` is the value of
    ``clock`` at which the run's time ends (None: no limit), one value for
    the first request and the retry. A request starts only while the session
    is under its cost cap and the time is not over. The time is read again
    at the provider send, after any wait for a free slot (``_send_gate``),
    and a request in flight is left at the deadline. The result is then None.

    Nothing forces the emit_result call (several models reject a forced
    tool_choice), so the ask names the tool, and the retry says what went
    wrong: the object did not validate, or the reply was text instead of the
    result. jsonschema is a hard dependency of the venv (via mcp) but a second
    failure returns None rather than raising; callers decide whether an
    unstructured fallback is acceptable."""
    from functools import partial

    from server.agents.providers.base import SendRefused
    from server.agents.providers.base import TurnUsage as _TU
    from server.costs.sources import require_source

    require_source(source)  # an unlabelled source is a programming error
    record = partial(
        _record_distill_call, session_id=session_id, model_key=model_key, source=source
    )
    ask = {
        "role": "user",
        "content": (
            "Now emit the final structured result for the task above using the "
            "emit_result tool (or the required JSON format). Output the complete "
            "object only."
        ),
    }
    attempt_messages = [*messages, ask]
    before_send = _send_gate(deadline, clock)
    for attempt in range(2):
        if not _may_start_request(deadline, clock, session_id):
            return None
        seconds = None if deadline is None else max(0.0, deadline - clock())
        try:
            async with asyncio.timeout(seconds) as limit:
                turn = await adapter.invoke(
                    system=system,
                    messages=attempt_messages,
                    tools=None,
                    max_tokens=config.max_tokens,
                    effort_label=None,
                    force_structured=schema,
                    on_counts=record,
                    before_send=before_send,
                )
        except SendRefused as refused:
            log.info("structured output: %s", refused)
            return None
        except TimeoutError:
            if not limit.expired():
                raise  # the provider's own timeout, not the run's time
            log.info("structured output: the run's time ended during the request")
            return None
        if isinstance(turn.usage, _TU):
            total_usage.add(turn.usage)
        candidate = turn.structured_output
        if candidate is not None:
            try:
                import jsonschema

                jsonschema.validate(candidate, schema)
                return candidate
            except Exception as e:
                if attempt == 0:
                    attempt_messages = [
                        *attempt_messages,
                        {"role": "assistant", "content": json.dumps(candidate)},
                        {
                            "role": "user",
                            "content": f"That did not validate against the schema ({e}). "
                            "Call the emit_result tool again (or answer in the required "
                            "JSON format) with a corrected complete object.",
                        },
                    ]
                    continue
                log.warning("structured output failed validation twice: %s", e)
                return None
        if attempt == 0 and turn.text.strip():
            # Answered in text instead of calling the tool: show the reply
            # back and ask for the call. An empty reply is simply asked again.
            attempt_messages = [
                *attempt_messages,
                {"role": "assistant", "content": turn.text},
                {
                    "role": "user",
                    "content": "That reply was not the result object. Call the "
                    "emit_result tool now (or answer in the required JSON format) "
                    "with the complete object.",
                },
            ]
    return None


async def distill_run_output(
    *,
    model_key: str,
    model_id: str,
    system: str,
    messages: list[dict],
    final_text: str,
    stopped_early: bool,
    schema: dict,
    config,
    usage: dict,
    session_id: str,
    source: str,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[dict | None, dict]:
    """The structured result of a finished agent or headless run, and the
    run's usage with the distillation calls added. ``deadline``: the value of
    ``clock`` at which the run's time ends (see _distill_structured), None for
    a run with no time limit.

    The calls go through the old provider adapters (server.agents.providers):
    a one-shot structured-output call the chat/engine adapters have no
    equivalent for. The run's closing words (its report, or its final answer)
    are appended as one more assistant turn first, since the runner keeps
    them out of ctx.messages however the run ended."""
    from server.agents.providers import TurnUsage, get_adapter

    total = TurnUsage(
        input_tokens=usage["input_tokens"],
        output_tokens=usage["output_tokens"],
        cache_read_tokens=usage["cache_read_tokens"],
        cache_creation_tokens=usage["cache_creation_tokens"],
        cost_usd=usage["cost_usd"],
    )
    # The run's closing words are its report, and the runner keeps them out
    # of ctx.messages whether it finished or stopped on a limit (turns, time,
    # cost, refused calls), so they are appended either way.
    if final_text or not stopped_early:
        answer = {
            "role": "assistant",
            "content": [{"type": "text", "text": final_text or "(done)"}],
        }
        messages = [*messages, answer]
    structured = await _distill_structured(
        get_adapter(model_key, model_id),
        system,
        messages,
        schema,
        config,
        total,
        session_id=session_id,
        model_key=model_key,
        source=source,
        deadline=deadline,
        clock=clock,
    )
    return structured, total.as_dict()


def _resolve_agent_model(model_id_override: str | None, config: AgentConfig) -> str | None:
    """Resolve the model id for an agent run.

    An explicit override is returned verbatim (the spawn handlers already
    threaded the session-selected model through it). Without one, fall back to
    the user's configured default chat model. An on-device (``local:*``)
    candidate is accepted only when the model supports tool calling (the same
    registry gate interactive chat uses): a chat-only local model cannot
    drive an agent loop, and letting one through is how background memory
    agents broke in hybrid mode. Local mode keeps everything on this Mac, so
    there only an on-device model runs: a cloud override is refused instead of
    being sent to Bedrock, and the fallback skips cloud entries. Returns None
    when nothing can run the agent (``no_agent_model_reason`` says why);
    run_agent fails the run early instead of erroring at the provider call.
    """
    from server.agents.providers import model_key_for_id
    from server.infrastructure.config import load_config
    from server.infrastructure.model_mode import current_mode
    from server.local.runtime import is_local_model_id, supports_tools

    cfg = load_config()
    on_device_only = current_mode(cfg) == "local"
    if model_id_override:
        if on_device_only and not is_local_model_id(model_id_override):
            return None
        return model_id_override

    chat_models = cfg.get("chat_models", {})
    default_key = cfg.get("default_chat_model")
    candidates = [
        chat_models.get(default_key) if default_key else None,
        chat_models.get("sonnet5.5"),
        *chat_models.values(),
    ]
    for candidate in candidates:
        if not candidate:
            continue
        if on_device_only and not is_local_model_id(candidate):
            continue
        if is_local_model_id(candidate) and not supports_tools(model_key_for_id(candidate)):
            continue
        return candidate
    return None


def no_agent_model_reason(model_id_override: str | None) -> str:
    """Why ``_resolve_agent_model`` returned None, in words the user reads."""
    from server.agents.providers import model_key_for_id
    from server.infrastructure.config import load_config
    from server.infrastructure.model_mode import (
        NO_LOCAL_AGENT_MODEL_REASON,
        current_mode,
        turn_model_refusal,
    )
    from server.local.runtime import is_local_model_id

    cfg = load_config()
    if current_mode(cfg) != "local":
        return (
            "No agent-capable chat model configured: every chat_models entry is an "
            "on-device model without tool support."
        )
    if model_id_override and not is_local_model_id(model_id_override):
        key = model_key_for_id(model_id_override) or model_id_override
        label = ((cfg.get("chat_model_meta") or {}).get(key) or {}).get("label", "")
        refusal = turn_model_refusal(key, on_device=False, label=label, mode="local")
        if refusal:
            return refusal
    return NO_LOCAL_AGENT_MODEL_REASON


def budget_readout(
    config: AgentConfig,
    extension: dict | None,
    *,
    next_turn: int,
    elapsed: float,
    usage: dict,
    cost_capped: bool,
) -> dict:
    """Turns, time and estimated cost so far, plus whether the next round is
    the final one. Stamped on every turn_start event; the card's budget bars
    and state pill read it. The cost is the engine's own (each round priced
    at its tier), never the summed counts priced again. Pure: every input is
    passed in."""
    from server.chat.engine.runner import SOFT_LIMIT_FRACTION

    ext = extension or {}
    # The run's own time: waiting on agents it started does not count.
    elapsed = elapsed - float(ext.get("waited") or 0.0)
    cap = config.max_turns + int(ext.get("rounds") or 0)
    deadline_s = (
        float(config.deadline_seconds) + float(ext.get("seconds") or 0.0)
        if config.deadline_seconds is not None
        else None
    )
    finishing = (
        next_turn >= cap
        or (deadline_s is not None and elapsed >= SOFT_LIMIT_FRACTION * deadline_s)
        or cost_capped
        or bool(ext.get("finish"))
    )
    return {
        "max_turns": cap,
        "elapsed_s": round(elapsed, 1),
        "deadline_s": deadline_s,
        "cost_usd": round(float(usage["cost_usd"]), 4),
        "budget_state": "finishing" if finishing else "working",
    }

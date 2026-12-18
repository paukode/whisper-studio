"""The turn's input contract.

``TurnContext`` is everything a turn needs, assembled by the caller (the chat
routes, the agent runtime, cron, headless runs) and handed to
runner.run_turn. The engine reads it and never builds one: no request
parsing or prompt building happens in the loop.

Pure data: nothing here imports the runner or a provider adapter.
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .policy import TurnPolicy


@dataclass
class TurnContext:
    """Everything a turn needs, pre-assembled by the route (or agent/cron
    caller). The engine does no request parsing or prompt
    building: it runs the loop."""

    session_id: str
    model_key: str
    model_id: str
    messages: list
    adapter: Any
    policy: TurnPolicy
    loop: Any
    executor: Any
    # Who is paying for this turn's rounds, recorded on every cost row
    # (server.costs.sources): chat, agent, workflow, cron, headless,
    # memory, wake. Required, so no caller's spend lands unlabelled.
    cost_source: str
    plan_mode: bool = False
    mode: str = "default"
    ws_path: str | None = None
    # server.workspace.state.WorkspaceLatch taken when ws_path was read. The
    # tool batch and the gate that processes its results run under it, so
    # once the user disconnects (or switches away from) that workspace
    # mid-turn, the remaining workspace tool calls are refused with the
    # reason instead of acting on whatever is connected now. None (callers
    # that pin their own root) leaves tools unlatched.
    ws_latch: Any = None
    effort_label: str | None = None
    # The Ultracode switch of this turn, after the capability check
    # (effort.can_orchestrate): the Workflow tools are in the tools array and
    # in ToolSearch only when it is on. Independent of effort_label. Only the
    # cloud chat route sets it; an on-device turn, an agent, a cron run, a
    # headless run and a wake turn keep the default and never orchestrate.
    ultracode: bool = False
    transcript: str = ""
    current_attachments: dict = field(default_factory=dict)
    session_denials: dict = field(default_factory=dict)
    session_approvals: dict = field(default_factory=dict)
    session_config: dict = field(default_factory=dict)
    is_new_turn: bool = True
    # Model id handed to the tool executor / permission pipeline. None means
    # ctx.model_id; the local path passes "" so the permission explainer and
    # auto-mode classifier stay offline (they gate on a truthy model id).
    tool_exec_model_id: str | None = None
    # Model id the agents of this turn run on (Agent, teams, skills,
    # workflows). None means the tool-exec model id above. The local path
    # sets it because its tool-exec id is "": with an empty id every agent
    # ran on the default chat model, a cloud model in Hybrid mode.
    agent_model_id: str | None = None
    # Post-turn memory hooks override; None uses the engine's generic hooks.
    # The local path supplies its own (offline-aware model_mode gating).
    # Callbacks into route-owned state (None outside interactive chat).
    heartbeat: Callable[[], None] | None = None
    is_disconnected: Callable[[], Any] | None = None  # async
    # True only for the user-facing chat turn (the cloud and local chat
    # routes), the one the composer is talking to. That turn alone reads
    # server.chat.engine.midturn_inbox. Subagents, cron and wake turns
    # run under the same session_id, and draining there took the user's
    # message into a context nobody reads back.
    midturn_inbox: bool = False
    # True only for the user-facing chat turn (cloud and on-device): after
    # loop_hints.SILENT_ROUNDS_NUDGE tool rounds with no text, the engine
    # reminds the model to write one progress line for the user.
    progress_nudge: bool = False
    # The token the chat route claimed the session's slot with
    # (server/chat/stream_slot.py). The turn reads the inbox and leaves a
    # summary only while it holds the slot with it. None: no route started
    # the turn (a test), and nobody holds the session.
    slot_token: float | None = None
    # The turn's id, the revision of the chat its history came from and the
    # rows of that history (turn_end_compaction.TurnSource), bound by the
    # route and never changed. A turn that waits on a card keeps it in its
    # paused state, for its continuation.
    turn_source: Any = None
    # Called at every round start with (round_num, messages): the agent
    # runtime snapshots the message list to its on-disk journal here, so a
    # killed run can be resumed from its last round. Errors are swallowed.
    on_round: Callable[[int, list], None] | None = None
    # An agent run's inbox (server/agents/inbox.py): called at every round
    # start with the round number, it returns the texts of the messages sent
    # to the agent since the last round, which the round adds as reminders.
    agent_inbox: Callable[[int], list[str]] | None = None
    # For a background agent a chat started: where a person decides its
    # gated calls, by the chat's permission mode (server/approval/
    # agent_asks.py Asker). None: an unattended run approves its own.
    ask_person: Any = None
    # A check at the point the turn would end, for an agent run
    # (server/agents/agent_hooks.py, the SubagentStop hooks): called with the
    # final reply and whether a check already sent the run back, it returns
    # the reason the run must go on, or None. Bounded like the completion
    # gate (goal_max_consecutive_blocks) and by the run's own limits.
    finish_check: Callable[[str, bool], Any] | None = None
    # The skill the user asked for with /name in this turn (the route's
    # force_skill). A skill only the user runs is refused to every other call
    # (server/skill_invoke.py).
    user_skill: str | None = None
    # Extra text appended to the reminder that forces the final round (turn
    # cap, deadline or cost cap): the agent runtime passes its report
    # template so the last message is a report, not the tail of a narration.
    final_round_hint: str | None = None
    # Live budget grant, mutated from outside the turn (server.agents.
    # extensions): {"rounds": int, "seconds": float} added to the policy's
    # round cap and deadline, read again at every round start.
    budget_extension: dict | None = None
    # True for a turn with no human attending it (agents, cron, unattended
    # headless runs). Threaded into execute_tool_batch/process_tool_results
    # so approval-gated and pause-inducing tools resolve without a human:
    # WS_APPROVAL executes inline, WS_WORKSPACE_PROMPT and AskUser
    # refuse instead of pausing, and every dispatched call is stamped
    # __agent__.
    unattended: bool = False
    # Whether the user messages of this turn are a person's words (a chat, a
    # scheduled prompt) and not a brief that a model wrote (an agent). Only a
    # person's words make a URL known to WebFetch's check
    # (server/security/outside_content.py).
    person_wrote: bool = True
    # Alternate key for turn-scoped, session_id-keyed global state (goal
    # store, the auto-mode circuit breaker, the paused-turn store, and the
    # loop-hints context tracker). None keys on session_id. Agents and cron
    # set it because their real session_id is shared with a concurrently
    # in-flight turn (e.g. a subagent's inner turn running while the parent
    # chat turn that spawned it is still streaming): without it, the
    # subagent's turn would reset the PARENT's in-flight goal tracking / auto-mode breaker
    # and collide with its paused-approval slot.
    turn_scope_id: str | None = None
    # Channel the turn's agent progress is published on and drained from.
    # None means the session id (typed chat). A run that must not mix its
    # agent cards into a concurrent chat turn (a workflow run, a detached
    # agent) uses its own channel.
    event_channel: str | None = None
    # Per-round tool catalog override. When set, called instead of
    # _assemble_round_tools(ctx) to get (tools, core_count): lets a caller
    # (e.g. the agent runtime) supply its own filtered/precomputed tool pool
    # without the engine reaching into chat-specific tool_pool/tool_partition
    # modules. Agents and cron set it; None uses _assemble_round_tools.
    tool_catalog: Callable[[], tuple[list[dict], int | None]] | None = None
    # What an agent run may execute (server.agents.tool_access.ToolScope): the
    # tool batch refuses every other name. None (every other turn): unscoped.
    tool_scope: Any = None
    # The monotonic time this turn must start its last round by (its soft
    # time limit), set by run_turn at every round start; None: no limit. A
    # blocking wait that is not child-agent waiting never runs past it
    # (server/tasks/wait.py::WaitBounds).
    wait_deadline: float | None = None
    # Set by run_turn when the soft time limit forces the last round. A turn
    # that ends with this unset ended by itself, however late its answer came
    # (server/agents/run_result.py reads it for the run's stop reason).
    deadline_forced: bool = False

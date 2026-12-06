"""What an agent run may execute, and what each of its rounds is offered.

Two layers, the split Claude Code uses for subagents: the tool list decides
what the model is shown, and a check at execution decides what runs. Agents
used to have only the first. Their array was built once from the chat core
set plus the session's activations and then filtered by the agent's config,
and nothing checked a name before it ran. A model emits names it read
elsewhere (the deferred-tool index, a ToolSearch result, its brief, a file
it opened), and agents approve their own [WS_APPROVAL] gates, so a read-only
agent could write. Field case: a run offered four tools ran ToolSearch,
then tools it found there, and saved a file it was never meant to write.

ENTITLED, fixed for the run: the agent's catalog (the chat catalog with the
Ultracode switch off, so never the Workflow tools, plus the agent runtime
tools, delegation stripped at the depth limit) through its own filters (allowed_tools, read_only). The tool executor
refuses every other name, and ToolSearch finds nothing outside it. A call to
an entitled tool that is not offered yet still runs, as in chat: the boundary
is the entitlement, not the loading step.

OFFERED, fixed for the run (a run is one turn, and its tools array never
changes inside a turn: server/chat/tool_pool.fixed_for_turn): a whitelisted
agent gets its whole list. A whitelist is short and complete by construction,
and deferral would leave it without the tools it exists to use (ToolSearch
is not on its list). Any other agent gets the core set,
the parent session's activations and its own, and the deferred index lists
the rest. A tool it loads with ToolSearch is called in the same run through
the dispatcher (UseTool, a core tool; GPT agents can only call tools they
were offered), and the load lands in its own activation set, so a resumed
run is offered it and the parent chat's tools array is left alone.

The rules are fixed for the run; the catalog they apply to is read again each
round, so an MCP server that connects mid-run is available to the agent from
its next round through the dispatcher, through the same filters. A dispatcher
call is judged by the tool it names (server/tool_executor.py): an agent
reaches nothing through it that it could not call directly. An agent started from a plan-mode
turn or by a read-only agent runs read-only (read_only_scope, applied in
run_agent), and so does anything it starts or resumes. Refused calls
count: REFUSAL_STREAK_LIMIT of them in a row, the executor's scope refusals
and the loop guard's alike, make the agent's next round its last, so a model
that keeps calling what it may not run answers with what it has instead of
spending its whole budget.
"""

import contextvars
from dataclasses import dataclass

from server.agents.config import AgentConfig, filter_tools_for_agent

# True while the code running may only read: a tool call of a plan-mode turn
# (set by the tool executor around each call) or anything a read-only agent
# runs (set by run_agent for the agent's whole run). It only ever turns on
# down a chain, never off. asyncio tasks copy the context when they are
# created, so an agent started under it (a detached one, a resume through
# SendMessage.agent) still sees it, while the post-turn memory hooks, started by
# the runner, never do.
read_only_scope: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "read_only_scope", default=False
)

REFUSAL_STREAK_LIMIT = 3


def started_read_only() -> bool:
    """True when the running code belongs to a plan-mode turn or a read-only
    agent, so an agent it starts must be read-only too."""
    return read_only_scope.get()


# Tools that run other agents and return once they finish: Agent (blocking;
# a background one returns at once) and Skill.run (a skill with context: fork;
# called by its own name, server/skill_invoke.py::runs_in_agent), and the
# blocking waits Job.wait and Workflow.wait (server/tasks/wait.py). Each agent
# they start or wait on runs on its own round and time limits, so the time the
# caller spends waiting on them does not use the caller's own time
# (ToolScope.waited).
WAITS_ON_AGENTS = frozenset({"Agent", "Skill.run", "Job.wait", "Workflow.wait"})


@dataclass
class ToolScope:
    """What one agent run may execute. The tool executor refuses any name
    outside ``permitted``; tool_router bounds ToolSearch to it.
    ``permitted`` is refreshed each round
    (AgentToolAccess.offered). ``budget`` is the run's live budget
    (server.agents.extensions): REFUSAL_STREAK_LIMIT refused calls in a row
    set its "finish" flag, which the runner reads at the next round start, and
    the time spent waiting on child agents adds up in its "waited" total.
    While such a wait runs, "waiting" counts it, so the watchdog of the hard
    deadline (server/agents/run_clock.py) does not take the wait for the
    run's own time."""

    permitted: frozenset[str]
    budget: dict | None = None
    refused_in_a_row: int = 0

    def refused(self) -> None:
        self.refused_in_a_row += 1
        if self.budget is not None and self.refused_in_a_row >= REFUSAL_STREAK_LIMIT:
            self.budget["finish"] = True

    def ran(self) -> None:
        self.refused_in_a_row = 0

    def begin_wait(self) -> None:
        if self.budget is not None:
            self.budget["waiting"] = int(self.budget.get("waiting") or 0) + 1

    def waited(self, seconds: float) -> None:
        """End a wait that ``begin_wait`` started; it took ``seconds``."""
        if self.budget is not None:
            self.budget["waiting"] = max(0, int(self.budget.get("waiting") or 0) - 1)
            self.budget["waited"] = float(self.budget.get("waited") or 0.0) + max(0.0, seconds)


def _first_of_each_name(tools: list[dict]) -> list[dict]:
    # MCP servers and plugins may contribute duplicate names, and Bedrock
    # rejects a request whose tool names are not unique.
    seen: set[str] = set()
    out: list[dict] = []
    for tool in tools:
        if tool["name"] not in seen:
            seen.add(tool["name"])
            out.append(tool)
    return out


class AgentToolAccess:
    """The entitlement of one agent run and the tools each round offers."""

    def __init__(
        self,
        config: AgentConfig,
        *,
        agent_id: str,
        depth: int,
        session_id: str,
        budget: dict | None = None,
    ):
        from server.infrastructure.feature_flags import is_enabled

        self._config = config
        self._agent_id = agent_id
        self._depth = depth
        self._session_id = session_id
        self._progressive = (
            config.allowed_tools is None and bool(session_id) and is_enabled("progressive_tools")
        )
        self.scope = ToolScope(permitted=frozenset(), budget=budget)
        self.refresh()

    def refresh(self) -> None:
        """Read the catalog again and apply the run's rules to it: the
        entitlement and the offered set follow the tools that exist now (an
        MCP server connected or removed mid-run), never the rules."""
        from server.agents.tools import (
            get_agent_runtime_tools,
            strip_delegation_tools_at_depth_limit,
        )
        from server.chat.tool_partition import core_names
        from server.chat.tool_pool import assemble_definitions
        from server.tool_surface import name_of

        # The rules of an agent type name tool ids, so they apply to the
        # definitions; offered() shows the agent the surface of what is
        # left (server/tool_surface.py).
        config, agent_id, depth = self._config, self._agent_id, self._depth
        catalog = assemble_definitions()
        in_catalog = {t["name"] for t in catalog}
        core = core_names(chat=False)
        # A name in both lists keeps the chat's schema when it is core
        # (Agent) and the runtime's otherwise
        # (SendMessage.agent), as the agent pool always has.
        runtime = [
            t
            for t in get_agent_runtime_tools(agent_id, depth)
            if not (name_of(t["name"]) in core and t["name"] in in_catalog)
        ]
        runtime_names = {t["name"] for t in runtime}
        catalog = [t for t in catalog if t["name"] not in runtime_names]

        def entitled(tools: list[dict]) -> list[dict]:
            stripped = strip_delegation_tools_at_depth_limit(tools, depth)
            return _first_of_each_name(filter_tools_for_agent(stripped, config))

        self._catalog = entitled(catalog)
        # The agent runtime tools (messaging) are offered every
        # round, never deferred.
        self._runtime = entitled(runtime)
        self.scope.permitted = frozenset(t["name"] for t in [*self._catalog, *self._runtime])

    def offered(self) -> list[dict]:
        """This round's tools array: every entitled tool when nothing is
        deferred, else the core set, then the runtime tools. Refreshes the
        entitlement first."""
        self.refresh()
        from server.chat.tool_partition import core_names
        from server.tool_inputs import ToolCatalog
        from server.tool_surface import surface_names, to_surface

        tools = to_surface([*self._catalog, *self._runtime])
        if not self._progressive:
            return tools
        always = core_names(chat=False) | surface_names(t["name"] for t in self._runtime)
        return ToolCatalog([t for t in tools if t["name"] in always], available=tools)

    def deferred_index(self, *, dispatcher: bool = True) -> str:
        """The system-prompt index of entitled tools not offered yet, or ""
        when there are none or the agent is not offered ToolSearch, the only
        way to load them. ``dispatcher`` says how the agent's model calls a
        found tool (tool_dispatch.uses_dispatcher)."""
        from server.chat.tool_index import build_deferred_index

        tools = self.offered()
        offered = {t["name"] for t in tools}
        if "ToolSearch" not in offered:
            return ""
        every = tools.available if hasattr(tools, "available") else tools
        return build_deferred_index(
            [t for t in every if t["name"] not in offered], dispatcher=dispatcher
        )

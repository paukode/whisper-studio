"""
The tools every agent run gets in addition to its catalog: SendMessage and,
below the depth limit, Agent. Both are chat tools as well, with one schema.
"""

# One Agent and one SendMessage schema for the chat and for agents
# (server/agent_tools/schemas.py).
from server.agent_tools.schemas import SEND_MESSAGE_TOOL, SPAWN_AGENT_TOOL
from server.agents.config import MAX_AGENT_DEPTH


def get_agent_runtime_tools(agent_id: str, depth: int) -> list[dict]:
    """Get tools available inside the agent runtime.

    Messages to an agent reach it through its inbox at the start of each
    round (server/agents/inbox.py), so there is no tool to read them. Agent
    is only available below MAX_AGENT_DEPTH: agents nest at most that many
    levels under the chat.
    """
    tools = [SEND_MESSAGE_TOOL]
    if depth < MAX_AGENT_DEPTH:
        tools.append(SPAWN_AGENT_TOOL)
    return tools


# Tool names that let an agent delegate to further agents. Agent is also a
# top-level chat tool, so it arrives in a fresh agent's base pool
# unconditionally, before get_agent_runtime_tools' own depth gate ever runs.
DELEGATION_TOOL_NAMES = ("Agent",)


def strip_delegation_tools_at_depth_limit(tools: list[dict], depth: int) -> list[dict]:
    """Remove delegation tools once nesting is at the recursion limit.

    get_agent_runtime_tools already omits SPAWN_AGENT_TOOL at MAX_AGENT_DEPTH, but
    that only stops it being ADDED — a tool already present in the base pool
    (assembled from the same catalog interactive chat uses, which carries
    Agent unconditionally) stays there regardless. This
    is the actual enforcement: strip it once depth is at the limit, so a
    deeply-nested agent doesn't see delegation as an option at all. run_agent's
    depth check still hard-fails a call that gets through some other way.
    """
    if depth < MAX_AGENT_DEPTH:
        return tools
    return [t for t in tools if t["name"] not in DELEGATION_TOOL_NAMES]

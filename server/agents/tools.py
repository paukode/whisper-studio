"""
Agent-specific tool definitions — tools available inside the agent runtime.

These tools are added to the agent's tool pool and handled inline by the runtime.
They are NOT added to the main chat tool pool (except Agent and SendMessage.agent
which are also exposed at the top level).
"""

# One Agent schema for the chat and for agents (server/agent_tools/schemas.py).
from server.agent_tools.schemas import SPAWN_AGENT_TOOL
from server.agents.config import MAX_AGENT_DEPTH

SEND_MESSAGE_TOOL = {
    "name": "SendMessage.agent",
    "description": (
        "Send a message to another agent by its ID or name. Use broadcast=true to send to all agents. "
        "Messages are delivered to the agent's mailbox and read at the start of their next turn."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "to_agent_id": {
                "type": "string",
                "description": "Target agent: its ID (from ListAgents or an Agent result), or the name it was started with",
            },
            "content": {
                "type": "string",
                "description": "Message content",
            },
            "broadcast": {
                "type": "boolean",
                "description": "If true, send to all agents in the session",
            },
        },
        "required": ["content"],
    },
}

LIST_AGENTS_TOOL = {
    "name": "ListAgents",
    "description": "List all active agents in the current session with their IDs, types, and status.",
    "input_schema": {
        "type": "object",
        "properties": {},
        "required": [],
    },
}

RECEIVE_MESSAGES_TOOL = {
    "name": "receive_messages",
    "description": "Check and retrieve pending messages from other agents.",
    "input_schema": {
        "type": "object",
        "properties": {},
        "required": [],
    },
}


def get_agent_runtime_tools(agent_id: str, depth: int) -> list[dict]:
    """Get tools available inside the agent runtime.

    These are injected into the agent's tool pool in addition to workspace/skill tools.
    Agent is only available below MAX_AGENT_DEPTH: agents nest at most that
    many levels under the chat.
    """
    tools = [LIST_AGENTS_TOOL, RECEIVE_MESSAGES_TOOL, SEND_MESSAGE_TOOL]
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

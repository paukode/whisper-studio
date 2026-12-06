"""Tool schemas surfaced to the model, plus the aggregate ``AGENT_TOOLS`` list.

Data only, no side effects (the parts of an agent's brief come from
server/agents/brief.py). The executors that back these live in
sibling modules (config_tools, skill_tools, mcp_tools, search_tools, spawn)
and are dispatched by server/tool_router.py.
"""

from server.agents.brief import BRIEF_GUIDE, BRIEF_PROPERTIES, BRIEF_REQUIRED
from server.tasks.agents import DETACHED_CONCURRENCY

# ── Config tools ──────────────────────────────────────────────────────────────

CONFIG_GET_TOOL = {
    "name": "Config.get",
    "description": "Read one or more Whisper Studio config values (e.g. default_chat_model, bedrock_region, permission_mode). Call with no keys to list all.",
    "input_schema": {
        "type": "object",
        "properties": {
            "keys": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Config keys to read. Empty = return all.",
            },
        },
        "required": [],
    },
}

CONFIG_SET_TOOL = {
    "name": "Config.set",
    "description": (
        "Write Whisper Studio config values. Any key in the server DEFAULTS is "
        'accepted; unknown keys are ignored and returned under "ignored". Common '
        "keys: bedrock_region, default_chat_model, "
        "permission_mode, plus config-only settings with no UI: auto_mode_allow, "
        "auto_mode_soft_deny, auto_mode_environment, permission_explainer_enabled, "
        "cron_timezone."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "updates": {
                "type": "object",
                "description": "Key-value pairs to update in config",
            },
        },
        "required": ["updates"],
    },
}

# ── Skill invoke tool ─────────────────────────────────────────────────────────

SKILL_INVOKE_TOOL = {
    "name": "Skill.run",
    "description": (
        "Run one of the user's skills by name. Its instructions come back as the tool "
        "result: follow them. A skill whose file says context: fork runs in an agent "
        "instead, and its report comes back."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "skill_name": {
                "type": "string",
                "description": "Name of the skill to invoke",
            },
            "input": {
                "type": "string",
                "description": "Input/question to pass to the skill",
            },
        },
        "required": ["skill_name", "input"],
    },
}

SKILL_LIST_TOOL = {
    "name": "Skill.list",
    "description": "List all available Whisper skills with their names and descriptions.",
    "input_schema": {
        "type": "object",
        "properties": {},
        "required": [],
    },
}

SKILL_MANAGE_TOOL = {
    "name": "SkillManage",
    "description": (
        "Create, read and maintain your own skills (procedural memory: how to do a class "
        "of task the way this user wants). Actions: view (SKILL.md text and file list), "
        "create (new folder skill from description + content), patch (replace one unique "
        "old_text with new_text), append (add content at the end), write_file / "
        "remove_file (a support file under references/, scripts/, templates/ or assets/), "
        "delete (only skills you created). Always view before patching. Prefer patching an "
        "existing skill over creating a new one; name new skills at the class level "
        "(deploy_staging, weekly_report), never after today's task. Write procedure first, "
        "pitfalls as imperative rules with a one-clause why, no ticket numbers or dates."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": [
                    "view",
                    "create",
                    "patch",
                    "append",
                    "write_file",
                    "remove_file",
                    "delete",
                ],
            },
            "name": {
                "type": "string",
                "description": "Skill name: letters and digits, with dashes between the words (my-skill)",
            },
            "description": {
                "type": "string",
                "description": "create: one line, at most 200 chars; it becomes the index entry",
            },
            "content": {
                "type": "string",
                "description": "create/append: markdown body; write_file: the file's text",
            },
            "triggers": {
                "type": "array",
                "items": {"type": "string"},
                "description": "create: optional trigger phrases",
            },
            "old_text": {
                "type": "string",
                "description": "patch: exact unique substring to replace",
            },
            "new_text": {"type": "string", "description": "patch: replacement text (may be empty)"},
            "path": {
                "type": "string",
                "description": "write_file/remove_file: skill-relative path, e.g. references/api.md",
            },
        },
        "required": ["action", "name"],
    },
}

SESSION_SEARCH_TOOL = {
    "name": "SessionSearch",
    "description": (
        "Search this user's past chat sessions (and this session's own stored history, "
        "including turns that were compacted away) by full text, then read the actual "
        "messages. No arguments: browse recent sessions. query: find sessions whose "
        'messages match (FTS5 syntax: plain words are ANDed, "quoted phrase", OR, NOT, '
        "prefix*); the top result includes the messages around its match. session_id + "
        "around_index: scroll a window of messages around an index. session_id alone: read "
        "the session (head and tail when long). Use it when the user refers to an earlier "
        "conversation ('we discussed', 'last time', 'as I said') or when context from this "
        "session was summarized, before asking them to repeat themselves."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Full-text query"},
            "session_id": {
                "type": "string",
                "description": "Restrict to, scroll, or read one session",
            },
            "around_index": {
                "type": "integer",
                "description": "Message index to center a scroll window on (from a result's msg_index)",
            },
            "window": {
                "type": "integer",
                "description": "Messages on each side when scrolling (default 5)",
            },
            "limit": {
                "type": "integer",
                "description": "Max sessions for discovery or browse (default 5)",
            },
            "include_tool_output": {
                "type": "boolean",
                "description": (
                    "Also search tool result payloads (file dumps, command output). Off by "
                    "default: they are noisy. Turn on when looking for something a tool printed."
                ),
            },
        },
        "required": [],
    },
}

# ── Notify user (BriefTool equivalent) ───────────────────────────────────────

NOTIFY_USER_TOOL = {
    "name": "Notify",
    "description": (
        "Send a proactive formatted message card to the user. Use this when you want to "
        "surface something important the user hasn't asked for: task completion, a blocker "
        "you hit, a key finding, or a progress update while working in the background. "
        "Supports markdown formatting."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "message": {
                "type": "string",
                "description": "The message content. Supports markdown.",
            },
            "status": {
                "type": "string",
                "enum": ["normal", "success", "warning", "error"],
                "description": "Visual style: normal (default), success (green), warning (amber), error (red)",
            },
            "title": {
                "type": "string",
                "description": "Optional short title for the notification card",
            },
        },
        "required": ["message"],
    },
}

# ── MCP resource tools ────────────────────────────────────────────────────────

LIST_MCP_RESOURCES_TOOL = {
    "name": "McpResources.list",
    "description": (
        "List available resources from all connected MCP servers. "
        "Resources are data endpoints you can read with McpResources (action read)."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "server": {
                "type": "string",
                "description": "Optional: filter by MCP server name",
            },
        },
        "required": [],
    },
}

READ_MCP_RESOURCE_TOOL = {
    "name": "McpResources.read",
    "description": "Read the content of a specific MCP resource by server name and URI.",
    "input_schema": {
        "type": "object",
        "properties": {
            "server": {
                "type": "string",
                "description": "MCP server name",
            },
            "uri": {
                "type": "string",
                "description": "Resource URI (from McpResources (action list))",
            },
        },
        "required": ["server", "uri"],
    },
}

# ── ToolSearch tool ───────────────────────────────────────────────────────────

TOOL_SEARCH_TOOL = {
    "name": "ToolSearch",
    "description": (
        "Search the FULL tool catalog, including the tools listed under "
        "'Additional tools (not loaded)' in your instructions. Each match "
        "is then yours to call: your instructions say how. "
        "Use 'select:name1,name2' for exact tools by name, or plain "
        "keywords to discover by capability. One search returns up to 5 tools."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": (
                    "Keywords to search for (e.g. 'notebook', 'cron schedule', "
                    "'browser preview'), or 'select:tool_a,tool_b' for exact names"
                ),
            },
            "max_results": {
                "type": "integer",
                "description": "Maximum results to return (default 8)",
            },
        },
        "required": ["query"],
    },
}

# ── Agent tools (spawn, messaging) ───────────────────────────────────────────

SPAWN_AGENT_TOOL = {
    "name": "Agent",
    "description": (
        "Start an agent for a subtask. It runs its own tool loop on this chat's model and "
        "returns a report. " + BRIEF_GUIDE + " Built-in agent types, with what each brief needs:\n"
        "- general (the default): all tools, for a change or task of several steps. "
        "Say what done looks like.\n"
        "- explore: read-only research in the project, in documentation and on the "
        "web, with paths and URLs. Say the depth: quick, medium or very thorough.\n"
        "- plan: read-only, writes an implementation plan (ordered steps, risks, checks, "
        "critical files). Give the requirements and any perspective to apply, such as "
        "the smallest change.\n"
        "- verify: runs the build, the tests and the changed code, and cannot edit "
        "files or start agents. Give the original task, the changed files and how to "
        "run them. Its report ends with VERDICT: PASS, FAIL or PARTIAL.\n"
        "- review: reads a change against its task and reports each defect with "
        "file:line and the input that makes it fail; it cannot edit files. Use it for "
        "a change of several files or a risky area, not for a small edit. Give the task "
        "and the changed files or the diff range. Its report ends with ISSUES: <n>.\n"
        "An agent file adds a type: ~/.whisper/agents/<name>.md for every project, or "
        ".whisper/agents/<name>.md in the project. A type name that no file and no "
        "built-in type has is refused. For independent parts of a task, start several "
        "agents in one reply with background true. The app runs "
        f"{DETACHED_CONCURRENCY} background agents at a time, across all chats: the "
        "others wait as pending and start when one ends. Each reports back when it ends."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            **BRIEF_PROPERTIES,
            "agent_type": {
                "type": "string",
                "description": "The agent type: a built-in type or an agent file's name. Default: general.",
            },
            "background": {
                "type": "boolean",
                "description": (
                    "Run in the background instead of blocking this turn: the call returns "
                    "a task_id at once, and the report comes back in a later turn on its own "
                    "(do not poll; Job (action wait) blocks until it ends). A background "
                    "agent this chat starts asks the user with an approval card in this "
                    "chat when a call needs one. A background agent of a scheduled or "
                    "headless run is read-only unless isolation is worktree. Default false."
                ),
            },
            "isolation": {
                "type": "string",
                "enum": ["none", "worktree"],
                "description": (
                    "'worktree' gives the agent its own git worktree, so parallel agents "
                    "can write without collisions. "
                    "When the agent ends, its changes are applied UNCOMMITTED to the "
                    "working tree of the branch it started from and the worktree is "
                    "removed; on a conflict or a failed run the worktree is kept and the "
                    "notes of the result say where. Default none."
                ),
            },
            "name": {
                "type": "string",
                "description": (
                    "A short name for the agent: it is the title of the agent's row, and "
                    "SendMessage (action agent) can address the agent by it."
                ),
            },
            "fork": {
                "type": "boolean",
                "description": (
                    "true: the agent starts with this conversation (the same instructions, "
                    "tools and history) instead of only the brief, so the brief can be "
                    "short. Use it for a side task that needs what this conversation "
                    "knows. Leave agent_type out. A fork cannot start a fork. Default false."
                ),
            },
        },
        "required": list(BRIEF_REQUIRED),
    },
}

SEND_MESSAGE_TOOL = {
    "name": "SendMessage.agent",
    "description": (
        "Send a message to another agent by its ID or name, or broadcast to all agents. "
        "A running agent reads it at the start of its next round; an agent that ended "
        "resumes with its context and reads it. The reply gives the message id; the "
        "notes of the agent's result say when it read it. Job (action list) lists the agents."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "to_agent_id": {
                "type": "string",
                "description": "Target agent: its ID, or the name it was started with",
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

LIST_SESSIONS_TOOL = {
    "name": "ListSessions",
    "description": (
        "List this user's other chat sessions (separate conversations/tabs, not "
        "agents within this one) with their IDs and titles. Use this to find a "
        "target for SendMessage (action session)."
    ),
    "input_schema": {
        "type": "object",
        "properties": {},
        "required": [],
    },
}

SEND_SESSION_MESSAGE_TOOL = {
    "name": "SendMessage.session",
    "description": (
        "Send a short text message to another chat session (found via "
        "ListSessions) — a finding, a status, or an answer another session is "
        "blocked on. Never conversation history or files, just this text. The "
        "receiving session sees it labeled with this session's name and can "
        "reply the same way."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "to_session_id": {
                "type": "string",
                "description": "Target session ID, from ListSessions",
            },
            "content": {
                "type": "string",
                "description": "Message text",
            },
        },
        "required": ["to_session_id", "content"],
    },
}

# ── All agent tools ───────────────────────────────────────────────────────────

AGENT_TOOLS = [
    CONFIG_GET_TOOL,
    CONFIG_SET_TOOL,
    SKILL_INVOKE_TOOL,
    SKILL_LIST_TOOL,
    SKILL_MANAGE_TOOL,
    SESSION_SEARCH_TOOL,
    NOTIFY_USER_TOOL,
    LIST_MCP_RESOURCES_TOOL,
    READ_MCP_RESOURCE_TOOL,
    TOOL_SEARCH_TOOL,
    SPAWN_AGENT_TOOL,
    SEND_MESSAGE_TOOL,
    LIST_SESSIONS_TOOL,
    SEND_SESSION_MESSAGE_TOOL,
]

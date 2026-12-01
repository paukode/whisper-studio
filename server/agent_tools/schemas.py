"""Tool schemas surfaced to the model, plus the aggregate ``AGENT_TOOLS`` list.

Pure data — no imports, no side effects. The executors that back these live in
sibling modules (config_tools, skill_tools, mcp_tools, search_tools, spawn,
teams) and are dispatched by server/tool_router.py.
"""

# ── Config tools ──────────────────────────────────────────────────────────────

CONFIG_GET_TOOL = {
    "name": "config_get",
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
    "name": "config_set",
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
    "name": "skill_invoke",
    "description": (
        "Invoke a named Whisper skill by name. Use this to delegate to a specialized skill "
        "mid-conversation."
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
    "name": "skill_list",
    "description": "List all available Whisper skills with their names and descriptions.",
    "input_schema": {
        "type": "object",
        "properties": {},
        "required": [],
    },
}

SKILL_MANAGE_TOOL = {
    "name": "skill_manage",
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
                "description": "Skill name: lowercase letters, digits, '_' or '-' (2-64 chars)",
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
    "name": "session_search",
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
    "name": "notify_user",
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
    "name": "list_mcp_resources",
    "description": (
        "List available resources from all connected MCP servers. "
        "Resources are data endpoints you can read with read_mcp_resource."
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
    "name": "read_mcp_resource",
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
                "description": "Resource URI (from list_mcp_resources)",
            },
        },
        "required": ["server", "uri"],
    },
}

# ── ToolSearch tool ───────────────────────────────────────────────────────────

TOOL_SEARCH_TOOL = {
    "name": "tool_search",
    "description": (
        "Search the FULL tool catalog, including the tools listed under "
        "'Additional tools (not loaded)' in your instructions. Each match "
        "returns its name, description and input_schema. Call a match in "
        "this same turn with use_tool (its name and its arguments); from "
        "your next turn it is in your tool list and you call it directly. "
        "Use 'select:name1,name2' for exact tools by name, or plain "
        "keywords to discover by capability. Up to 5 matches come back with "
        "their schema; further matches are listed by name."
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
            "activate": {
                "type": "boolean",
                "description": "Add the matches to your tool list from the next turn (default true)",
            },
        },
        "required": ["query"],
    },
}

# ── Agent tools (spawn, messaging, teams) ────────────────────────────────────

SPAWN_AGENT_TOOL = {
    "name": "spawn_agent",
    "description": (
        "Spawn an independent agent to handle a subtask with full tool access. "
        "The agent runs a complete tool loop and returns results. Agent types:\n"
        "- general: Full tool access, good for implementation tasks\n"
        "- explore: Read-only, for code search and analysis\n"
        "- plan: Read-only — produces structured implementation plans\n"
        "- verify: Runs tests and checks, returns PASS/FAIL/PARTIAL verdict\n"
        "- coordinator: Orchestrates other agents, no direct file access\n"
        "Any custom type saved under .whisper/agents/<name>.md also works as "
        "agent_type. To define a new type on the fly instead of using a "
        "registered name, pass agent_definition and omit agent_type. A good "
        "ephemeral type can later be saved for reuse with promote_agent_type."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "task": {
                "type": "string",
                "description": (
                    "Self-contained brief for the agent, written for someone "
                    "with no chat context: objective (restated from the user's "
                    "request), scope and inputs, constraints, and the expected "
                    "output format with acceptance criteria"
                ),
            },
            "agent_type": {
                "type": "string",
                "enum": ["general", "explore", "plan", "verify", "coordinator"],
                "description": (
                    "Type of agent to spawn (default: general). Ignored when "
                    "agent_definition is given."
                ),
            },
            "context": {
                "type": "string",
                "description": "Optional context/background for the agent",
            },
            "model": {
                "type": "string",
                "description": (
                    "Optional model override: a chat_models config key (e.g. "
                    "'haiku', 'sonnet', or a tool-capable local model). Set it "
                    "only when the user asked for a specific model: by default "
                    "the agent uses the model the user picked for this chat, "
                    "which is the right choice. An unknown key, or "
                    "an on-device key whose model cannot call tools, falls "
                    "back to the session's model and the result carries a "
                    "model_warning. Default: the session's selected model."
                ),
            },
            "detach": {
                "type": "boolean",
                "description": (
                    "Run in the background instead of blocking this turn: "
                    "returns a task_id immediately, a completion update is "
                    "injected into a later turn (do not poll; task_wait "
                    "blocks until it finishes). Detached agents run READ-ONLY "
                    "unless isolation='worktree' gives them their own copy "
                    "to write into. Default false."
                ),
            },
            "isolation": {
                "type": "string",
                "enum": ["none", "worktree"],
                "description": (
                    "'worktree' gives the agent its own git worktree so "
                    "parallel agents can write without colliding (and lets a "
                    "DETACHED agent write safely). When the agent completes, "
                    "its changes are applied UNCOMMITTED back to the "
                    "originating branch's working tree (visible in git "
                    "status) and the worktree is removed; on conflict or a "
                    "failed run the worktree is kept and the agent's output "
                    "says where. Default none."
                ),
            },
            "agent_definition": {
                "type": "object",
                "description": (
                    "Define a NEW agent type inline instead of a registered "
                    "agent_type name — use when no built-in or custom type "
                    "fits the task's tool needs. Goes through the exact same "
                    "write-tool safety filtering as any other type: if "
                    "neither 'tools' nor 'read_only' is given it defaults to "
                    "a read-only tool pool (the safe default, since nobody "
                    "reviews this definition before it runs)."
                ),
                "properties": {
                    "name": {
                        "type": "string",
                        "description": (
                            "Short identifier (letters/digits/underscore/"
                            "hyphen), e.g. 'pdf_extractor'"
                        ),
                    },
                    "description": {
                        "type": "string",
                        "description": (
                            "One-line purpose, echoed back in the tool result "
                            "and usable by promote_agent_type"
                        ),
                    },
                    "system_prompt": {
                        "type": "string",
                        "description": "The agent's instructions / system prompt",
                    },
                    "tools": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Exact tool names this agent may use (whitelist). "
                            "Omit to use read_only instead."
                        ),
                    },
                    "read_only": {
                        "type": "boolean",
                        "description": (
                            "true = read-only tool pool. Defaults to true "
                            "when neither tools nor read_only is given."
                        ),
                    },
                    "model": {
                        "type": "string",
                        "description": (
                            "Optional default model for this type: a "
                            "chat_models config key (e.g. 'haiku'). Used when "
                            "the top-level model parameter is absent. Set it "
                            "only when the user asked for that model."
                        ),
                    },
                },
                "required": ["name", "description"],
            },
        },
        "required": ["task"],
    },
}

PROMOTE_AGENT_TYPE_TOOL = {
    "name": "promote_agent_type",
    "description": (
        "Save an ephemeral agent type (one used earlier this session via "
        "spawn_agent's agent_definition) as a persistent custom type at "
        ".whisper/agents/<name>.md, so future spawn_agent calls can use it "
        "by name. Re-validates the definition through the same write-tool "
        "safety filtering it went through when it ran."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "name": {
                "type": "string",
                "description": "The ephemeral type's name, as given in agent_definition.name",
            },
            "scope": {
                "type": "string",
                "enum": ["project", "user"],
                "description": (
                    "Where to save it: 'project' (.whisper/agents/ in the "
                    "open workspace, default) or 'user' (applies across every "
                    "project)"
                ),
            },
        },
        "required": ["name"],
    },
}

SEND_MESSAGE_TOOL = {
    "name": "send_message",
    "description": (
        "Send a message to another agent by ID, or broadcast to all agents. "
        "Use list_agents to find agent IDs."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "to_agent_id": {
                "type": "string",
                "description": "Target agent ID",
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
    "name": "list_agents",
    "description": "List all active agents in the current session with their IDs, types, and status.",
    "input_schema": {
        "type": "object",
        "properties": {},
        "required": [],
    },
}

LIST_SESSIONS_TOOL = {
    "name": "list_sessions",
    "description": (
        "List this user's other chat sessions (separate conversations/tabs, not "
        "agents within this one) with their IDs and titles. Use this to find a "
        "target for send_session_message."
    ),
    "input_schema": {
        "type": "object",
        "properties": {},
        "required": [],
    },
}

SEND_SESSION_MESSAGE_TOOL = {
    "name": "send_session_message",
    "description": (
        "Send a short text message to another chat session (found via "
        "list_sessions) — a finding, a status, or an answer another session is "
        "blocked on. Never conversation history or files, just this text. The "
        "receiving session sees it labeled with this session's name and can "
        "reply the same way."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "to_session_id": {
                "type": "string",
                "description": "Target session ID, from list_sessions",
            },
            "content": {
                "type": "string",
                "description": "Message text",
            },
        },
        "required": ["to_session_id", "content"],
    },
}

TEAM_CREATE_TOOL = {
    "name": "team_create",
    "description": (
        "Create a named team of parallel agents for complex multi-part tasks. "
        "Each agent runs with full tool access based on its type. "
        "All agents execute in parallel and results are collected. "
        "Write each agent's task as a self-contained brief: the agent sees "
        "NONE of this conversation, so restate everything it needs."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "team_name": {
                "type": "string",
                "description": "Short name for this team (e.g. 'website-build')",
            },
            "description": {
                "type": "string",
                "description": (
                    "What this team is working on, restating the user's goal "
                    "in one or two sentences"
                ),
            },
            "agents": {
                "type": "array",
                "description": "List of agents to spawn with their individual tasks",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "description": "Agent name"},
                        "task": {
                            "type": "string",
                            "description": (
                                "Self-contained brief for this agent, written for "
                                "someone with no chat context: the objective "
                                "(restated from the user's request), scope and "
                                "inputs, constraints, and the expected output "
                                "format with acceptance criteria"
                            ),
                        },
                        "agent_type": {
                            "type": "string",
                            "enum": ["general", "explore", "plan", "verify"],
                            "description": "Agent type (default: general)",
                        },
                    },
                    "required": ["name", "task"],
                },
            },
        },
        "required": ["team_name", "agents"],
    },
}

TEAM_DELETE_TOOL = {
    "name": "team_delete",
    "description": "Disband a team and clean up resources.",
    "input_schema": {
        "type": "object",
        "properties": {
            "team_id": {"type": "string", "description": "Team ID to disband"},
        },
        "required": ["team_id"],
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
    LIST_AGENTS_TOOL,
    LIST_SESSIONS_TOOL,
    SEND_SESSION_MESSAGE_TOOL,
    TEAM_CREATE_TOOL,
    TEAM_DELETE_TOOL,
    PROMOTE_AGENT_TYPE_TOOL,
]

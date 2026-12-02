"""The tool surface: the names and shapes of the tools a model sees.

The app's handlers, approval cards, read-only rules and activity labels are
keyed by a handler name (``ws_read_file``, ``cron_create``). A model never
sees those names. It sees the surface this module builds from them: one or
two PascalCase words per tool (``Read``, ``Bash``, ``Cron``), with the
variants of one capability as an ``action`` argument instead of a tool each.
The surface is the same for every provider and for on-device models.

Two directions:

- ``to_surface(handlers)`` turns the handler catalog into the catalog a
  request carries (server/chat/tool_pool.py). A surface tool is present when
  at least one of its handlers is. A handler in REMOVED is offered to no
  model. Any other handler this module does not name (an MCP tool, a plugin
  tool, a skill's own tool) passes through under its own name.
- ``to_handler(name, input)`` turns one call back into the handler call it
  stands for. server/tool_dispatch.py applies it at the entry of every tool
  batch and wherever tool calls are read from the conversation, so
  everything after that point sees the handler name and the handler's own
  input, and checks the input against the handler's own schema.

``mention(handler)`` is how prose (a hint, an error, a description) names a
handler to the model.

This module imports nothing from the app but server.tool_inputs.
"""

from __future__ import annotations

import copy
import re
from collections.abc import Callable
from dataclasses import dataclass, field

from server.tool_inputs import ToolInputError

# ── handlers offered to no model ─────────────────────────────────────────────

# Git reads and local branch work: ``git`` through Bash does all of it, and
# the read-only classifier already knows the git reads
# (server/workspace/read_only.py). What each one becomes in prose:
_GIT_THROUGH_BASH = {
    "git_status": "git status",
    "git_diff": "git diff",
    "git_log": "git log",
    "git_show": "git show",
    "git_blame": "git blame",
    "git_branch_list": "git branch",
    "git_stash_list": "git stash list",
    "git_checkout": "git switch",
    "git_create_branch": "git switch -c",
    "git_delete_branch": "git branch -d",
    "git_merge": "git merge",
    "git_stash": "git stash",
    "git_fetch": "git fetch",
}

# Text searches under an LSP name: Grep does the same.
_GREP_INSTEAD = ("lsp_hover", "lsp_references")

# Office and PDF writers: the docx, xlsx, pptx and pdf skills do this work
# with Python.
_OFFICE_SKILL = {
    "create_docx": "docx",
    "create_xlsx": "xlsx",
    "create_pptx": "pptx",
    "create_pdf": "pdf",
    "office_script": "docx, xlsx or pptx",
}

REMOVED: frozenset[str] = frozenset({*_GIT_THROUGH_BASH, *_GREP_INSTEAD, *_OFFICE_SKILL})


# ── surface tool kinds ───────────────────────────────────────────────────────


@dataclass(frozen=True)
class Rename:
    """One handler under a new name, with its own description and schema."""

    name: str
    handler: str

    @property
    def handlers(self) -> tuple[str, ...]:
        return (self.handler,)


@dataclass(frozen=True)
class Actions:
    """Several handlers as one tool with an ``action`` argument.

    ``actions`` maps each action to its handler. ``fixed`` holds arguments an
    action always sends to its handler; the model does not see them."""

    name: str
    lead: str
    actions: dict[str, str]
    fixed: dict[str, dict] = field(default_factory=dict)

    @property
    def handlers(self) -> tuple[str, ...]:
        return tuple(self.actions.values())


@dataclass(frozen=True)
class Routed:
    """Several handlers as one tool whose input alone says which one runs."""

    name: str
    description: str
    handlers: tuple[str, ...]
    properties: Callable[[dict], dict]
    required: tuple[str, ...]
    route: Callable[[dict], tuple[str, dict]]


def _first_sentence(text: str) -> str:
    text = re.sub(r"^\[[A-Za-z]+\]\s*", "", (text or "").strip())
    match = re.search(r"(?<=[.!?])\s", text)
    return (text[: match.start()] if match else text).strip()


def _props(tool: dict | None) -> dict:
    return copy.deepcopy(((tool or {}).get("input_schema") or {}).get("properties") or {})


# ── routed tools ─────────────────────────────────────────────────────────────


def _write_route(given: dict) -> tuple[str, dict]:
    """An existing file is replaced whole (ws_write_file); anything else is a
    new file (ws_create_file, which also takes a destination outside the
    workspace)."""
    import os

    if not given.get("destination_path"):
        raw = os.path.expanduser(str(given.get("path") or "").strip())
        if raw and not os.path.isabs(raw):
            from server.workspace.state import get_workspace_path

            ws = get_workspace_path()
            raw = os.path.join(ws, raw) if ws else ""
        if raw and os.path.isfile(raw):
            return "ws_write_file", {k: v for k, v in given.items() if k != "destination_path"}
    return "ws_create_file", given


def _write_props(by_name: dict) -> dict:
    props = _props(by_name.get("ws_create_file")) or _props(by_name.get("ws_write_file"))
    if "path" in props:
        props["path"]["description"] = (
            "Path of the file: relative to the connected workspace, or the absolute path "
            "of a scratch file."
        )
    if "content" in props:
        props["content"]["description"] = "The complete content of the file."
    return props


def _skill_route(given: dict) -> tuple[str, dict]:
    if str(given.get("skill_name") or "").strip():
        return "skill_invoke", {"skill_name": given["skill_name"], "input": given.get("input", "")}
    return "skill_list", {}


def _skill_props(by_name: dict) -> dict:
    props = _props(by_name.get("skill_invoke"))
    if "skill_name" in props:
        props["skill_name"]["description"] = (
            "Name of the skill to run. Leave out to list the skills with their descriptions."
        )
    return props


def _visual_route(given: dict) -> tuple[str, dict]:
    has_svg, has_spec = "svg" in given, "spec" in given
    if has_svg == has_spec:
        raise ToolInputError(
            "Visual needs exactly one of `svg` (a hand-drawn diagram) or `spec` (a "
            "Vega-Lite chart of data)."
        )
    return ("create_visual", given) if has_svg else ("create_chart", given)


def _visual_props(by_name: dict) -> dict:
    props = _props(by_name.get("create_chart"))
    props.update(_props(by_name.get("create_visual")))
    if "title" in props:
        props["title"]["description"] = "Short title shown above the visual (sentence case)."
    return props


SURFACE: tuple[Rename | Actions | Routed, ...] = (
    # Files and shell
    Rename("Read", "ws_read_file"),
    Routed(
        "Write",
        (
            "Write a whole file: a new file, or the complete new content of an existing "
            "one. To change part of an existing file use Edit, which sends only the "
            "changed text. Parent folders are created for you. The result is one line "
            "with the path, and you then know the file as you wrote it: do not read it "
            "again to check. May ask the user for approval, depending on the permission "
            "mode. With no workspace connected the file is made in this session's "
            "scratch folder, your working folder. Make a result file only for a file the "
            "user asked for (otherwise the content belongs in your reply); the helper "
            "files of the work go there too. When the user named a place outside the "
            "workspace, pass destination_path resolved from their own words ('in "
            "Downloads' -> '~/Downloads/notes.txt'); the user confirms that exact path on "
            "the approval card."
        ),
        ("ws_create_file", "ws_write_file"),
        _write_props,
        ("path", "content"),
        _write_route,
    ),
    Rename("Edit", "ws_edit_file"),
    Rename("Bash", "ws_run_command"),
    Rename("Grep", "ws_grep"),
    Rename("Glob", "ws_glob"),
    Rename("LS", "ws_list_directory"),
    Rename("DeleteFile", "ws_delete_file"),
    Rename("OpenFolder", "ws_open_folder"),
    Rename("SaveFile", "save_file"),
    Rename("Python", "run_python"),
    Rename("ToolScript", "run_tool_script"),
    Actions(
        "Terminal",
        "The user's visible terminal panel and this chat's persistent interactive terminal.",
        {"run": "terminal_run", "send": "terminal_send", "close": "terminal_close"},
        fixed={"run": {"mode": "visible"}},
    ),
    Actions(
        "Worktree",
        "An isolated git worktree branch for multi-file changes.",
        {"create": "ws_create_worktree", "diff": "ws_diff_worktree", "merge": "ws_merge_worktree"},
    ),
    Rename("NotebookRead", "notebook_read"),
    Rename("NotebookEdit", "notebook_edit"),
    Rename("Diagnostics", "lsp_diagnostics"),
    # Discovery
    Rename("ToolSearch", "tool_search"),
    Rename("UseTool", "use_tool"),
    Routed(
        "Skill",
        (
            "Run one of the user's skills (a saved way to do a class of task), or list "
            "them. With `skill_name` it runs that skill on `input`; with no "
            "`skill_name` it lists every skill with its description."
        ),
        ("skill_invoke", "skill_list"),
        _skill_props,
        (),
        _skill_route,
    ),
    Rename("SkillManage", "skill_manage"),
    # Agents and work tracking
    Rename("Agent", "spawn_agent"),
    Actions(
        "Team",
        "A named team of parallel agents for a task with several independent parts.",
        {"create": "team_create", "delete": "team_delete"},
    ),
    Actions(
        "SendMessage",
        "Send a message to another agent of this session, or to another chat session.",
        {"agent": "send_message", "session": "send_session_message"},
    ),
    Rename("ListAgents", "list_agents"),
    Rename("ListSessions", "list_sessions"),
    Rename("PromoteAgentType", "promote_agent_type"),
    Actions(
        "Tasks",
        (
            "The task list the user sees for a multi-step request. Create every step "
            "of a plan in one round, together with the first real tool call of the "
            "work. Send a status change in the same round as the tool call that does "
            "the next piece of work, never in a round of its own."
        ),
        {
            "create": "task_create",
            "update": "task_update",
            "list": "task_list",
            "get": "task_get",
            "remove": "task_stop",
        },
    ),
    Actions(
        "Job",
        (
            "Background work: a shell command that kept running, a detached agent, or "
            "a workflow run (not the task list). In a chat a finished job reports back "
            "on its own, so do not poll it."
        ),
        {
            "output": "task_output",
            "status": "task_status",
            "wait": "task_wait",
            "stop": "task_cancel",
        },
    ),
    Actions(
        "Workflow",
        "Deterministic multi-agent workflows written as a JS orchestration script.",
        {
            "run": "workflow_run",
            "save": "workflow_save",
            "list": "workflow_list",
            "status": "workflow_status",
            "wait": "workflow_wait",
            "delete": "workflow_delete",
        },
    ),
    Actions(
        "CI",
        "The GitHub Actions runs of a branch.",
        {"watch": "ci_watch", "status": "ci_status", "autofix": "ci_autofix"},
    ),
    Actions(
        "Cron",
        "Scheduled jobs: a prompt that runs on a schedule or once at a set time.",
        {
            "create": "cron_create",
            "list": "cron_list",
            "update": "cron_update",
            "run": "cron_run",
            "delete": "cron_delete",
        },
    ),
    Rename("Sleep", "sleep"),
    # The user
    Rename("AskUser", "ask_user_question"),
    Rename("Notify", "notify_user"),
    Rename("Remember", "rules_write"),
    Actions(
        "Memory",
        "The memory store: notes kept across sessions, in a global and a project tier.",
        {
            "read": "memory_read",
            "write": "memory_write",
            "list": "memory_list",
            "delete": "memory_delete",
        },
    ),
    Actions(
        "Config",
        "Whisper Studio's own settings.",
        {"get": "config_get", "set": "config_set"},
    ),
    Rename("Plan", "create_plan"),
    # Visuals and deliverables
    Routed(
        "Visual",
        (
            "Show a picture inline in the chat, with buttons to download it as SVG or "
            "PNG and to copy it. Send `svg` for a hand-drawn diagram (architecture, "
            "flow, comparison, timeline, state machine, sequence) whenever an "
            "explanation lands better as a picture; prefer it over ASCII art. Send "
            "`spec` (Vega-Lite v6, data inline) to chart real data. Exactly one of the "
            "two. Colours and fonts come from the app theme."
        ),
        ("create_visual", "create_chart"),
        _visual_props,
        ("title",),
        _visual_route,
    ),
    Actions(
        "Artifact",
        "A self-contained HTML deliverable shown as a card in the chat.",
        {
            "create": "create_artifact",
            "build": "create_program",
            "read": "read_artifact",
            "edit": "edit_artifact",
        },
    ),
    Rename("InspectDocument", "inspect_document"),
    Rename("AnalyzeDocument", "analyze_document"),
    Rename("SummarizeTranscript", "summarize_transcript"),
    # Search and the web
    Rename("SemanticSearch", "workspace_semantic_search"),
    Rename("GraphQuery", "workspace_graph_query"),
    Rename("SessionSearch", "session_search"),
    Rename("WebFetch", "web_fetch"),
    Rename("WebSearch", "web_search"),
    Actions(
        "McpResources",
        "Resources that connected MCP servers publish.",
        {"list": "list_mcp_resources", "read": "read_mcp_resource"},
    ),
    # Git, GitHub, AWS
    Actions(
        "Git",
        (
            "Git steps that carry an approval card or a secret scan. Everything else "
            "in git (status, diff, log, branch, switch, merge, stash, fetch) goes "
            "through Bash."
        ),
        {
            "commit": "git_add_commit",
            "push": "git_push",
            "pull": "git_pull",
            "push_pr": "git_push_pr",
            "clone": "git_clone",
        },
    ),
    Actions(
        "GitHub",
        "GitHub through the user's authenticated gh.",
        {"run": "github", "api_read": "github_api", "api_write": "github_api_write"},
    ),
    Rename("ActionsSetup", "github_actions"),
    Rename("AwsRead", "aws_boto3"),
    Rename("AwsCli", "aws_cli"),
    Rename("VerifyChange", "verify_change"),
    # The live preview
    Actions(
        "Preview",
        "The dev server of a live preview session, shown in the Live pane.",
        {
            "start": "preview_start",
            "stop": "preview_stop",
            "list": "preview_list",
            "logs": "preview_logs",
        },
    ),
    Actions(
        "Browser",
        "The page of a live preview session: drive it and read what it shows.",
        {
            "navigate": "preview_navigate",
            "click": "preview_click",
            "fill": "preview_fill",
            "eval": "preview_eval",
            "inspect": "preview_inspect",
            "screenshot": "preview_screenshot",
            "snapshot": "preview_snapshot",
            "console": "preview_console_logs",
            "network": "preview_network",
            "resize": "preview_resize",
        },
    ),
)

_BY_NAME: dict[str, Rename | Actions | Routed] = {spec.name: spec for spec in SURFACE}

# handler -> (surface tool, action or None)
_OF_HANDLER: dict[str, tuple[str, str | None]] = {}
for _spec in SURFACE:
    if isinstance(_spec, Actions):
        for _action, _handler in _spec.actions.items():
            _OF_HANDLER[_handler] = (_spec.name, _action)
    else:
        for _handler in _spec.handlers:
            _OF_HANDLER[_handler] = (_spec.name, None)

HANDLER_NAMES: frozenset[str] = frozenset({*_OF_HANDLER, *REMOVED})

# Every action of every merged tool: words a prompt may use that are no tool.
ACTION_NAMES: frozenset[str] = frozenset(
    action for spec in SURFACE if isinstance(spec, Actions) for action in spec.actions
)


# ── handlers -> surface ──────────────────────────────────────────────────────


def _actions_tool(spec: Actions, by_name: dict) -> dict:
    present = {a: h for a, h in spec.actions.items() if h in by_name}
    properties: dict = {}
    texts: dict[str, dict[str, str]] = {}
    for action, handler in present.items():
        hidden = spec.fixed.get(action, {})
        for key, schema in _props(by_name[handler]).items():
            if key in hidden:
                continue
            if key == "action":
                raise ValueError(f"{handler} has its own `action` argument: it cannot be merged")
            texts.setdefault(key, {})[action] = str(schema.pop("description", "") or "").strip()
            properties.setdefault(key, schema)
    for key, by_action in texts.items():
        said = list(dict.fromkeys(t for t in by_action.values() if t))
        if len(said) > 1:
            # One argument, a different meaning for each action.
            text = " ".join(f"{a}: {t.rstrip('.')}." for a, t in by_action.items() if t)
        else:
            text = said[0] if said else ""
            if len(by_action) < len(present):
                text = f"{text} (action {', '.join(by_action)})".strip()
        if text:
            properties[key]["description"] = text
    needs = []
    for action, handler in present.items():
        hidden = spec.fixed.get(action, {})
        required = [
            r
            for r in ((by_name[handler].get("input_schema") or {}).get("required") or [])
            if r not in hidden
        ]
        about = _first_sentence(by_name[handler].get("description", ""))
        needs.append(f"{action}: {about}" + (f" Needs {', '.join(required)}." if required else ""))
    return {
        "name": spec.name,
        "description": f"{spec.lead} Actions. " + " ".join(f"{n}" for n in needs),
        "input_schema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": list(present),
                    "description": "What to do. Each action takes the arguments named for it.",
                },
                **properties,
            },
            "required": ["action"],
        },
    }


def _surface_tool(spec, by_name: dict) -> dict | None:
    if not any(h in by_name for h in spec.handlers):
        return None
    if isinstance(spec, Rename):
        tool = copy.deepcopy(by_name[spec.handler])
        tool["name"] = spec.name
        tool["description"] = re.sub(r"^\[[A-Za-z]+\]\s*", "", tool.get("description") or "")
        return tool
    if isinstance(spec, Actions):
        return _actions_tool(spec, by_name)
    return {
        "name": spec.name,
        "description": spec.description,
        "input_schema": {
            "type": "object",
            "properties": spec.properties(by_name),
            "required": list(spec.required),
        },
    }


def to_surface(handlers: list[dict]) -> list[dict]:
    """The catalog a model sees for the handler catalog ``handlers``: the
    surface tools in name order, then every handler this module does not
    name, in the order given."""
    by_name = {t["name"]: t for t in handlers}
    tools = [t for t in (_surface_tool(spec, by_name) for spec in SURFACE) if t is not None]
    tools.sort(key=lambda t: t["name"])
    taken = {t["name"] for t in tools}
    for tool in handlers:
        name = tool["name"]
        if name in HANDLER_NAMES or name in taken:
            continue
        taken.add(name)
        tools.append(tool)
    return tools


def surface_names(handler_names) -> frozenset[str]:
    """The surface names of ``handler_names`` (a name this module does not
    know stays as it is; a removed handler has none)."""
    out = set()
    for name in handler_names:
        if name in REMOVED:
            continue
        out.add(_OF_HANDLER[name][0] if name in _OF_HANDLER else name)
    return frozenset(out)


def name_of(handler: str) -> str:
    """The surface tool that carries ``handler`` (itself when it has none)."""
    return _OF_HANDLER[handler][0] if handler in _OF_HANDLER else handler


# The handler a merged tool is shown under while its input is still
# arriving: the action whose input is long enough to watch.
_START_HANDLER = {"Artifact": "create_artifact"}


def start_name(name: str) -> str:
    """The name a call is shown under when it starts, before its input has
    arrived. A renamed tool has one handler. A routed tool shows its first
    handler (Write shows as a new file until the input says otherwise). A
    merged tool shows its own name, since the action is in the input, unless
    _START_HANDLER names the handler to show. The skill_input frame that
    follows always carries the handler that runs."""
    spec = _BY_NAME.get(name)
    if isinstance(spec, Rename):
        return spec.handler
    if isinstance(spec, Routed):
        return spec.handlers[0]
    return _START_HANDLER.get(name, name)


# ── surface -> handler ───────────────────────────────────────────────────────


def is_surface(name: str) -> bool:
    return name in _BY_NAME


def to_handler(name: str, given) -> tuple[str, dict]:
    """The handler call that the surface call ``name(given)`` stands for.

    A name this module does not know is returned as it is (an MCP tool, a
    plugin tool, a skill's own tool). Raises ToolInputError when the call
    names no action of the tool, or the tool cannot tell which handler the
    input is for."""
    spec = _BY_NAME.get(name)
    given = dict(given) if isinstance(given, dict) else {}
    if spec is None:
        return name, given
    if isinstance(spec, Rename):
        return spec.handler, given
    if isinstance(spec, Routed):
        return spec.route(given)
    action = given.pop("action", None)
    if not isinstance(action, str) or action not in spec.actions:
        raise ToolInputError(
            f"{name} needs `action`: one of {', '.join(spec.actions)}."
            + (f" Got {action!r}." if action is not None else "")
        )
    return spec.actions[action], {**given, **spec.fixed.get(action, {})}


# ── prose ────────────────────────────────────────────────────────────────────


def mention(handler: str) -> str:
    """How prose names ``handler`` to a model."""
    if handler in _GIT_THROUGH_BASH:
        return f"Bash (`{_GIT_THROUGH_BASH[handler]}`)"
    if handler in _GREP_INSTEAD:
        return "Grep"
    if handler in _OFFICE_SKILL:
        return f"the {_OFFICE_SKILL[handler]} skill"
    if handler not in _OF_HANDLER:
        return handler
    tool, action = _OF_HANDLER[handler]
    return f"{tool} (action {action})" if action else tool

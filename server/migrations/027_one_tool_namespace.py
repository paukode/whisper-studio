"""One namespace for tool names: stored names follow.

Before this version the server named a tool by a handler name
(``ws_read_file``, ``cron_create``) and the model by a second name. Now a
tool has one id everywhere (server/tool_surface.py): its own name (``Read``),
or the name and the action for one job of a merged tool (``Cron.create``).

This migration rewrites the names that are stored, once:

- ``sessions.chat_history``: the tool rows of the transcript (``toolUse``,
  ``traces``, ``skills``) get the id. A raw ``tool_use`` block gets the call a model
  makes now (``Cron`` with ``action: "create"``), because a provider reads
  it back.
- the journals of agent runs under the storage root (``messages.json``,
  ``events.jsonl``, ``meta.json``), the same way.
- the user's hooks (``hooks.json``): the tool names in each matcher.
- the user's agent types (``agents/*.md``): the names in the frontmatter.

A name of a tool that no longer exists (the git read tools, the Office
writers) stays as it is stored: no tool has that name now, and the transcript
shows it as an unknown tool. This table is the only place that holds the old
names.
"""

import json
import logging
import os
import re
import sqlite3

log = logging.getLogger("whisper-studio")

VERSION = 27
DESCRIPTION = "Rewrite stored tool names to the one tool namespace"

RENAMED = {
    "ws_read_file": "Read",
    "ws_edit_file": "Edit",
    "ws_run_command": "Bash",
    "ws_grep": "Grep",
    "ws_glob": "Glob",
    "ws_list_directory": "LS",
    "ws_delete_file": "DeleteFile",
    "ws_open_folder": "OpenFolder",
    "save_file": "SaveFile",
    "run_python": "Python",
    "run_tool_script": "ToolScript",
    "terminal_run": "Terminal.run",
    "terminal_send": "Terminal.send",
    "terminal_close": "Terminal.close",
    "ws_create_worktree": "Worktree.create",
    "ws_diff_worktree": "Worktree.diff",
    "ws_merge_worktree": "Worktree.merge",
    "notebook_read": "NotebookRead",
    "notebook_edit": "NotebookEdit",
    "lsp_diagnostics": "Diagnostics",
    "tool_search": "ToolSearch",
    "use_tool": "UseTool",
    "skill_manage": "SkillManage",
    "spawn_agent": "Agent",
    "team_create": "Team.create",
    "team_delete": "Team.delete",
    "send_message": "SendMessage.agent",
    "send_session_message": "SendMessage.session",
    "list_agents": "ListAgents",
    "list_sessions": "ListSessions",
    "promote_agent_type": "PromoteAgentType",
    "task_create": "Tasks.create",
    "task_update": "Tasks.update",
    "task_list": "Tasks.list",
    "task_get": "Tasks.get",
    "task_stop": "Tasks.remove",
    "task_output": "Job.output",
    "task_status": "Job.status",
    "task_wait": "Job.wait",
    "task_cancel": "Job.stop",
    "workflow_run": "Workflow.run",
    "workflow_save": "Workflow.save",
    "workflow_list": "Workflow.list",
    "workflow_status": "Workflow.status",
    "workflow_wait": "Workflow.wait",
    "workflow_delete": "Workflow.delete",
    "ci_watch": "CI.watch",
    "ci_status": "CI.status",
    "ci_autofix": "CI.autofix",
    "cron_create": "Cron.create",
    "cron_list": "Cron.list",
    "cron_update": "Cron.update",
    "cron_run": "Cron.run",
    "cron_delete": "Cron.delete",
    "sleep": "Sleep",
    "ask_user_question": "AskUser",
    "notify_user": "Notify",
    "rules_write": "Remember",
    "memory_read": "Memory.read",
    "memory_write": "Memory.write",
    "memory_list": "Memory.list",
    "memory_delete": "Memory.delete",
    "config_get": "Config.get",
    "config_set": "Config.set",
    "create_plan": "Plan",
    "create_artifact": "Artifact.create",
    "create_program": "Artifact.build",
    "read_artifact": "Artifact.read",
    "edit_artifact": "Artifact.edit",
    "inspect_document": "InspectDocument",
    "analyze_document": "AnalyzeDocument",
    "summarize_transcript": "SummarizeTranscript",
    "workspace_semantic_search": "SemanticSearch",
    "workspace_graph_query": "GraphQuery",
    "session_search": "SessionSearch",
    "web_fetch": "WebFetch",
    "web_search": "WebSearch",
    "list_mcp_resources": "McpResources.list",
    "read_mcp_resource": "McpResources.read",
    "git_add_commit": "Git.commit",
    "git_push": "Git.push",
    "git_pull": "Git.pull",
    "git_push_pr": "Git.push_pr",
    "git_clone": "Git.clone",
    "github": "GitHub.run",
    "github_api": "GitHub.api_read",
    "github_api_write": "GitHub.api_write",
    "github_actions": "ActionsSetup",
    "aws_boto3": "AwsRead",
    "aws_cli": "AwsCli",
    "verify_change": "VerifyChange",
    "preview_start": "Preview.start",
    "preview_stop": "Preview.stop",
    "preview_list": "Preview.list",
    "preview_logs": "Preview.logs",
    "preview_navigate": "Browser.navigate",
    "preview_click": "Browser.click",
    "preview_fill": "Browser.fill",
    "preview_eval": "Browser.eval",
    "preview_inspect": "Browser.inspect",
    "preview_screenshot": "Browser.screenshot",
    "preview_snapshot": "Browser.snapshot",
    "preview_console_logs": "Browser.console",
    "preview_network": "Browser.network",
    "preview_resize": "Browser.resize",
    "ws_create_file": "Write.create",
    "ws_write_file": "Write.replace",
    "skill_invoke": "Skill.run",
    "skill_list": "Skill.list",
    "create_visual": "Visual.diagram",
    "create_chart": "Visual.chart",
}

# Tools whose input alone names the job: the model sends no action.
_NO_ACTION = ("Write", "Skill", "Visual")
# Arguments a job always gets from the app: the model does not send them.
_FIXED = {"Terminal.run": ("mode",)}

_NAME_KEYS = ("toolName", "tool_name", "skill_input", "skill_result")
_LIST_KEYS = ("tools_called", "skills")
# A transcript row lists its tools and its skills in one ``skills`` list. A
# skill of the user may have one of these two names, so there they stay.
_ORDINARY_WORDS = ("sleep", "github")
_WORD = re.compile(
    r"(?<![A-Za-z0-9_.])(" + "|".join(sorted(RENAMED, key=len, reverse=True)) + r")(?![A-Za-z0-9_])"
)


def _as_call(tool_id: str, given) -> tuple[str, object]:
    """The call a model makes for the job ``tool_id``."""
    if "." not in tool_id:
        return tool_id, given
    name, action = tool_id.split(".", 1)
    if name in _NO_ACTION or not isinstance(given, dict):
        return name, given
    hidden = _FIXED.get(tool_id, ())
    return name, {"action": action, **{k: v for k, v in given.items() if k not in hidden}}


def rename_in(node) -> bool:
    """Rewrite every stored tool name inside ``node`` (parsed JSON) in place.
    Returns True when something changed."""
    changed = False
    if isinstance(node, list):
        for item in node:
            changed |= rename_in(item)
        return changed
    if not isinstance(node, dict):
        return False
    name = node.get("name")
    if isinstance(name, str) and name in RENAMED:
        if node.get("type") == "tool_use":
            node["name"], node["input"] = _as_call(RENAMED[name], node.get("input"))
            changed = True
            target = node["input"] if node["name"] == "UseTool" else None
            if isinstance(target, dict) and target.get("name") in RENAMED:
                # The tool a dispatcher call names, and its arguments.
                target["name"], target["arguments"] = _as_call(
                    RENAMED[target["name"]], target.get("arguments") or {}
                )
        elif "input" in node and ("output" in node or "status" in node):
            # A trace row of the transcript.
            node["name"] = RENAMED[name]
            changed = True
    for key in _NAME_KEYS:
        value = node.get(key)
        if isinstance(value, str) and value in RENAMED:
            node[key] = RENAMED[value]
            changed = True
    for key in _LIST_KEYS:
        value = node.get(key)
        keep = _ORDINARY_WORDS if key == "skills" else ()
        if isinstance(value, list):
            renamed = [
                RENAMED.get(v, v) if isinstance(v, str) and v not in keep else v for v in value
            ]
            if renamed != value:
                node[key] = renamed
                changed = True
    for value in node.values():
        if isinstance(value, (dict, list)):
            changed |= rename_in(value)
    return changed


def rename_matcher(matcher: str) -> str:
    """A hook matcher with every old tool name replaced: a name, a list of
    names with ``|``, or a ``/regex/`` (the dot of an id is escaped there)."""
    text = matcher or ""
    if text.startswith("/") and text.endswith("/") and len(text) > 1:
        return _WORD.sub(lambda m: re.escape(RENAMED[m.group(1)]), text)
    return "|".join(RENAMED.get(part.strip(), part) for part in text.split("|"))


def rename_frontmatter(text: str) -> str:
    """An agent type file with the old tool names of its ``tools:`` list
    replaced (a list on one line, or one name on each line). Every other
    line, and the body (the agent's prompt), is the user's own text and
    stays."""
    if not text.startswith("---"):
        return text
    end = text.find("\n---", 3)
    if end < 0:
        return text
    lines, in_tools = [], False
    for line in text[:end].split("\n"):
        key = re.match(r"^(tools\s*:)(.*)$", line)
        item = re.match(r"^(\s*-\s*)(.*)$", line)
        if key:
            in_tools = True
            line = key.group(1) + _rename_names(key.group(2))
        elif in_tools and item:
            line = item.group(1) + _rename_names(item.group(2))
        elif line.strip():
            in_tools = False
        lines.append(line)
    return "\n".join(lines) + text[end:]


def _rename_names(text: str) -> str:
    return re.sub(r"[A-Za-z_][A-Za-z0-9_]*", lambda m: RENAMED.get(m.group(0), m.group(0)), text)


def _rewrite_json_file(path: str) -> None:
    try:
        with open(path, encoding="utf-8") as f:
            raw = f.read()
        if path.endswith(".jsonl"):
            rows, changed = [], False
            for line in raw.splitlines():
                try:
                    row = json.loads(line)
                except ValueError:
                    rows.append(line)
                    continue
                changed |= rename_in(row)
                rows.append(json.dumps(row, ensure_ascii=False))
            out = "\n".join(rows) + ("\n" if raw.endswith("\n") else "")
        else:
            data = json.loads(raw)
            changed = rename_in(data)
            out = json.dumps(data, ensure_ascii=False)
        if changed:
            _replace(path, out)
    except (OSError, ValueError) as exc:
        log.warning("migration 027: left %s as it is: %s", path, exc)


def _replace(path: str, text: str) -> None:
    tmp = f"{path}.migrating"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def _migrate_sessions(conn: sqlite3.Connection) -> None:
    tables = {
        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    if "sessions" not in tables:
        return
    columns = [r[1] for r in conn.execute("PRAGMA table_info(sessions)").fetchall()]
    if "chat_history" not in columns:
        return
    for row in conn.execute("SELECT id, chat_history FROM sessions").fetchall():
        session_id, raw = row[0], row[1]
        try:
            history = json.loads(raw or "[]")
        except ValueError:
            continue
        if rename_in(history):
            conn.execute(
                "UPDATE sessions SET chat_history = ? WHERE id = ?",
                (json.dumps(history, ensure_ascii=False), session_id),
            )


def _migrate_journals(root: str) -> None:
    for folder, _dirs, files in os.walk(os.path.join(root, "agents")):
        for name in files:
            if name in ("messages.json", "events.jsonl", "meta.json"):
                _rewrite_json_file(os.path.join(folder, name))


def _migrate_hooks(path: str) -> None:
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError):
        return
    changed = False

    def visit(node) -> None:
        nonlocal changed
        if isinstance(node, list):
            for item in node:
                visit(item)
        elif isinstance(node, dict):
            for key in ("matcher", "tool"):
                value = node.get(key)
                if isinstance(value, str) and rename_matcher(value) != value:
                    node[key] = rename_matcher(value)
                    changed = True
            for value in node.values():
                visit(value)

    visit(raw)
    if changed:
        try:
            _replace(path, json.dumps(raw, indent=2))
        except OSError as exc:
            log.warning("migration 027: left %s as it is: %s", path, exc)


def _migrate_agent_types(folder: str) -> None:
    try:
        names = [n for n in os.listdir(folder) if n.endswith(".md")]
    except OSError:
        return
    for name in names:
        path = os.path.join(folder, name)
        try:
            with open(path, encoding="utf-8") as f:
                text = f.read()
            renamed = rename_frontmatter(text)
            if renamed != text:
                _replace(path, renamed)
        except OSError as exc:
            log.warning("migration 027: left %s as it is: %s", path, exc)


def migrate(conn: sqlite3.Connection) -> None:
    from server.agents.custom_config import _user_agents_dir
    from server.hooks.config_loader import hooks_path
    from server.infrastructure.paths import storage_root

    _migrate_sessions(conn)
    _migrate_journals(storage_root())
    _migrate_hooks(hooks_path())
    _migrate_agent_types(_user_agents_dir())

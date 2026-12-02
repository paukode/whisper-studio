"""Tool catalogue assembly.

Collect: the union of every tool source (skills, workspace, git, LSP,
notebook, agents, cron, memory, MCP, etc.). The catalogue is deliberately
STABLE across per-turn state (plan mode, grounding, workspace connect or
disconnect): register always, refuse at execution. A tools array that
changes between turns invalidates the prompt-prefix cache, so per-turn
restrictions live in server/tool_executor.py, not here.

Sort and merge: built-ins first (sorted by name), MCP tools next (also
sorted), deduplicated. Bedrock rejects requests with duplicate tool names,
so dedup is mandatory.

``_is_tool_concurrent_safe`` lives here because the tool phase reads it
when it decides whether to run a tool batch in parallel; it keeps the
safety classification next to the catalogue that produced the tool.
"""

from server.agent_tools import AGENT_TOOLS
from server.ask_user import ALL_TOOLS as ASK_USER_TOOLS
from server.cron_scheduler import CRON_TOOLS
from server.documents.tools import DOCUMENT_TOOLS
from server.executors import is_concurrent_safe as _executor_concurrent_safe
from server.executors.tools import CORE_EXECUTOR_TOOLS
from server.git.tools import get_git_tools
from server.lsp import LSP_TOOLS
from server.mcp import mcp_manager
from server.notebook import NOTEBOOK_TOOLS
from server.plans.tools import PLAN_TOOLS
from server.prompt_tools import PROMPT_TOOLS
from server.skills import TOOLS
from server.tasks_tracker import TASK_TOOLS
from server.visuals import VISUAL_TOOLS
from server.workspace import (
    get_global_workspace_tools,
    get_workspace_tools,
    get_workspace_write_tools,
    get_worktree_tools,
)

# Tools known to be concurrent-safe that are not in the executor registry
# (dispatched by server/tool_router.py or by specialized handlers).
_BUILTIN_CONCURRENT_SAFE = {
    "lsp_diagnostics",
    "lsp_hover",
    "lsp_references",
    "task_list",
    "task_get",
    "cron_list",
    "notebook_read",
    "skill_list",
    "tool_search",
    "list_mcp_resources",
    "read_mcp_resource",
    "config_get",
    "list_agents",
    "memory_read",
    "memory_list",
    "session_search",
    "read_artifact",
    # The preview tools that only read (server/preview/router.py runs them
    # with no approval card): each returns what the page or the dev server
    # shows now and changes neither, so several checks of one page run in one
    # round. The ones that drive the page (navigate, click, fill, eval,
    # resize, start, stop) stay serial.
    "preview_list",
    "preview_logs",
    "preview_screenshot",
    "preview_console_logs",
    "preview_network",
    "preview_snapshot",
    "preview_inspect",
}


def _is_tool_concurrent_safe(tool_name: str) -> bool:
    """Check if a tool call is safe for parallel execution.

    Uses executor metadata when available, falls back to built-in set.
    MCP tools are treated as concurrent-safe (they're external read calls).
    The tool batch asks with the real tool name: a dispatcher call is
    resolved before it is grouped (server/tool_executor.py), so it runs in
    parallel exactly when the tool it names does.
    """
    if _executor_concurrent_safe(tool_name):
        return True
    if tool_name in _BUILTIN_CONCURRENT_SAFE:
        return True
    if mcp_manager.is_mcp_tool(tool_name):
        return True
    return False


def assemble_partitioned_pool(
    *,
    session_id: str = "",
    ultracode: bool = False,
    chat: bool = True,
) -> tuple[list[dict], list[dict], int]:
    """(advertised, deferred, core_count) for callers that also need the
    deferred list (the system-prompt index) and the cache-breakpoint count.
    Flag off (or no session): full catalog, nothing deferred. ``chat`` False
    (scheduled tasks and headless turns) leaves
    the chat-only core tools deferred (tool_partition.CHAT_CORE_TOOLS)."""
    catalog = assemble_full_catalog(ultracode=ultracode)
    from server.infrastructure.feature_flags import is_enabled as _ff_enabled

    if not session_id or not _ff_enabled("progressive_tools"):
        return catalog, [], len(catalog)
    from server.chat.tool_partition import partition_pool

    return partition_pool(catalog, chat=chat)


def fixed_for_turn(assemble):
    """Wrap a per-round ``assemble() -> (tools, core_count)`` so the tools
    array of the turn's first round is the array of every round.

    The array is at the front of the request: a tool added or removed mid-turn
    (an MCP server that connects or drops, a plugin switched on) would cost
    the prompt cache for the whole conversation. What exists NOW still comes
    from each call, as the ``available`` definitions the tool batch checks
    names and arguments against, so a tool that appeared mid-turn runs through
    the dispatcher and one that is gone is refused when it is called."""
    from server.tool_inputs import ToolCatalog

    first: list[tuple[list[dict], int | None]] = []

    def catalog() -> tuple[list[dict], int | None]:
        tools, core_count = assemble()
        if not first:
            first.append((list(tools), core_count))
        fixed, fixed_core = first[0]
        available = tools.available if isinstance(tools, ToolCatalog) else list(tools)
        return ToolCatalog(fixed, available=available), fixed_core

    return catalog


def assemble_full_catalog(*, ultracode: bool = False) -> list[dict]:
    """The catalog a model sees: the tool surface (server/tool_surface.py) of
    the handler catalog. Also the single source of truth for tool_search,
    which must see every tool regardless of deferral."""
    from server.tool_surface import to_surface

    return to_surface(assemble_handler_catalog(ultracode=ultracode))


def assemble_handler_catalog(*, ultracode: bool = False) -> list[dict]:
    """Two-step handler assembly: collect, then sort and merge. The result is
    keyed by handler name and never goes to a model as it is.

    Collect: all registered tools from all sources.
    Sort and merge: built-ins sorted, MCP sorted, concatenated, deduplicated.

    This is the PRE-PARTITION catalog: also the single source of truth for
    tool_search, which must see every tool regardless of deferral.
    """
    # Collect the full catalog
    builtin_tools = list(TOOLS)  # skill-based tools
    builtin_tools += CORE_EXECUTOR_TOOLS
    builtin_tools += PROMPT_TOOLS
    builtin_tools += get_global_workspace_tools()
    # git_clone is the one git tool that works WITHOUT a connected workspace
    # (by design, it creates one). Always include it so the assistant can
    # respond to "clone this repo" from a fresh state.
    from server.git.tools import GIT_WRITE_TOOLS

    for t in GIT_WRITE_TOOLS:
        if t["name"] == "git_clone":
            builtin_tools.append(t)
            break
    # Workspace, worktree, git, and GitHub tools are in the catalog
    # UNCONDITIONALLY: the catalog is deliberately independent of whether a
    # workspace is connected right now. Their executors gate at execution
    # ("No workspace connected", "not a git repo", or a folder picker), so a
    # mid-session connect/disconnect no longer rewrites the tools array and
    # invalidates the prompt-prefix cache (register always, refuse at
    # execution). The write-tool variants come last so the workspace schemas
    # win the dedup on shared names.
    builtin_tools += get_workspace_tools()
    builtin_tools += get_worktree_tools()
    builtin_tools += get_git_tools()
    from server.git.gh_tools import get_github_tools

    builtin_tools += get_github_tools()
    builtin_tools += get_workspace_write_tools()
    # Document tools (create_docx/pptx/xlsx/pdf, office_script,
    # inspect_document) follow the same contract as the write tools above:
    # advertised with or without a connected workspace, since each executor
    # answers "no workspace" with its own folder-picker prompt rather than
    # an error.
    builtin_tools += DOCUMENT_TOOLS
    builtin_tools += TASK_TOOLS
    from server.tasks.tools import BACKGROUND_TASK_TOOLS

    builtin_tools += BACKGROUND_TASK_TOOLS
    builtin_tools += PLAN_TOOLS
    builtin_tools += CRON_TOOLS
    builtin_tools += LSP_TOOLS
    builtin_tools += ASK_USER_TOOLS
    # read_artifact / edit_artifact: change a delivered app in place instead of
    # regenerating it. Deferred until an artifact exists (activated by
    # create_artifact and by history replay), discoverable via tool_search.
    from server.artifacts import ARTIFACT_TOOLS

    builtin_tools += ARTIFACT_TOOLS
    builtin_tools += VISUAL_TOOLS
    builtin_tools += NOTEBOOK_TOOLS
    builtin_tools += AGENT_TOOLS
    # The dispatcher: the one fixed tool that calls a tool found mid-turn.
    from server.tool_dispatch import DISPATCH_TOOL

    builtin_tools.append(DISPATCH_TOOL)

    # User plugins: tools contributed by ENABLED plugins whose executors are
    # live in the EXECUTORS registry. Gated on the persisted enabled set inside
    # plugin_tools(), so toggling a plugin off hides its tools on the next turn
    # without a restart. Appended after the built-ins so core schemas win the
    # dedup on any name clash.
    from server.plugins import plugin_tools

    builtin_tools += plugin_tools()

    # Workflow runtime + CI tools surface ONLY in ultracode mode (the real
    # ultracode): CI autofix hands its fix off to the workflow runtime.
    if ultracode:
        from server.ci.tools import CI_TOOLS
        from server.workflows.tools import WORKFLOW_TOOLS

        builtin_tools += WORKFLOW_TOOLS
        builtin_tools += CI_TOOLS

    # Memory tools (feature-flag gated)
    from server.infrastructure.feature_flags import is_enabled as _ff_enabled

    if _ff_enabled("auto_memory"):
        from server.memory.tools import MEMORY_TOOLS

        builtin_tools += MEMORY_TOOLS

    # The user's rules and instructions (server/rules_tools.py): always in
    # the catalog, so "remember this" works in every mode and session.
    from server.rules_tools import RULES_TOOLS

    builtin_tools += RULES_TOOLS

    # Live preview tools: always in the catalog (setup.sh and the app bundle
    # ship Playwright and Chromium). A missing browser is refused when a tool
    # runs (server/preview/router.py), so the catalog never changes with it.
    from server.preview.tools import PREVIEW_TOOLS

    builtin_tools += PREVIEW_TOOLS

    mcp_tools = list(mcp_manager.get_bedrock_tools())

    # Sort each group, concatenate, deduplicate
    builtin_tools.sort(key=lambda t: t["name"])
    mcp_tools.sort(key=lambda t: t["name"])
    combined = builtin_tools + mcp_tools

    # Deduplicate by name: MCP servers may contribute tools that clash with
    # built-ins or with each other. Bedrock rejects non-unique tool names.
    seen = set()
    deduped = []
    for t in combined:
        if t["name"] not in seen:
            seen.add(t["name"])
            deduped.append(t)
    return deduped

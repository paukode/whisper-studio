"""Core/deferred tool partition for progressive disclosure.

Every request carries a curated CORE set of tool schemas and nothing else;
every other tool appears only as a one-line entry in the deferred index. The
model finds such a tool with ToolSearch and calls it by name (a Claude model)
or through UseTool (server/tool_dispatch.py), in that turn and in every later
one.

The array and the index are the same for the whole session. Both sit at the
front of every request, before the conversation, so a tool that joined the
array after it was found cost the prompt cache of the whole conversation at
the start of the next turn. What a session finds or uses therefore never
changes them.

The names here are surface names (server/tool_surface.py): the partition
applies to the catalog a model sees. That catalog is byte-stable across
per-turn state (plan mode, workspace connect or disconnect): restrictions
are enforced at execution time, never by stripping schemas.

The core set follows use. Measured over 5,900 calls of 56 stored sessions
(2026-12-02): the file, shell and search tools, Python, the task list and
the background-job tool carry most calls, so they are core. Tools that were
core and had no or almost no calls (CI, team, notify, semantic search,
sleep) are one ToolSearch away.
"""

import logging

log = logging.getLogger("whisper-studio")

# Curated always-advertised set: the primitives nearly every turn touches,
# the discovery tools themselves (tool_search and use_tool can never be
# deferred: they are the way to every other tool), and the orchestration
# tools ultracode depends on seeing.
CORE_TOOLS: frozenset[str] = frozenset(
    {
        # files, shell, search
        "Read",
        "Write",
        "Edit",
        "Bash",
        "Grep",
        "Glob",
        "LS",
        "Python",
        # discovery and the dispatcher: never deferred
        "ToolSearch",
        "UseTool",
        "Skill",
        # interaction
        "AskUser",
        # the user's rules: "remember this" must never wait behind ToolSearch
        "Remember",
        # visuals: "draw me a diagram" must work on the first turn
        "Visual",
        # the task list the user sees, and background work
        "Tasks",
        "Job",
        # orchestration
        "Agent",
        # the workflow runtime: in the catalog only in ultracode mode, and
        # core when it is there (ultracode's directive names it)
        "Workflow",
    }
)

# Core in a chat turn only. The memory tools are in the catalog only while
# auto_memory is on, so core exactly then: the post-turn learning review
# replays the chat turn's tools array byte for byte
# (server/memory/review_fork.py) and cannot load a deferred tool, so the
# tools it saves with must be advertised. Agents, scheduled tasks and other
# unattended runs have no review fork; there the tools stay one tool_search
# away, so they do not carry their schemas on every request nor write or
# delete memories unasked.
CHAT_CORE_TOOLS: frozenset[str] = frozenset({"Memory"})


def core_names(*, chat: bool = True) -> frozenset[str]:
    """The effective core set: curated constant, the chat-only memory tools
    and skill_manage while skill_self_improvement is on (``chat``), plus
    config extras.

    skill_manage is in the catalog either way (its executor refuses while the
    flag is off); in a chat turn it is core while the flag lets the chat and
    the learning review call it, for the same replay reason as the memory
    tools.

    ``progressive_tools_core_extra`` / ``progressive_tools_defer_extra`` are
    hand-edit-only operator knobs (no UI, not in the example config): lists of
    tool names to force into or out of the always-advertised core set."""
    from server.infrastructure.config import load_config
    from server.infrastructure.feature_flags import is_enabled

    cfg = load_config()
    extra = {str(n) for n in (cfg.get("progressive_tools_core_extra") or [])}
    defer = {str(n) for n in (cfg.get("progressive_tools_defer_extra") or [])}
    if chat and is_enabled("skill_self_improvement"):
        extra.add("SkillManage")
    if chat:
        extra |= CHAT_CORE_TOOLS
    # ToolSearch and the dispatcher are the way to everything else; they
    # can never defer.
    defer -= {"ToolSearch", "UseTool"}
    return (CORE_TOOLS | extra) - defer


def partition_pool(catalog: list[dict], *, chat: bool = True) -> tuple[list[dict], list[dict], int]:
    """Split the full catalog into (advertised, deferred, core_count).

    Advertised is the core set in the catalog's own sorted order, deferred is
    every other tool. Nothing a session does moves a tool from one to the
    other. ``core_count`` is the length of the advertised list: the caching
    layer places a breakpoint on its last tool.
    """
    core = core_names(chat=chat)
    advertised: list[dict] = [t for t in catalog if t["name"] in core]
    core_count = len(advertised)
    deferred = [t for t in catalog if t["name"] not in core]
    from server.tool_inputs import ToolCatalog

    return ToolCatalog(advertised, available=catalog), deferred, core_count

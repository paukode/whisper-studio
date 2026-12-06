"""
Custom agent type definitions.

Besides the hardcoded ``AGENT_TYPES`` table in server/agents/config.py, an
agent type exists only as a file: ``<name>.md`` with YAML frontmatter and a
markdown body (the convention Claude Code uses for ``.claude/agents/*.md``).
Types come from the user folder (``~/.whisper/agents/`` for the app; a dev
checkout keeps ``<repo>/.whisper/agents/``), then the project
(``<workspace>/.whisper/agents/``). A name collision resolves
PROJECT-over-USER, the precedence server/infrastructure/config.py uses for
its PROJECT layer over the USER layer.

SECURITY INVARIANT (do not weaken): every AgentConfig built here goes through
the exact same WRITE_TOOLS / registry-backstop filtering that built-in
AGENT_TYPES entries do (server/agents/config.py:filter_tools_for_agent).
``build_agent_config`` below additionally sanitizes a read_only config's own
allowed_tools whitelist against that same backstop at CONSTRUCTION time,
belt and suspenders around a file-authored input, unlike the trusted,
hardcoded AGENT_TYPES presets. See filter_tools_for_agent's own docstring
for the matching runtime-side half of this fix.
"""

from __future__ import annotations

import logging
import os

from server.agents.config import AgentConfig, _is_write_tool

log = logging.getLogger("whisper-studio")

AGENTS_SUBDIR = os.path.join(".whisper", "agents")

_DEFAULT_MAX_TOKENS = 8192


# ── value coercion helpers ───────────────────────────────────────────────────


def _as_list(value) -> list[str] | None:
    """Accept a YAML list (PyYAML) or a comma-separated string (flat-parser
    fallback, matching server/folder_skills.py's own ``_as_list``)."""
    if value is None:
        return None
    if isinstance(value, list):
        items = [str(v).strip() for v in value if str(v).strip()]
    else:
        items = [v.strip() for v in str(value).split(",") if v.strip()]
    return items or None


def _as_bool_or_none(value) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    s = str(value).strip().lower()
    if s in ("true", "1", "yes", "on"):
        return True
    if s in ("false", "0", "no", "off"):
        return False
    return None


# ── config builder ──────────────────────────────────────────────────────────


def build_agent_config(
    name: str,
    *,
    tools=None,
    read_only=None,
    model: str | None = None,
    system_prompt: str | None = None,
    default_read_only: bool = False,
    description: str | None = None,
    skills=None,
) -> AgentConfig:
    """Build an AgentConfig from a custom type file's fields.

    ``default_read_only`` is the fallback used when the definition supplies
    NEITHER ``tools`` NOR ``read_only`` explicitly. A custom file
    (human-authored, reviewed by whoever wrote it under .whisper/agents/)
    defaults to False, matching the built-in ``general`` preset.

    Resolution order for read_only: an explicit ``read_only`` always wins;
    otherwise a non-empty ``tools`` list implies "just these tools, writes
    included if listed" (read_only=False: an explicit whitelist with no read_only flag); only when NEITHER is given does ``default_read_only`` apply.

    SECURITY: when the resolved config is read_only, its own allowed_tools
    whitelist (if any) is intersected against the WRITE_TOOLS/registry
    backstop right here, so a definition that sets both ``read_only: true``
    and a ``tools:`` list containing a write tool cannot use the whitelist
    path in filter_tools_for_agent to bypass its own read_only flag.
    """
    tool_list = _as_list(tools)
    ro = _as_bool_or_none(read_only)
    if ro is not None:
        is_read_only = ro
    elif tool_list:
        is_read_only = False
    else:
        is_read_only = default_read_only
    allowed = frozenset(tool_list) if tool_list else None

    if is_read_only and allowed:
        # Built-in write tools are stripped here, and filter_tools_for_agent
        # refuses them again every round. An MCP tool stays: whether it is
        # read-only is known only once its server connects
        # (server/mcp_read_only.py), so the run-time filter decides. A
        # whitelist of writes alone leaves the agent none of its own tools,
        # never the whole read-only catalog.
        writes = frozenset(t for t in allowed if not t.startswith("mcp__") and _is_write_tool(t))
        if writes:
            log.warning(
                "custom agent type %r requested read_only=True with "
                "write tool(s) in its allowed_tools whitelist; stripping them: %s",
                name,
                sorted(writes),
            )
            allowed = allowed - writes

    prompt = (system_prompt or "").strip() or None

    # No round or time limit here: every type takes them from Settings
    # (server/agents/config.py:get_agent_config).
    return AgentConfig(
        agent_type=name,
        max_tokens=_DEFAULT_MAX_TOKENS,
        read_only=is_read_only,
        allowed_tools=allowed,
        system_prompt=prompt,
        model=(str(model).strip() or None) if model else None,
        description=str(description or "").strip(),
        skills=tuple(_as_list(skills) or ()),
    )


# ── Part 1: persistent custom types from .whisper/agents/*.md ───────────────


def _project_agents_dir(workspace_path: str | None) -> str | None:
    if not workspace_path:
        return None
    return os.path.join(workspace_path, AGENTS_SUBDIR)


def _user_agents_dir() -> str:
    from server.infrastructure.paths import repo_root, user_root

    # Packaged install: plain <~/.whisper>/agents — nesting ".whisper/agents"
    # inside a directory already named .whisper read as an accident. A dev
    # checkout keeps the historical repo/.whisper/agents (gitignored).
    root = user_root()
    if root != repo_root():
        return os.path.join(root, "agents")
    return os.path.join(root, AGENTS_SUBDIR)


def _parse_agent_md(path: str) -> AgentConfig | None:
    from server.folder_skills import parse_frontmatter

    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            content = f.read()
    except OSError as e:
        log.warning("custom agent type unreadable at %s: %s", path, e)
        return None

    fm, body = parse_frontmatter(content)
    if not isinstance(fm, dict):
        return None
    stem = os.path.splitext(os.path.basename(path))[0]
    name = str(fm.get("name") or stem).strip() or stem
    return build_agent_config(
        name,
        tools=fm.get("tools"),
        read_only=fm.get("read_only"),
        model=fm.get("model"),
        system_prompt=body,
        default_read_only=False,
        description=fm.get("description"),
        skills=fm.get("skills"),
    )


def _load_agents_dir(directory: str | None) -> dict[str, AgentConfig]:
    out: dict[str, AgentConfig] = {}
    if not directory or not os.path.isdir(directory):
        return out
    try:
        entries = sorted(os.listdir(directory))
    except OSError:
        return out
    for entry in entries:
        if not entry.endswith(".md"):
            continue
        cfg = _parse_agent_md(os.path.join(directory, entry))
        if cfg is not None:
            out[cfg.agent_type] = cfg
    return out


def load_custom_agent_types(workspace_path: str | None = None) -> dict[str, AgentConfig]:
    """Scan USER then PROJECT ``.whisper/agents/*.md``, PROJECT winning a name
    collision — the same precedence server/infrastructure/config.py uses for
    the PROJECT config layer over the USER layer (see its module docstring:
    "Config layers (lowest to highest priority): ... USER ... PROJECT").

    ``workspace_path`` defaults to the currently connected workspace
    (server.workspace.get_workspace_path()) when not given explicitly.
    """
    if workspace_path is None:
        from server.workspace import get_workspace_path

        workspace_path = get_workspace_path()

    types = _load_agents_dir(_user_agents_dir())
    types.update(_load_agents_dir(_project_agents_dir(workspace_path)))
    return types

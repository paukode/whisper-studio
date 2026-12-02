"""System-prompt section invariants.

These guard the two failure modes that context engineering hits silently: the
prompt telling the model two contradictory things, and the prompt telling it
about a tool it cannot call. Both were live before this suite existed, and
neither shows up as a test failure or an exception anywhere else — the model
just behaves worse.
"""

import re

import pytest

from server.git.prompts import build_git_instructions_prompt
from server.prompts import build_system_prompt, build_system_prompt_split, build_turn_state
from server.prompts.reply_style import REPLY_STYLE
from server.prompts.working import FILE_DELIVERY
from server.prompts.workspace import workspace_prompt

# ── How files are delivered has one owner ─────────────────────────────────────


@pytest.mark.parametrize("ws_path", [None, "/tmp/ws"])
def test_file_delivery_rule_is_the_same_with_and_without_a_workspace(ws_path):
    """A session always has a working folder (the workspace, or its scratch
    folder), so one rule covers both states: files are made with the file
    tools. The rule sits in the cached block exactly once.

    Regression: with no workspace the prompt demanded the complete code in the
    reply, while its own no-workspace section and a skill said to build files
    with the tools. The model reasoned about the disagreement in every round.
    """
    static, dynamic = build_system_prompt_split(ws_path=ws_path, session_id="s")
    assert static.count(FILE_DELIVERY) == 1
    assert FILE_DELIVERY not in dynamic
    assert build_system_prompt(ws_path=ws_path, session_id="s") == static + dynamic


# ── Static git instructions are cached; live git status is not ────────────────


def test_git_instructions_are_static_and_status_is_dynamic(tmp_path, monkeypatch):
    """~1.5K tokens of fixed git workflow text must sit in the cached prefix,
    while the branch/dirty/recent-commits block stays in the per-request tail.

    Regression: both were concatenated by one DYNAMIC-layer section, so the fixed
    text was re-billed as uncached input on every round of every turn.
    """
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)

    monkeypatch.setattr("server.git.core.find_git_root", lambda _p: str(repo))
    # Patch where the name is bound (server.prompts imported it at module load),
    # not where it is defined.
    monkeypatch.setattr(
        "server.prompts.build_git_status_prompt",
        lambda _p: "# Git Status\nCurrent branch: feat/x\nStatus: (clean)\n",
    )

    static, dynamic = build_system_prompt_split(ws_path=str(repo), session_id="s")
    state = build_turn_state(ws_path=str(repo), session_id="s")

    assert "# Commits" in static
    assert "# Commits" not in dynamic + state
    # The live status changes as files change: it is not system prompt text.
    assert "Current branch: feat/x" in state
    assert "Current branch: feat/x" not in static + dynamic


def test_git_sections_appear_and_disappear_together(monkeypatch):
    """Both sections share one gate, so a non-repo workspace gets neither."""
    monkeypatch.setattr("server.git.core.find_git_root", lambda _p: None)
    static, dynamic = build_system_prompt_split(ws_path="/tmp/not-a-repo", session_id="s")
    whole = static + dynamic
    assert "# Commits" not in whole
    assert "# Git Status" not in whole


# ── The prompt may only name tools that exist ────────────────────────────────


def _catalog_tool_names(monkeypatch, repo: str) -> set[str]:
    """Every tool name the model could be offered with a git workspace open."""
    monkeypatch.setattr("server.workspace.get_workspace_path", lambda: repo)

    from server.chat.tool_pool import assemble_full_catalog
    from server.skills import init_skills

    init_skills()
    return {t["name"] for t in assemble_full_catalog()}


def test_prompt_prose_only_references_real_tools(tmp_path, monkeypatch):
    """Every ``git_*`` / ``ws_*`` name the prompt instructs the model to call must
    be a real tool in the catalog.

    Regression: the git instructions spent ~400 tokens per turn telling the model
    to "Call the enter_worktree TOOL", which has an ApprovalSpec and a permissions
    entry but no tool schema and no route. The model could not call it, so the
    branch-swap protection it described never applied.
    """
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    available = _catalog_tool_names(monkeypatch, str(repo))

    prose = build_git_instructions_prompt() + workspace_prompt(str(repo)) + REPLY_STYLE
    referenced = set(re.findall(r"\b(?:git|ws)_[a-z_]+\b", prose))

    missing = sorted(referenced - available)
    assert not missing, f"prompt references tools that are not in the catalog: {missing}"


# ── The no-workspace flow the prompt promises has to be callable ─────────────


def test_catalog_is_identical_with_and_without_a_workspace(monkeypatch):
    """The catalog is deliberately independent of workspace connection state:
    register always, refuse at execution. A mid-session connect/disconnect used
    to rewrite the tools array and invalidate the prompt-prefix cache; now the
    executors answer "No workspace connected" (or show the folder picker) and
    the advertised schemas never change.
    """
    from server.chat.tool_pool import assemble_full_catalog
    from server.skills import init_skills

    init_skills()

    monkeypatch.setattr("server.workspace.get_workspace_path", lambda: None)
    without_ws = [t["name"] for t in assemble_full_catalog()]

    from server.tool_surface import name_of

    for handler in ("ws_write_file", "ws_create_file", "ws_edit_file", "ws_delete_file"):
        assert name_of(handler) in without_ws, (
            f"{handler} must be callable so the folder picker is reachable"
        )
    # Read/run/git tools stay advertised too: their executors gate at runtime.
    for handler in ("ws_read_file", "ws_run_command", "git_add_commit", "github"):
        assert name_of(handler) in without_ws, (
            f"{handler} must stay in the catalog without a workspace"
        )

    monkeypatch.setattr("server.workspace.get_workspace_path", lambda: "/tmp")
    with_ws = [t["name"] for t in assemble_full_catalog()]

    assert without_ws == with_ws, "catalog must be byte-stable across workspace flips"


def test_git_tools_still_load_with_a_git_workspace(tmp_path, monkeypatch):
    """The git and GitHub tools are unconditional catalog members now; this
    guards that they are present (and deduped) in the common git-workspace
    case, whatever the assembly internals do."""
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    names = _catalog_tool_names(monkeypatch, str(repo))

    from server.tool_surface import REMOVED, name_of

    for handler in ("git_add_commit", "git_push", "git_pull", "github"):
        assert name_of(handler) in names, f"{handler} vanished from a git workspace catalog"
    # Git reads and local branch work go through Bash: no tool is offered.
    assert {"git_status", "git_diff", "git_log", "git_checkout"} <= REMOVED
    assert not REMOVED & set(names)
    # And the picker-capable write tools are present exactly once.
    from server.chat.tool_pool import assemble_full_catalog

    catalog = [t["name"] for t in assemble_full_catalog()]
    assert catalog.count(name_of("ws_create_file")) == 1
    assert len(catalog) == len(set(catalog))


def test_worktree_warning_lives_on_the_tools_that_need_it(tmp_path, monkeypatch):
    """The branch-swap warning belongs in the descriptions of the tools that
    rewrite the working tree, so it loads with them instead of on every turn.
    These tools are deferred (not in CORE_TOOLS), so the cost is zero until used.
    """
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    monkeypatch.setattr("server.workspace.get_workspace_path", lambda: str(repo))

    from server.git.tools import GIT_TOOLS

    by_name = {t["name"]: t["description"] for t in GIT_TOOLS}
    for name in ("git_checkout", "git_merge", "git_stash"):
        assert "chat session" in by_name[name], f"{name} lost its working-tree warning"

    from server.chat.tool_partition import core_names

    assert not ({"git_checkout", "git_merge", "git_stash"} & core_names())

"""An agent's type decides whether it has a shell, and the caller is told.

Field case: a workflow script gave its review agents the type ``explore`` and
a brief that said to read the change with git. An explore agent has no shell.
The agents searched for a git tool, found Worktree, and called its diff action
with branch names; each call answered that the worktree was not found, with
the status of a call that worked.

Three contracts:

1. The Ultracode directive lists every agent type a script can name and says
   which of them run commands and which edit files. The list is read from the
   same filter the runs use, so it follows a custom type too.
2. A diff or a merge of a worktree that the Worktree tool did not make is an
   error result, and the text names the worktrees that exist.
3. A read-only agent is not entitled to the Worktree tool: its ToolSearch does
   not find it and a call by name is refused.

The agent cases run the real run_agent, router and tool catalog on a git
repository in tmp. Only the model is scripted.
"""

import asyncio
import json
import os
import subprocess
import uuid

import pytest

from server.agents import journal as journal_mod
from server.agents.config import AgentConfig, get_agent_config, spawnable_agent_types
from server.agents.runtime import run_agent
from server.agents.tool_access import AgentToolAccess
from server.prompts.ultracode import build_ultracode_directive
from server.tasks import registry, shell
from server.tool_executor import tool_outcome
from server.workspace import executors
from tests.golden_harness import FakeBedrockClient, msg_end, msg_start, text_block, tool_use_block

CUSTOM = {
    "ledger-reader": AgentConfig(
        agent_type="ledger-reader", read_only=True, description="Reads the ledger exports"
    ),
    "ledger-runner": AgentConfig(
        agent_type="ledger-runner",
        allowed_tools=frozenset({"Read", "Bash"}),
        description="Runs the ledger checks",
    ),
    "ledger-notes": AgentConfig(
        agent_type="ledger-notes",
        allowed_tools=frozenset({"Read", "Edit"}),
        description="Keeps the ledger notes",
    ),
}


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    from server.approval.bootstrap import register_defaults

    register_defaults()
    monkeypatch.setenv("WHISPER_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(registry, "STORAGE_DIR", str(tmp_path))
    monkeypatch.setattr(registry, "DB_PATH", str(tmp_path / "tasks.db"))
    monkeypatch.setattr(shell, "OUTPUT_DIR", str(tmp_path / "background_output"))
    monkeypatch.setattr("server.costs.budget.check_budget", lambda session_id: None)
    monkeypatch.setattr("server.workflows.store.list_scripts", lambda: [])
    monkeypatch.setattr(
        "server.agents.custom_config.load_custom_agent_types", lambda *a, **kw: dict(CUSTOM)
    )
    executors._WORKTREES.clear()
    yield
    executors._WORKTREES.clear()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    folder = tmp_path / "repo"
    folder.mkdir()

    def git(*args):
        subprocess.run(["git", *args], cwd=folder, check=True, capture_output=True)

    git("init", "-q", "-b", "main")
    git("config", "user.email", "dev@example.com")
    git("config", "user.name", "Dev")
    (folder / "ledger.txt").write_text("4 rows\n")
    git("add", "ledger.txt")
    git("commit", "-q", "-m", "Add the ledger")
    for target in (
        "server.workspace.get_workspace_path",
        "server.workspace.state.get_workspace_path",
        "server.workspace.executors.get_workspace_path",
    ):
        monkeypatch.setattr(target, lambda: str(folder))
    return folder


def _permitted(agent_type: str) -> frozenset[str]:
    config = get_agent_config(agent_type)
    return AgentToolAccess(config, agent_id="probe", depth=1, session_id="s-types").scope.permitted


def _type_line(directive: str, agent_type: str) -> str:
    [line] = [ln for ln in directive.splitlines() if ln.startswith(f"- `{agent_type}`:")]
    return line


# ── 1. the directive lists the types ─────────────────────────────────────────


def test_the_directive_says_for_every_type_if_it_runs_commands_and_if_it_edits():
    directive = build_ultracode_directive()
    names = [t["name"] for t in spawnable_agent_types()]
    assert {"general", "explore", "review", "ledger-reader", "ledger-runner"} <= set(names)
    shells = set()
    for agent_type in names:
        line = _type_line(directive, agent_type)
        permitted = _permitted(agent_type)
        assert ("Runs commands (Bash): yes" in line) is ("Bash" in permitted), line
        assert ("Runs commands (Bash): no" in line) is ("Bash" not in permitted), line
        assert ("Edits files: yes" in line) is ("Edit" in permitted), line
        assert ("Edits files: no" in line) is ("Edit" not in permitted), line
        shells.add("Bash" in permitted)
    # The data has both kinds, so the two words are both tested.
    assert shells == {True, False}
    assert "Bash" not in _permitted("explore") and "Bash" in _permitted("review")


def test_the_directive_tells_the_script_to_give_a_git_brief_to_a_type_with_a_shell():
    flat = " ".join(build_ultracode_directive().split())
    section = flat.split("### Agent types", 1)[1].split("###", 1)[0]
    assert "`agentType`" in section and "git" in section
    assert "cannot run a command" in section
    assert "—" not in section


# ── 2. an unknown worktree is an error ───────────────────────────────────────


def test_a_diff_of_a_worktree_the_tool_did_not_make_is_an_error_that_names_the_real_ones(repo):
    made = json.loads(executors._exec_create_worktree({"name": "ledger-fix"}, [], []))
    assert made["created"] is True

    unknown = executors._exec_diff_worktree({"name": "main"}, [], [])
    known = executors._exec_diff_worktree({"name": "ledger-fix"}, [], [])

    assert tool_outcome("Worktree.diff", unknown).is_error
    assert "ledger-fix" in unknown and "main" in unknown
    assert not tool_outcome("Worktree.diff", known).is_error


def test_a_merge_of_a_worktree_the_tool_did_not_make_is_an_error(repo):
    out = executors._exec_merge_worktree({"name": "release-7"}, [], [])
    assert tool_outcome("Worktree.merge", out).is_error
    ok, text = executors.do_merge_worktree({"name": "release-7", "branch": "x", "target": "main"})
    assert ok is False and tool_outcome("Worktree.merge", text).is_error


def _script(monkeypatch, *calls) -> FakeBedrockClient:
    rounds = [
        [msg_start(), *tool_use_block(f"t{i}", name, args), *msg_end("tool_use")]
        for i, (name, args) in enumerate(calls)
    ]
    # Two closing rounds: a type with a report rule (review) gets its report
    # back one time.
    rounds += [[msg_start(), *text_block("done"), *msg_end()] for _ in range(2)]
    fake = FakeBedrockClient(rounds)
    monkeypatch.setattr("server.chat.engine.anthropic._get_bedrock_client", lambda: fake)
    return fake


def _run(agent_type: str):
    return asyncio.run(
        run_agent(
            "read the change",
            agent_type=agent_type,
            model_id_override="test-model",
            session_id=f"s-{uuid.uuid4().hex[:8]}",
        )
    )


def _result(fake, call: int):
    return fake.requests[call + 1]["messages"][-1]["content"][0]["content"]


def _found(fake, call: int) -> list[str]:
    """The tools a ToolSearch call gave the model: references for a Claude
    model, or the text that says nothing matched."""
    result = _result(fake, call)
    if isinstance(result, str):
        found = json.loads(result)
        return [m["name"] for m in [*found["matches"], *found.get("more", [])]]
    return [block["tool_name"] for block in result]


def _journal_statuses(agent_id: str) -> list[str]:
    path = os.path.join(journal_mod.load(agent_id)["dir"], "events.jsonl")
    events = [json.loads(line) for line in open(path)]
    return [e["status"] for e in events if e["phase"] == "tool_result"]


def test_the_record_of_an_agent_marks_the_diff_of_an_unknown_worktree_as_an_error(
    monkeypatch, repo
):
    fake = _script(monkeypatch, ("Worktree", {"action": "diff", "name": "release-7"}))
    result = _run("general")
    assert "release-7" in _result(fake, 0)
    assert _journal_statuses(result.agent_id) == ["error"]


# ── 3. a read-only agent has no Worktree tool ────────────────────────────────


def test_a_type_gets_the_worktree_diff_only_when_it_is_not_read_only():
    kinds = set()
    for agent_type in (t["name"] for t in spawnable_agent_types()):
        config = get_agent_config(agent_type)
        if config.allowed_tools is not None:
            continue
        assert ("Worktree.diff" in _permitted(agent_type)) is (not config.read_only), agent_type
        kinds.add(config.read_only)
    assert kinds == {True, False}


def test_a_read_only_agent_does_not_find_the_worktree_tool_and_cannot_call_it(monkeypatch, repo):
    executors._exec_create_worktree({"name": "ledger-fix"}, [], [])
    fake = _script(
        monkeypatch,
        ("ToolSearch", {"query": "git diff worktree branch"}),
        ("ToolSearch", {"query": "select:Worktree"}),
        ("Worktree", {"action": "diff", "name": "ledger-fix"}),
    )
    _run("explore")

    assert "Worktree" not in _found(fake, 0)
    assert _found(fake, 1) == []
    assert _result(fake, 2).startswith("[Refused]")


def test_an_agent_with_a_shell_still_finds_the_worktree_tool(monkeypatch, repo):
    fake = _script(monkeypatch, ("ToolSearch", {"query": "select:Worktree"}))
    _run("review")
    assert _found(fake, 0) == ["Worktree"]

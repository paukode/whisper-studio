"""The rules the code holds each built-in agent type to, whatever its prompt.

verify and review run commands but have no tool that edits a file or starts
an agent (AgentConfig.can_edit). A verify report must end with a verdict that
agrees with its checks, and a review report with the number of its complete
ISSUE blocks (AgentConfig.report_rule, server/agents/report_checks.py). These run the REAL
run_agent, router, tool catalog and turn loop in a temporary workspace; only
the model is scripted.
"""

from __future__ import annotations

import asyncio
import os
import re
import uuid

import pytest

from server.agents.config import AGENT_TYPES, RUN_TOOLS, _is_write_tool
from server.agents.runtime import run_agent
from server.agents.tool_access import AgentToolAccess
from server.chat.tool_pool import assemble_definitions
from server.tasks import registry, shell
from server.tool_surface import name_of
from tests.golden_harness import FakeBedrockClient, msg_end, msg_start, text_block, tool_use_block

REPORT_PASS = (
    "CHECK: the change prints 42\n"
    "RAN: python3 -c 'print(6*7)'\n"
    "SAW: 42\n"
    "EXPECTED: 42\n"
    "RESULT: PASS\n"
    "VERDICT: PASS"
)
REPORT_ISSUES = (
    "ISSUE: the cut can leave a hyphen at the end\n"
    "WHERE: /project/textkit/slug.py:12\n"
    "FAILS WHEN: slugify('a b', max_length=2) returns 'a-'\n"
    "SEVERITY: MEDIUM\n"
    "ISSUES: 1"
)
CANNOT_EDIT = sorted(t for t, c in AGENT_TYPES.items() if not c.can_edit)
NO_REPORT_RULE = sorted(t for t, c in AGENT_TYPES.items() if c.report_rule is None)


def _valid_report(agent_type: str) -> str:
    """A report that meets the type's report rule, so the run is not sent back."""
    return {"verify": REPORT_PASS, "review": REPORT_ISSUES}.get(agent_type, "Done.")


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    from server.approval.bootstrap import register_defaults

    register_defaults()
    monkeypatch.setenv("WHISPER_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(registry, "STORAGE_DIR", str(tmp_path))
    monkeypatch.setattr(registry, "DB_PATH", str(tmp_path / "sessions.db"))
    monkeypatch.setattr(shell, "OUTPUT_DIR", str(tmp_path / "background_output"))
    monkeypatch.setattr("server.costs.budget.check_budget", lambda session_id: None)
    agents = tmp_path / "user-agents"
    agents.mkdir()
    monkeypatch.setattr("server.agents.custom_config._user_agents_dir", lambda: str(agents))
    return agents


@pytest.fixture
def workspace(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    return ws


def _script(monkeypatch, *rounds) -> FakeBedrockClient:
    """One model round per item: a (tool, input) call, or a str reply."""
    events = []
    for i, item in enumerate(rounds):
        if isinstance(item, str):
            events.append([msg_start(), *text_block(item), *msg_end()])
        else:
            name, args = item
            events.append([msg_start(), *tool_use_block(f"t{i}", name, args), *msg_end("tool_use")])
    fake = FakeBedrockClient(events)
    monkeypatch.setattr("server.chat.engine.anthropic._get_bedrock_client", lambda: fake)
    return fake


def _run(agent_type: str, workspace=None, effort_label: str | None = None):
    return asyncio.run(
        run_agent(
            "Check that the change works",
            agent_type=agent_type,
            model_id_override="test-model",
            session_id=f"s-{uuid.uuid4().hex[:8]}",
            workspace_path=str(workspace) if workspace else None,
            effort_label=effort_label,
        )
    )


def _result(fake, call: int) -> str:
    """The tool_result the model read back for its call-th call."""
    content = fake.requests[call + 1]["messages"][-1]["content"][0]["content"]
    return content if isinstance(content, str) else "".join(c.get("text", "") for c in content)


def _last_user_text(request: dict) -> str:
    content = request["messages"][-1]["content"]
    if isinstance(content, str):
        return content
    return "".join(b.get("text", "") for b in content if isinstance(b, dict))


def _system(request: dict) -> str:
    system = request.get("system") or ""
    return system if isinstance(system, str) else "".join(b.get("text", "") for b in system)


# ── verify: runs commands, edits nothing ─────────────────────────────────────


@pytest.mark.parametrize("agent_type", CANNOT_EDIT)
def test_a_type_that_cannot_edit_keeps_exactly_the_run_tools_of_the_write_set(agent_type):
    """For every tool in the catalog: verify and review may run it iff it does
    not write, or it is one of the tools that run code."""
    assert CANNOT_EDIT == ["review", "verify"]
    config = AGENT_TYPES[agent_type]
    access = AgentToolAccess(config, agent_id="probe", depth=0, session_id="s-v")
    for tool in assemble_definitions():
        name = tool["name"]
        expected = name in RUN_TOOLS or not _is_write_tool(name)
        assert (name in access.scope.permitted) is expected, name
    assert {"Bash", "Python", "Terminal.run"} <= access.scope.permitted
    assert not {"Write.create", "Edit", "DeleteFile", "SaveFile", "Agent"} & access.scope.permitted


def test_verify_runs_a_command_but_cannot_write_a_file_or_start_an_agent(monkeypatch, workspace):
    fake = _script(
        monkeypatch,
        ("Write", {"path": "made.txt", "content": "x"}),
        ("Agent", {"task": "write made.txt", "report": "done"}),
        ("Bash", {"command": "python3 -c 'print(6*7)'"}),
        REPORT_PASS,
    )
    result = _run("verify", workspace)

    assert _result(fake, 0).startswith("[Refused]"), _result(fake, 0)
    assert _result(fake, 1).startswith("[Refused]"), _result(fake, 1)
    assert "42" in _result(fake, 2), _result(fake, 2)
    assert list(workspace.iterdir()) == []
    assert result.status == "completed"
    assert result.output.strip().endswith("VERDICT: PASS")


def test_verify_started_in_plan_mode_cannot_run_a_command(monkeypatch, workspace):
    monkeypatch.setattr("server.workspace.state.is_plan_mode", lambda: True)
    fake = _script(
        monkeypatch,
        ("Bash", {"command": "echo ran > ran.txt"}),
        "CHECK: run\nRAN: nothing\nSAW: refused\nEXPECTED: run\nRESULT: SKIP\nVERDICT: PARTIAL",
    )
    _run("verify", workspace)

    assert _result(fake, 0).startswith("[Refused]"), _result(fake, 0)
    assert list(workspace.iterdir()) == []


# ── verify: the report ends with a verdict that agrees with its checks ──────


def test_a_report_without_a_verdict_is_sent_back_once_with_the_reason(monkeypatch, workspace):
    fake = _script(monkeypatch, "Everything works.", REPORT_PASS)
    result = _run("verify", workspace)

    assert len(fake.requests) == 2
    assert "VERDICT: PASS, VERDICT: FAIL, VERDICT: PARTIAL" in _last_user_text(fake.requests[1])
    assert result.output.strip().endswith("VERDICT: PASS")


@pytest.mark.parametrize("agent_type", ["verify", "review"])
def test_the_send_back_is_bounded_and_the_second_report_stands(monkeypatch, workspace, agent_type):
    fake = _script(monkeypatch, "Everything works.", "It still works.")
    result = _run(agent_type, workspace)

    assert len(fake.requests) == 2, "sent back once, then the run ends"
    assert result.status == "completed"
    assert "It still works." in result.output


def test_a_pass_that_lists_a_failed_check_is_sent_back(monkeypatch, workspace):
    contradicts = REPORT_PASS.replace("RESULT: PASS", "**Result: FAIL**")
    fake = _script(monkeypatch, contradicts, REPORT_PASS.replace("PASS", "FAIL"))
    result = _run("verify", workspace)

    assert "lists a check with RESULT: FAIL" in _last_user_text(fake.requests[1])
    assert result.output.strip().endswith("VERDICT: FAIL")


def test_a_pass_with_no_executed_check_is_sent_back(monkeypatch, workspace):
    fake = _script(monkeypatch, "I read the code.\nVERDICT: PASS", REPORT_PASS)
    _run("verify", workspace)

    assert "lists no check with RESULT: PASS" in _last_user_text(fake.requests[1])


@pytest.mark.parametrize("verdict", ["FAIL", "PARTIAL"])
def test_a_fail_or_partial_verdict_ends_the_run_at_once(monkeypatch, workspace, verdict):
    fake = _script(monkeypatch, f"CHECK: x\nRESULT: SKIP\nVERDICT: {verdict}")
    _run("verify", workspace)
    assert len(fake.requests) == 1


@pytest.mark.parametrize("agent_type", NO_REPORT_RULE)
def test_other_types_end_without_a_report_check(monkeypatch, workspace, agent_type):
    fake = _script(monkeypatch, "Done.")
    _run(agent_type, workspace)
    assert len(fake.requests) == 1


def test_an_agent_file_named_verify_is_not_held_to_the_verdict(monkeypatch, workspace, isolated):
    (isolated / "verify.md").write_text("---\ndescription: My own checker\n---\nCheck it.\n")
    fake = _script(monkeypatch, "Looks fine.")
    _run("verify", workspace)

    assert len(fake.requests) == 1
    assert _system(fake.requests[0]).startswith("Check it.")


# ── review: the report ends with the number of its complete issue blocks ──


def test_a_review_report_without_the_issues_line_is_sent_back_once(monkeypatch, workspace):
    fake = _script(monkeypatch, "The change looks right.", REPORT_ISSUES)
    result = _run("review", workspace)

    assert len(fake.requests) == 2
    assert "exactly ISSUES: and the number of ISSUE blocks" in _last_user_text(fake.requests[1])
    assert result.output.strip().endswith("ISSUES: 1")


def test_a_review_whose_number_disagrees_with_its_blocks_is_sent_back(monkeypatch, workspace):
    fake = _script(monkeypatch, REPORT_ISSUES.replace("ISSUES: 1", "ISSUES: 3"), REPORT_ISSUES)
    _run("review", workspace)

    assert "ends with ISSUES: 3, but it has 1 ISSUE blocks" in _last_user_text(fake.requests[1])


@pytest.mark.parametrize(
    ("broken", "reason"),
    [
        ("WHERE: /project/textkit/slug.py:12", "a WHERE line with a path and a line number"),
        ("FAILS WHEN: slugify('a b', max_length=2) returns 'a-'", "a FAILS WHEN line"),
        ("SEVERITY: MEDIUM", "a SEVERITY line of HIGH, MEDIUM or LOW"),
    ],
)
def test_an_issue_block_without_a_required_line_is_sent_back(
    monkeypatch, workspace, broken, reason
):
    fake = _script(monkeypatch, REPORT_ISSUES.replace(broken + "\n", ""), REPORT_ISSUES)
    _run("review", workspace)

    sent_back = _last_user_text(fake.requests[1])
    assert "ISSUE 1 (the cut can leave a hyphen at the end) needs" in sent_back
    assert reason in sent_back


def test_a_review_with_no_issues_or_complete_blocks_ends_at_once(monkeypatch, workspace):
    from server.agents.report_checks import issues_problem

    fake = _script(monkeypatch, "I read the diff and the callers.\nISSUES: 0")
    _run("review", workspace)
    assert len(fake.requests) == 1
    # Markdown marks around the fields do not hide them.
    marked = (
        "1. **ISSUE:** the cut can leave a hyphen\n"
        "- **WHERE:** `/project/text_kit/slug.py:12`\n"
        "- *Fails when:* max_length=2 on 'a b'\n"
        "- **SEVERITY:** HIGH (a wrong result)\n"
        "ISSUES: 1"
    )
    assert issues_problem(marked) is None


def test_an_agent_file_named_review_is_not_held_to_the_issues_line(
    monkeypatch, workspace, isolated
):
    (isolated / "review.md").write_text("---\ndescription: My own reviewer\n---\nReview it.\n")
    fake = _script(monkeypatch, "Looks fine.")
    _run("review", workspace)

    assert len(fake.requests) == 1
    assert _system(fake.requests[0]).startswith("Review it.")


# ── each prompt names only tools its type may run ───────────────────────────


@pytest.mark.parametrize("agent_type", sorted(AGENT_TYPES))
def test_every_tool_a_prompt_names_is_one_its_type_may_run(agent_type):
    """A prompt names a tool in backticks. Each such name that is a tool of the
    catalog must be in the type's entitlement, or the prompt sends the model
    to a call the executor refuses."""
    config = AGENT_TYPES[agent_type]
    access = AgentToolAccess(config, agent_id="probe", depth=0, session_id="s-p")
    permitted = {name_of(n) for n in access.scope.permitted} | access.scope.permitted
    catalog = {t["name"] for t in assemble_definitions()}
    catalog |= {name_of(n) for n in catalog}
    named = set(re.findall(r"`([A-Z][A-Za-z]+(?:\.[a-z]+)?)`", config.system_prompt or ""))
    assert named & catalog, f"{agent_type}: the prompt names no tool"
    assert named & catalog <= permitted, sorted((named & catalog) - permitted)


# ── each agent knows its project folder ─────────────────────────────────────


@pytest.mark.parametrize("agent_type", sorted(AGENT_TYPES))
def test_the_prompt_names_the_project_folder_the_tools_resolve_against(
    monkeypatch, workspace, agent_type
):
    """Tools answer with paths relative to the project folder and a report
    gives absolute paths, so the agent must be told the folder. Field case: an
    explore report on the real model said it could not give absolute paths."""
    fake = _script(monkeypatch, ("LS", {"path": "."}), _valid_report(agent_type))
    (workspace / "marker.txt").write_text("x")
    _run(agent_type, workspace)

    assert f"The project folder is {workspace}." in _system(fake.requests[0])
    assert "marker.txt" in _result(fake, 0), "LS lists that same folder"


def test_an_agent_in_a_worktree_reads_the_instructions_of_its_project(monkeypatch, workspace):
    """An agent worktree lives in its project (.whisper/worktrees/<name>). Its
    instructions are the project's, and no project record is made for the
    worktree itself."""
    from server.agents.system_prompt import project_root
    from server.infrastructure import session_paths

    with open(session_paths.project_profile_path(str(workspace)), "w") as f:
        f.write("Run the tests with: make check")
    worktree = workspace / ".whisper" / "worktrees" / "agent-1"
    worktree.mkdir(parents=True)
    fake = _script(monkeypatch, "Done.")
    asyncio.run(
        run_agent(
            "Run the checks",
            agent_type="explore",
            model_id_override="test-model",
            session_id="s-wt",
            workspace_path=str(worktree),
        )
    )

    system = _system(fake.requests[0])
    assert f"The project folder is {worktree}." in system
    assert "Run the tests with: make check" in system
    assert project_root(str(worktree)) == str(workspace)
    assert project_root(str(workspace)) == str(workspace)
    assert os.listdir(session_paths.projects_root()) == [session_paths.project_name(str(workspace))]


# ── explore thinks at most at medium ────────────────────────────────────────


@pytest.mark.parametrize("chat_level", ["max", "low", None])
@pytest.mark.parametrize("agent_type", sorted(AGENT_TYPES))
def test_a_type_with_a_cap_thinks_at_most_at_it_and_the_others_at_the_chats_level(
    monkeypatch, workspace, agent_type, chat_level
):
    """The effort on the wire is the chat's level, lowered to the type's cap
    (explore: medium), and the cap when the chat gives none."""
    from server.infrastructure.effort import EFFORT_ORDER

    cap = AGENT_TYPES[agent_type].max_effort
    fake = _script(monkeypatch, _valid_report(agent_type))
    _run(agent_type, workspace, effort_label=chat_level)

    if cap is None:
        expected = chat_level
    elif chat_level is None:
        expected = cap
    else:
        expected = min(chat_level, cap, key=EFFORT_ORDER.index)
    sent = fake.requests[0].get("output_config")
    assert sent == ({"effort": expected} if expected else None), (agent_type, chat_level)
    assert AGENT_TYPES["explore"].max_effort == "medium"

"""What the runtime adds to a run's report stays apart from the report.

A review report ends with ``ISSUES: <n>`` and a verify report with
``VERDICT: ...`` (server/agents/report_checks.py): a caller reads that last
line. The runtime also has things to say about a run: the receipt of each
message the agent got, and where its worktree went. Those are the run's
notes. They never follow the report: the result carries them in a field of
their own, and a channel with one text gives them before the report.

Each test checks the forms a caller or a later turn reads: the result of the
Agent call, the stored record, the job row, and the report row in the chat.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
import uuid
from types import SimpleNamespace

import pytest

from server.agents import journal as journal_mod
from server.agents.event_bus import event_bus
from server.agents.report_checks import issues_problem, verdict_problem
from server.security import permissions
from server.tasks import registry, shell
from tests.golden_harness import (
    FakeBedrockClient,
    ModelRouter,
    msg_end,
    msg_start,
    run_chat_turn,
    text_block,
    text_round,
    tool_results,
    tool_round,
)

REVIEW_REPORT = "I read the change against its task and found no defect.\n\nISSUES: 0"
VERIFY_REPORT = (
    "CHECK: the exporter test suite\nCOMMAND: pytest tests/export\n"
    "OUTPUT: 12 passed\nRESULT: PASS\n\nVERDICT: PASS"
)


@pytest.fixture
def project(tmp_path, monkeypatch):
    folder = tmp_path / "project"
    folder.mkdir()
    (folder / "notes.md").write_text("# Northwind export notes\nStatus: draft\n")
    for target in (
        "server.workspace.get_workspace_path",
        "server.workspace.state.get_workspace_path",
        "server.workspace.executors.get_workspace_path",
    ):
        monkeypatch.setattr(target, lambda: str(folder))
    monkeypatch.setenv("WHISPER_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(registry, "STORAGE_DIR", str(tmp_path))
    monkeypatch.setattr(registry, "DB_PATH", str(tmp_path / "tasks.db"))
    monkeypatch.setattr(shell, "OUTPUT_DIR", str(tmp_path / "background_output"))
    monkeypatch.setattr(permissions, "PERMISSIONS_PATH", str(tmp_path / "perm" / "p.json"))
    monkeypatch.setattr("server.costs.budget.check_budget", lambda session_id: None)
    from server.approval.bootstrap import register_defaults

    register_defaults()
    return folder


def _wait_for(check, seconds: float = 10.0) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if check():
            return
        time.sleep(0.01)
    raise AssertionError("timed out")


def test_a_message_receipt_leaves_the_last_line_of_a_review_report(monkeypatch, project):
    sent = threading.Event()
    seen: dict = {}
    rows: list[dict] = []
    real_publish = event_bus.publish

    def publish(channel, event):
        if event.get("type") == "agent_report":
            rows.append(event["agentReport"])
        real_publish(channel, event)

    monkeypatch.setattr(event_bus, "publish", publish)

    def chat(request: dict, n: int) -> list[dict]:
        if n == 1:
            brief = {
                "task": "Review the notes change [reviewer]",
                "report": "The defects",
                "agent_type": "review",
                "background": True,
                "name": "reviewer",
            }
            return tool_round(("bg", "Agent", brief))
        if n == 2:
            seen["task_id"] = json.loads(tool_results(request)[0])["task_id"]
            _wait_for(lambda: len(models.requests["reviewer"]) == 1)
            message = {"action": "agent", "to_agent_id": "reviewer", "content": "Check line 2 too."}
            return tool_round(("msg", "SendMessage", message))
        if n == 3:
            seen["message_id"] = json.loads(tool_results(request)[0])["message_id"]
            sent.set()
            wait = {"action": "wait", "task_ids": [seen["task_id"]]}
            return tool_round(("wait", "Job", wait))
        seen["waited"] = json.loads(tool_results(request)[0])
        return text_round("The reviewer reported.")

    def reviewer(request: dict, n: int) -> list[dict]:
        if n == 1:
            sent.wait(timeout=10)
            return tool_round(("read", "Read", {"path": "notes.md"}))
        return text_round(REVIEW_REPORT)

    models = ModelRouter(chat=chat, reviewer=reviewer)
    session_id = f"notes-{uuid.uuid4().hex[:8]}"

    run_chat_turn(
        monkeypatch, models, {"question": "Review the change [chat]", "session_id": session_id}
    )

    receipt = f"{seen['message_id']} from the caller: read in round 2"
    record = journal_mod.load(seen["task_id"], session_id)
    row = registry.get_task(seen["task_id"])
    [report_row] = [r for r in rows if r["agents"][0]["agent_id"] == seen["task_id"]]
    [waited] = seen["waited"]["items"]
    forms = {
        "stored report": record["report"],
        "job row": row["result_text"],
        "report row": report_row["agents"][0]["result"],
        "job wait": waited["result_tail"],
    }
    for name, text in forms.items():
        assert issues_problem(text) is None, f"{name}: {text!r}"
        assert text.strip().splitlines()[-1] == "ISSUES: 0", name
    # The receipt still reaches the caller, before the report or apart from it.
    assert record["report"] == REVIEW_REPORT
    assert receipt in record["meta"]["notes"]
    for name in ("job row", "report row", "job wait"):
        assert receipt in forms[name], name


def _verify_run(monkeypatch, repo_path: str, harvest_note: str):
    from server.agents import runtime as rt

    fake_session = SimpleNamespace(
        original_cwd=repo_path,
        worktree_path=repo_path + "/.whisper/worktrees/agent-x",
        worktree_branch="worktree-agent-x",
        original_head_commit="deadbeef",
    )
    monkeypatch.setattr(rt, "_enter_agent_worktree", lambda a, s, r=None: fake_session)
    monkeypatch.setattr(
        "server.git.worktree_harvest.harvest_agent_worktree",
        lambda *a, **k: {"status": "kept", "files": 0, "conflicts": 0, "note": harvest_note},
    )
    reply = [msg_start(), *text_block(VERIFY_REPORT), *msg_end()]
    monkeypatch.setattr(
        "server.chat.engine.anthropic._get_bedrock_client", lambda: FakeBedrockClient([reply])
    )


def test_a_worktree_note_leaves_the_verdict_line_of_a_verify_report(monkeypatch, project):
    from server.agents.runtime import run_agent

    note = "The worktree was kept at .whisper/worktrees/agent-x."
    _verify_run(monkeypatch, str(project), note)

    result = asyncio.run(
        run_agent(
            "Run the export checks",
            agent_type="verify",
            session_id="verify-notes",
            model_id_override="m",
            isolation="worktree",
        )
    )

    assert result.output == VERIFY_REPORT
    assert verdict_problem(result.output) is None
    assert f"[worktree] {note}" in result.notes
    one_text = journal_mod.with_notes(result.notes, result.output)
    assert verdict_problem(one_text) is None and note in one_text
    assert one_text.strip().splitlines()[-1] == "VERDICT: PASS"
    record = journal_mod.load(result.agent_id, "verify-notes")
    assert record["report"] == VERIFY_REPORT


def test_the_agent_tool_gives_the_notes_apart_from_the_report(monkeypatch, project):
    """The result of a blocking Agent call (JSON for the chat, text for an
    agent that started an agent) keeps the report's last line last."""
    from server import agent_tools
    from server.agents.runtime import AgentResult

    note = "[worktree] The changes were applied to the branch main."

    async def fake_run_agent(task, **kwargs):
        return AgentResult(
            agent_id="",
            agent_type="verify",
            output=VERIFY_REPORT,
            notes=note,
        )

    monkeypatch.setattr("server.agents.runtime.run_agent", fake_run_agent)
    brief = {"task": "Run the export checks", "report": "The verdict", "agent_type": "verify"}

    top = json.loads(asyncio.run(agent_tools.execute_spawn_agent(dict(brief), "s-notes", "m")))
    nested = asyncio.run(
        agent_tools.execute_spawn_agent(dict(brief), "s-notes", "m", parent_agent_id="p1", depth=1)
    )

    assert top["output"] == VERIFY_REPORT and top["notes"] == note
    assert verdict_problem(nested) is None
    assert nested.strip().splitlines()[-1] == "VERDICT: PASS"
    assert nested.index(note) < nested.index("CHECK: the exporter test suite")


def test_a_report_close_to_the_limit_keeps_its_last_line_before_the_notes():
    """A caller reads REPORT_CHARS characters of one text. With a long report
    the notes give way: a cut at the end would take the ISSUES line."""
    limit = journal_mod.REPORT_CHARS
    report = "The change is correct.\n" + "x" * (limit - 60) + "\n\nISSUES: 0"
    note = "[messages] m-1 from the caller: read in round 2. " * 3
    assert len(report) < limit < len(note) + len(report)

    text = journal_mod.delivered_text(note, report)

    assert len(text) <= limit
    assert issues_problem(text) is None
    assert text.startswith("[messages] m-1") and text.endswith(report)
    # A short report keeps all its notes, and a run with no report its notes.
    assert journal_mod.delivered_text(note, REVIEW_REPORT) == journal_mod.with_notes(
        note, REVIEW_REPORT
    )
    assert journal_mod.delivered_text(note, "") == note.strip()


@pytest.mark.parametrize("size", [20, 5998, 5999, 6000])
def test_a_fitting_report_alone_is_delivered_verbatim(size):
    report = " " + "x" * (size - 3) + " \n"
    assert journal_mod.delivered_text("", report) == report


@pytest.mark.parametrize(("size", "prefix"), [(5997, "n\n\n"), (5998, ""), (5999, ""), (6000, "")])
def test_notes_only_take_room_left_by_a_fitting_report(size, prefix):
    verdict = "\nVERDICT: PASS"
    report = "x" * (size - len(verdict)) + verdict
    assert journal_mod.delivered_text("note", report) == prefix + report


def test_the_cut_count_includes_the_rest_of_an_over_limit_single_line():
    text = journal_mod.delivered_text("", "x" * 6001)
    mark, last = text.splitlines()
    assert last == "x" * 1000
    assert "5001 characters of the report cut here" in mark


# ── a report longer than the caller reads keeps its last line ──


def _long_review() -> str:
    body = "\n".join(f"Read module {i}: it does what the task asks." for i in range(400))
    return f"The change is correct.\n{body}\n\nISSUES: 0"


def _long_verify() -> str:
    checks = VERIFY_REPORT.rsplit("\n\n", 1)[0]
    filler = "\n".join(f"Note {i}: the export path was traced." for i in range(400))
    return f"{checks}\n{filler}\n\nVERDICT: PASS"


@pytest.mark.parametrize(
    ("make", "check", "last"),
    [(_long_review, issues_problem, "ISSUES: 0"), (_long_verify, verdict_problem, "VERDICT: PASS")],
)
def test_a_report_over_the_limit_keeps_its_last_line_and_its_notes(make, check, last):
    limit = journal_mod.REPORT_CHARS
    report = make()
    note = "[worktree] kept at /tmp/wt-1 on branch agent-1."
    assert len(report) > limit

    text = journal_mod.delivered_text(note, report)

    assert len(text) <= limit
    assert check(text) is None
    assert text.strip().splitlines()[-1] == last
    assert text.startswith(note)
    # The head of the body stays, with a mark where the cut is.
    assert report.splitlines()[0] in text and "characters of the report cut here" in text


def test_a_long_last_line_and_long_notes_still_fit():
    limit = journal_mod.REPORT_CHARS
    report = "start\r\n" + "y" * 9000 + "\r\n" + "z" * 20000 + " \n"
    text = journal_mod.delivered_text("n" * 9000, report)
    assert len(text) <= limit
    notes, delivered_report = text.split("\n\n", 1)
    head, mark, last = delivered_report.rsplit("\n", 2)
    assert notes == "n" * journal_mod.CUT_NOTES_CHARS
    assert head.startswith("start\r\n") and report.startswith(head)
    assert last == "z" * journal_mod.LAST_LINE_CHARS
    omitted = len(report) - len(head) - len(last)
    assert f"{omitted} characters of the report cut here" in mark


def test_the_record_keeps_the_whole_report_while_the_row_is_capped(project):
    report = _long_review()
    j = journal_mod.AgentJournal.open(
        "ag-long", session_id="s-long", task="review", agent_type="review", model="m"
    )
    j.finish(stop_reason="completed", report=report, turns_used=1, notes="[note] one")

    assert journal_mod.load("ag-long", "s-long")["report"] == report
    row = registry.get_task("ag-long")
    assert len(row["result_text"]) <= journal_mod.REPORT_CHARS
    assert row["result_text"].strip().splitlines()[-1] == "ISSUES: 0"


def test_a_stopped_spawn_row_keeps_the_last_line_of_a_long_report(monkeypatch):
    from server.agent_tools import spawn as spawn_mod

    rows: list = []
    monkeypatch.setattr(
        "server.tasks.events.emit_agent_report", lambda sid, payload, **kw: rows.append(payload)
    )
    monkeypatch.setattr(
        "server.agents.journal.load",
        lambda agent_id, session_id=None: {"report": _long_review(), "meta": {}},
    )

    async def _run():
        run_task = asyncio.ensure_future(asyncio.sleep(0))
        await run_task
        await spawn_mod._deliver_orphaned_spawn(
            "s-stop", "team-1", "rev", "review", "review it", "ag1", run_task
        )

    asyncio.run(_run())
    result = rows[0]["agents"][0]["result"]
    assert len(result) <= journal_mod.REPORT_CHARS
    assert result.strip().splitlines()[-1] == "ISSUES: 0"


def test_a_wake_with_two_long_reports_keeps_both_last_lines():
    from server.agents import wake

    payload = {
        "team_name": "pair",
        "agents": [
            {"name": "a", "agent_id": "a1", "result": _long_review()},
            {"name": "b", "agent_id": "b1", "result": _long_verify()},
        ],
    }
    text = wake.reports_text(payload)
    assert "ISSUES: 0" in text
    assert text.strip().splitlines()[-1] == "VERDICT: PASS"
    assert len(text) <= 2 * journal_mod.REPORT_CHARS + 1000

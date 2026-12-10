"""An agent that runs again from its stored record keeps its owner's rules.

A follow-up message starts a stopped agent again from its record
(server/tasks/agents.py resume_agent): a delegated agent, the agent of a
forked skill, a fork. Before the run is scheduled, the record must say who
owns the agent and how it may act (server/agents/runtime_support.py
saved_run): the owning session, the agent type, the read-only scope, the
isolation and where it asks. A record that does not say them in full is
refused. No default fills a gap, and the record never widens what the
caller may do now.

Each test runs the real run_agent, router, delegation tools, SendMessage
handler, approval gate and cards. Only the model is scripted, and the
executor of every approval action is a counter that writes nothing. The
person answers over HTTP as the chat's card does.
"""

import asyncio
import json
import os
import uuid

import pytest

from server.agent_tools import execute_send_message
from server.agents import journal as journal_mod
from server.agents.outcome import is_active
from server.agents.registry import agent_registry
from server.agents.runtime import run_agent
from server.agents.tool_access import read_only_scope
from server.approval import agent_asks, cards
from server.approval import registry as approval_registry
from server.approval.spec import ApprovalOutcome
from server.security import permissions
from server.tasks import agents as detached
from server.tasks import registry, shell
from tests.golden_harness import AgentCardPerson as Person
from tests.golden_harness import FakeBedrockClient, msg_end, msg_start, text_block, tool_use_block

CHILD_TASK = "make the ledger file [child]"
DELEGATIONS = {
    "Agent": ("Agent", {"report": "what you made", "task": CHILD_TASK, "agent_type": "general"}),
    "forked skill": ("Skill", {"skill_name": "ledger", "input": CHILD_TASK}),
}
CREATE = ("Write", {"path": "ledger.txt", "content": "4 rows"})
FOLLOW_UP = "Now make the ledger file again."


@pytest.fixture
def executions(tmp_path, monkeypatch):
    """A project with a forked skill, and the payload of every approval
    action that ran. No executor writes anything."""
    from server import skills
    from server.approval.bootstrap import register_defaults

    register_defaults()
    ran: list[dict] = []

    async def record_only(payload: dict) -> ApprovalOutcome:
        ran.append(payload)
        return ApprovalOutcome(ok=True, output="recorded")

    for spec in approval_registry._REGISTRY.values():
        monkeypatch.setattr(spec, "executor", record_only)
    folder = tmp_path / "skills" / "ledger"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text(
        "---\nname: ledger\ndescription: Keep the ledger in an agent.\ncontext: fork\n"
        "agent: general\n---\n\nDo what the request asks.\n"
    )
    monkeypatch.setattr(skills, "SKILLS_CONFIG_PATH", str(tmp_path / "skills_config.json"))
    monkeypatch.setattr(skills, "SKILLS", skills.load_skills(str(tmp_path / "skills")))
    monkeypatch.setenv("WHISPER_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(registry, "STORAGE_DIR", str(tmp_path))
    monkeypatch.setattr(registry, "DB_PATH", str(tmp_path / "tasks.db"))
    monkeypatch.setattr(shell, "OUTPUT_DIR", str(tmp_path / "background_output"))
    monkeypatch.setattr(permissions, "PERMISSIONS_PATH", str(tmp_path / "perm" / "p.json"))
    monkeypatch.setattr("server.costs.budget.check_budget", lambda session_id: None)
    monkeypatch.setattr(detached, "_sem", None)
    ws = tmp_path / "ws"
    ws.mkdir()
    for target in (
        "server.workspace.get_workspace_path",
        "server.workspace.state.get_workspace_path",
        "server.workspace.executors.get_workspace_path",
    ):
        monkeypatch.setattr(target, lambda: str(ws))
    return ran


class _Agents:
    """The model of several agents: each gets its own scripted rounds, picked
    by the [marker] in its first message."""

    def __init__(self, **scripts: list[list[dict]]):
        self.fakes = {marker: FakeBedrockClient(rounds) for marker, rounds in scripts.items()}

    def invoke_model_with_response_stream(self, modelId, contentType, accept, body):
        first = json.dumps(json.loads(body)["messages"][0])
        for marker, fake in self.fakes.items():
            if f"[{marker}]" in first:
                return fake.invoke_model_with_response_stream(modelId, contentType, accept, body)
        raise RuntimeError(f"an agent no script names ran: {first[:200]}")


def _calls(prefix: str, *calls) -> list[list[dict]]:
    rounds = [
        [msg_start(), *tool_use_block(f"{prefix}-{i}", name, args), *msg_end("tool_use")]
        for i, (name, args) in enumerate(calls)
    ]
    rounds.append([msg_start(), *text_block("done"), *msg_end()])
    return rounds


class _Stopped:
    """A background agent of a chat delegated a write to an agent it started
    with ``tool``, the person said no, and both agents ended. ``child_id`` is
    the delegated agent, whose record a follow-up starts again."""

    def __init__(self, monkeypatch, tool: str):
        self.session_id = f"recovery-{uuid.uuid4().hex[:8]}"
        # The delegated agent has the rounds of its first run, then the
        # rounds of the run that the follow-up starts: the write again.
        self.model = _Agents(
            parent=_calls("call", DELEGATIONS[tool]),
            child=[*_calls("call", CREATE), *_calls("again", CREATE)],
        )
        monkeypatch.setattr("server.chat.engine.anthropic._get_bedrock_client", lambda: self.model)
        with Person(self.session_id, approve=False) as person:
            asyncio.run(
                run_agent(
                    "keep the ledger [parent]",
                    agent_type="general",
                    model_id_override="test-model",
                    session_id=self.session_id,
                    asks_in_chat=True,
                    agent_name="lead",
                    depth=1,
                )
            )
        [card] = person.cards
        self.child_id = card["agent_id"]
        self.record_dir = journal_mod.load(self.child_id, self.session_id)["dir"]

    @property
    def child_requests(self) -> list[dict]:
        return self.model.fakes["child"].requests

    def meta(self) -> dict:
        with open(os.path.join(self.record_dir, "meta.json"), encoding="utf-8") as f:
            return json.load(f)

    def write_meta(self, meta: dict) -> None:
        with open(os.path.join(self.record_dir, "meta.json"), "w", encoding="utf-8") as f:
            json.dump(meta, f)

    def follow_up(self, *, session_id: str | None = None, from_chat=False, read_only=False):
        """Send the follow-up as a turn of ``session_id`` does (default: the
        owning chat) and wait for the run it starts, if any. Returns the
        reply of SendMessage."""
        caller = self.session_id if session_id is None else session_id

        async def go() -> dict:
            agent_asks.started_from_chat.set(from_chat)
            read_only_scope.set(read_only)
            message = {"to_agent_id": self.child_id, "content": FOLLOW_UP}
            reply = json.loads(execute_send_message(message, caller))
            run = detached._running.get(self.child_id)
            if run is not None:
                await asyncio.wait_for(run, timeout=20)
            return reply

        return asyncio.run(go())

    def nothing_waits(self) -> None:
        """No run of the agent is claimed, and no card waits on a person."""
        info = agent_registry.get(self.child_id)
        assert info is None or not is_active(info.status), info
        assert registry.list_tasks(session_id=self.session_id, active=True, kind="agent") == []
        assert self.child_id not in detached._running
        assert agent_asks.pending() == []
        assert [c for c in cards._cards.values() if c.session_id == self.session_id] == []


@pytest.mark.parametrize("tool", DELEGATIONS)
def test_a_recovered_agent_asks_its_owning_chat_and_yes_runs_the_call_once(
    monkeypatch, executions, tool
):
    stopped = _Stopped(monkeypatch, tool)
    assert executions == [], "the denied write of the first run ran"

    # Nothing in the caller's context says to ask: the record does.
    with Person(stopped.session_id, approve=True) as person:
        reply = stopped.follow_up()

    assert reply.get("resumed") is True, reply
    [card] = person.cards
    assert (card["session_id"], card["agent_id"]) == (stopped.session_id, stopped.child_id)
    assert (card["tool"], card["tool_use_id"]) == ("Write", "again-0")
    assert person.replies == [{"ok": True, "error": None}]
    assert [p["path"] for p in executions] == ["ledger.txt"]
    stopped.nothing_waits()


@pytest.mark.parametrize("tool", DELEGATIONS)
def test_a_no_to_a_recovered_agent_runs_nothing(monkeypatch, executions, tool):
    stopped = _Stopped(monkeypatch, tool)

    with Person(stopped.session_id, approve=False) as person:
        stopped.follow_up()

    assert len(person.cards) == 1
    result = stopped.child_requests[-1]["messages"][-1]["content"][0]["content"]
    assert result.startswith("[Denied] The user denied this Write call")
    assert executions == []
    stopped.nothing_waits()


@pytest.mark.parametrize("tool", DELEGATIONS)
def test_a_recovered_agent_with_no_person_to_ask_reads_only(monkeypatch, executions, tool):
    stopped = _Stopped(monkeypatch, tool)
    # The record of an agent that approved its own calls, started again by a
    # run that no person attends: nobody can approve the write.
    stopped.write_meta({**stopped.meta(), "asks_in_chat": False, "read_only": False})

    with Person(stopped.session_id, approve=True) as person:
        reply = stopped.follow_up(from_chat=False)

    assert reply.get("resumed") is True, reply
    assert person.cards == []
    assert executions == []
    assert journal_mod.load(stopped.child_id, stopped.session_id)["meta"]["read_only"] is True
    stopped.nothing_waits()


@pytest.mark.parametrize("tool", DELEGATIONS)
@pytest.mark.parametrize(
    "missing", ["session_id", "agent_type", "read_only", "isolation", "asks_in_chat", "meta.json"]
)
def test_a_record_with_a_missing_restriction_is_not_recovered(
    monkeypatch, executions, tool, missing
):
    stopped = _Stopped(monkeypatch, tool)
    requests_before = len(stopped.child_requests)
    if missing == "meta.json":
        os.remove(os.path.join(stopped.record_dir, "meta.json"))
    else:
        meta = stopped.meta()
        del meta[missing]
        stopped.write_meta(meta)

    with Person(stopped.session_id, approve=True) as person:
        reply = stopped.follow_up(from_chat=True)

    assert "error" in reply, reply
    assert len(stopped.child_requests) == requests_before, "the agent ran again"
    assert person.cards == []
    assert executions == []
    stopped.nothing_waits()


@pytest.mark.parametrize(
    "contradiction",
    [
        {"read_only": "false"},
        {"asks_in_chat": None},
        {"isolation": "container"},
        {"agent_type": "no-such-type"},
        {"agent_id": "another-agent"},
    ],
    ids=lambda c: next(iter(c)),
)
def test_a_record_with_a_restriction_that_cannot_be_read_is_not_recovered(
    monkeypatch, executions, contradiction
):
    stopped = _Stopped(monkeypatch, "Agent")
    requests_before = len(stopped.child_requests)
    stopped.write_meta({**stopped.meta(), **contradiction})

    with Person(stopped.session_id, approve=True) as person:
        reply = stopped.follow_up(from_chat=True)

    assert "error" in reply, reply
    assert len(stopped.child_requests) == requests_before
    assert (person.cards, executions) == ([], [])
    stopped.nothing_waits()


def _other_session_in_meta(stopped: _Stopped) -> str:
    stopped.write_meta({**stopped.meta(), "session_id": "another-chat"})
    return stopped.session_id


def _other_session_on_the_job_row(stopped: _Stopped) -> str:
    with registry._get_conn() as conn:
        conn.execute(
            "UPDATE agent_tasks SET session_id=? WHERE task_id=?",
            ("another-chat", stopped.child_id),
        )
    return stopped.session_id


def _job_row_meta(stopped: _Stopped, change) -> None:
    import json

    row = registry.get_task(stopped.child_id)
    meta = dict(row.get("meta") or {})
    change(meta)
    with registry._get_conn() as conn:
        conn.execute(
            "UPDATE agent_tasks SET meta=? WHERE task_id=?",
            (json.dumps(meta), stopped.child_id),
        )


def _another_type_in_the_record(stopped: _Stopped) -> str:
    from server.agents.config import AGENT_TYPES

    own = stopped.meta()["agent_type"]
    other = next(name for name in AGENT_TYPES if name != own)
    stopped.write_meta({**stopped.meta(), "agent_type": other})
    return stopped.session_id


def _no_type_on_the_job_row(stopped: _Stopped) -> str:
    _job_row_meta(stopped, lambda meta: meta.pop("agent_type", None))
    return stopped.session_id


OWNERSHIP_CONFLICTS = {
    "the record names another type than the job row": _another_type_in_the_record,
    "the job row names no type": _no_type_on_the_job_row,
    "a turn of another chat asks": lambda stopped: "another-chat",
    "a run with no session asks": lambda stopped: "",
    "the record names another chat": _other_session_in_meta,
    "the job row names another chat": _other_session_on_the_job_row,
}


@pytest.mark.parametrize("tool", DELEGATIONS)
@pytest.mark.parametrize("conflict", OWNERSHIP_CONFLICTS)
def test_an_agent_whose_ownership_conflicts_is_not_recovered(
    monkeypatch, executions, tool, conflict
):
    stopped = _Stopped(monkeypatch, tool)
    requests_before = len(stopped.child_requests)
    caller = OWNERSHIP_CONFLICTS[conflict](stopped)

    with (
        Person(stopped.session_id, approve=True) as owner,
        Person("another-chat", approve=True) as other,
    ):
        reply = stopped.follow_up(session_id=caller, from_chat=True)

    assert "error" in reply, reply
    assert len(stopped.child_requests) == requests_before, "the agent ran again"
    assert (owner.cards, other.cards) == ([], [])
    assert executions == []
    stopped.nothing_waits()


@pytest.mark.parametrize("tool", DELEGATIONS)
def test_a_saved_record_does_not_widen_a_read_only_caller(monkeypatch, executions, tool):
    stopped = _Stopped(monkeypatch, tool)
    assert stopped.meta()["read_only"] is False

    # A read-only run sends the follow-up: what it starts reads only.
    with Person(stopped.session_id, approve=True) as person:
        reply = stopped.follow_up(read_only=True)

    assert reply.get("resumed") is True, reply
    assert person.cards == []
    assert executions == []
    stopped.nothing_waits()


def test_the_runtime_refuses_a_record_that_its_caller_did_not_check(monkeypatch, executions):
    """run_agent reads the record again: a caller that skips the check of
    resume_agent starts nothing."""
    stopped = _Stopped(monkeypatch, "Agent")
    requests_before = len(stopped.child_requests)
    meta = stopped.meta()
    del meta["asks_in_chat"]
    stopped.write_meta(meta)

    result = asyncio.run(
        run_agent(
            FOLLOW_UP,
            agent_type="general",
            model_id_override="test-model",
            session_id=stopped.session_id,
            resume_agent_id=stopped.child_id,
            depth=1,
        )
    )

    assert result.status == "failed" and "cannot continue" in result.output
    assert len(stopped.child_requests) == requests_before
    assert executions == []


def test_the_runtime_keeps_the_saved_restrictions_of_a_run_its_caller_loosened(
    monkeypatch, executions
):
    stopped = _Stopped(monkeypatch, "Agent")

    async def go():
        # The caller passes no policy: the record says a person decides.
        from server.agents.messaging import message_bus

        message_bus.send("main", stopped.child_id, FOLLOW_UP, follow_up=True)
        return await run_agent(
            FOLLOW_UP,
            agent_type="general",
            model_id_override="test-model",
            session_id=stopped.session_id,
            resume_agent_id=stopped.child_id,
            follow_up_queued=True,
            asks_in_chat=False,
            depth=1,
        )

    with Person(stopped.session_id, approve=False) as person:
        asyncio.run(go())

    assert len(person.cards) == 1, "the run approved its own gated call"
    assert executions == []

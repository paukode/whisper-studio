"""The brief of an agent: a free task plus the parts a caller forgets
(server/agents/brief.py). The Agent tool and a Team member use the same
parts, and the server builds the one text the agent reads."""

import asyncio
import json

import pytest

from server.agents.brief import BRIEF_PROPERTIES, BRIEF_REQUIRED, compose
from server.tool_inputs import ToolInputError


def test_the_agent_reads_the_task_then_each_part_that_was_given():
    text = compose(
        {
            "task": "Update the docs for the new storage layout.",
            "known": "Sessions are files now.",
            "scope": "Edit only docs/.",
            "report": "The files you changed.",
        }
    )
    assert text == (
        "Update the docs for the new storage layout.\n\n"
        "## What is already known\nSessions are files now.\n\n"
        "## Limits\nEdit only docs/.\n\n"
        "## Report back\nThe files you changed."
    )


def test_a_task_of_any_length_and_shape_is_kept_whole():
    task = "# Goal\n" + "Do the work.\n" * 5000
    text = compose({"task": task, "report": "A verdict."})
    assert text.startswith(task.strip())
    assert "## Limits" not in text and "## What is already known" not in text


@pytest.mark.parametrize(
    ("given", "names"),
    [
        ({"report": "x"}, "`task`"),
        ({"task": "  ", "report": "x"}, "`task`"),
        ({"task": "x"}, "`report`"),
        ({"task": "x", "report": ""}, "`report`"),
    ],
)
def test_a_brief_with_an_empty_required_part_is_refused(given, names):
    with pytest.raises(ToolInputError, match=names):
        compose(given)


def test_the_agent_tools_and_a_team_member_share_the_parts():
    from server.agent_tools.schemas import SPAWN_AGENT_TOOL, TEAM_CREATE_TOOL
    from server.agents.tools import SPAWN_AGENT_TOOL as CHILD_AGENT_TOOL

    member = TEAM_CREATE_TOOL["input_schema"]["properties"]["agents"]["items"]
    for schema in (SPAWN_AGENT_TOOL["input_schema"], CHILD_AGENT_TOOL["input_schema"], member):
        assert set(BRIEF_PROPERTIES) <= set(schema["properties"])
        assert set(BRIEF_REQUIRED) <= set(schema["required"])
        assert "context" not in schema["properties"]
    assert "no knowledge of this conversation" in SPAWN_AGENT_TOOL["description"]


def test_an_agent_call_with_no_report_starts_no_agent(monkeypatch):
    from server.agent_tools import spawn

    async def never(*a, **kw):
        raise AssertionError("no agent may start")

    monkeypatch.setattr("server.agents.runtime.run_agent", never)
    out = asyncio.run(spawn.execute_spawn_agent({"task": "Look around"}, "s1", "m"))
    assert out.startswith("Error:") and "`report`" in out


def test_a_team_with_one_thin_member_starts_no_agent(monkeypatch):
    from server.agent_tools import teams

    async def never(*a, **kw):
        raise AssertionError("no agent may start")

    monkeypatch.setattr("server.agents.runtime.run_agent", never)
    members = [
        {"name": "a", "task": "Read the code", "report": "What it does"},
        {"name": "b", "task": "Read the tests"},
    ]
    out = asyncio.run(teams.execute_team_create({"team_name": "t", "agents": members}, "s1", "m"))
    assert "Member b" in json.loads(out)["error"]


def test_the_final_report_answers_the_brief_first():
    from server.agents.journal import REPORT_TEMPLATE

    assert "what the brief asked you to report back" in REPORT_TEMPLATE
    for line in ("LEFT AS IT WAS", "OUTSIDE THE TASK", "NOT CHECKED"):
        assert line in REPORT_TEMPLATE

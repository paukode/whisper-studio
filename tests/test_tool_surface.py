"""The tool surface: what a model sees, and the id each call has.

server/tool_surface.py names a tool with one job by its own name (``Read``)
and each job of a merged tool by the name and the action (``Cron.create``).
A model sees a merged tool as one tool. These tests pin how the surface
relates to the definitions, never a count or a list of names.
"""

import re

import pytest

from server import tool_surface
from server.chat.tool_partition import CHAT_CORE_TOOLS, CORE_TOOLS
from server.chat.tool_pool import assemble_definitions, assemble_full_catalog
from server.tool_dispatch import resolve_calls, resolved_call
from server.tool_inputs import ToolInputError, schemas_for_tools, validate_tool_input

_NAME = r"(?:[A-Z][a-z]+|[A-Z]{2,3}){1,3}"


def _builtin(definitions):
    from server.skills import TOOLS as SKILL_TOOLS

    passes_through = {t["name"] for t in SKILL_TOOLS}
    return [
        t
        for t in definitions
        if not t["name"].startswith("mcp__") and t["name"] not in passes_through
    ]


@pytest.fixture(scope="module")
def definitions():
    return assemble_definitions(ultracode=True)


@pytest.fixture(scope="module")
def surface():
    return assemble_full_catalog(ultracode=True)


def test_no_job_id_reaches_a_model(surface):
    names = {t["name"] for t in surface}
    assert not names & tool_surface.MERGED_IDS
    assert not [n for n in names if "." in n]
    assert len(names) == len(surface)


def test_every_builtin_id_is_a_name_or_a_name_and_an_action(definitions):
    """A new built-in tool is one PascalCase name, or one job of a merged
    tool that server/tool_surface.py lists. Only tools from outside the app
    (MCP, plugins, a skill's own tool) keep a name of their own form."""
    for tool in _builtin(definitions):
        name = tool["name"]
        if "." in name:
            assert name in tool_surface.MERGED_IDS, f"{name} is no job of a merged tool"
        else:
            assert re.fullmatch(_NAME, name), name
            assert not tool_surface.is_merged(name), f"{name} needs an action"


def test_surface_tools_are_pascal_case_words(definitions, surface):
    own = tool_surface.surface_names(t["name"] for t in _builtin(definitions))
    for tool in surface:
        if tool["name"] in own:
            assert re.fullmatch(_NAME, tool["name"]), tool["name"]


def test_every_job_of_a_merged_tool_has_a_definition(definitions):
    defined = {t["name"] for t in definitions}
    assert tool_surface.MERGED_IDS <= defined


def test_the_core_set_names_surface_tools(surface):
    names = {t["name"] for t in surface}
    assert CORE_TOOLS <= names
    assert CHAT_CORE_TOOLS <= names | {"Memory"}


def test_every_action_reaches_its_job_with_the_input_of_that_job():
    for spec in tool_surface.MERGED:
        if not isinstance(spec, tool_surface.Actions):
            continue
        for action in spec.actions:
            name, given = tool_surface.resolve(spec.name, {"action": action})
            assert name == f"{spec.name}.{action}"
            assert "action" not in given
            for key, value in spec.fixed.get(action, {}).items():
                assert given[key] == value


def test_a_merged_tool_shows_every_argument_of_its_jobs(definitions, surface):
    by_id = {t["name"]: t for t in definitions}
    by_surface = {t["name"]: t for t in surface}
    for spec in tool_surface.MERGED:
        if not isinstance(spec, tool_surface.Actions) or spec.name not in by_surface:
            continue
        shown = by_surface[spec.name]["input_schema"]["properties"]
        assert shown["action"]["enum"] == [a for a in spec.actions if f"{spec.name}.{a}" in by_id]
        for action in spec.actions:
            own = by_id[f"{spec.name}.{action}"]["input_schema"].get("properties") or {}
            assert set(own) - set(spec.fixed.get(action, {})) <= set(shown), (spec.name, action)


def test_a_wrong_action_is_refused_with_the_actions_it_has():
    with pytest.raises(ToolInputError) as err:
        tool_surface.resolve("Cron", {"action": "explode"})
    assert "create" in str(err.value) and "delete" in str(err.value)
    with pytest.raises(ToolInputError):
        tool_surface.resolve("Cron", {})


def test_write_is_a_new_file_or_a_whole_rewrite(tmp_path, monkeypatch):
    monkeypatch.setattr("server.workspace.state.get_workspace_path", lambda: str(tmp_path))
    (tmp_path / "old.txt").write_text("x")
    assert tool_surface.resolve("Write", {"path": "old.txt", "content": "y"})[0] == (
        "Write.replace"
    )
    assert tool_surface.resolve("Write", {"path": "new.txt", "content": "y"})[0] == ("Write.create")
    outside = {"path": "old.txt", "content": "y", "destination_path": "~/Downloads/old.txt"}
    assert tool_surface.resolve("Write", outside)[0] == "Write.create"


def test_visual_needs_one_of_svg_and_spec():
    assert tool_surface.resolve("Visual", {"title": "t", "svg": "<svg/>"})[0] == "Visual.diagram"
    assert tool_surface.resolve("Visual", {"title": "t", "spec": {}})[0] == "Visual.chart"
    for bad in ({"title": "t"}, {"title": "t", "svg": "<svg/>", "spec": {}}):
        with pytest.raises(ToolInputError):
            tool_surface.resolve("Visual", bad)


def test_skill_runs_a_named_skill_or_lists_them():
    assert tool_surface.resolve("Skill", {"skill_name": "docx", "input": "x"})[0] == "Skill.run"
    assert tool_surface.resolve("Skill", {}) == ("Skill.list", {})


def test_a_round_gives_each_call_its_id(surface):
    schemas = schemas_for_tools(surface)
    calls = [
        {"id": "a", "name": "Read", "input": {"path": "x.py"}},
        {"id": "b", "name": "Cron", "input": {"action": "list"}},
        {"id": "c", "name": "UseTool", "input": {"name": "Cron", "arguments": {"action": "list"}}},
        {"id": "d", "name": "Cron.list", "input": {}},
        {"id": "e", "name": "Cron", "input": {"action": "nope"}},
        {"id": "f", "name": "NoSuchTool", "input": {}},
    ]
    out, refused, dispatched = resolve_calls(calls, schemas)
    assert [(c["name"], c["input"]) for c in out[:3]] == [
        ("Read", {"path": "x.py"}),
        ("Cron.list", {}),
        ("Cron.list", {}),
    ]
    assert dispatched == {"c"}
    assert set(refused) == {"d", "e", "f"}
    # A job id is refused with the call to make instead.
    assert tool_surface.mention("Cron.list") in refused["d"]


def test_a_call_read_from_the_conversation_has_its_id():
    block = {"name": "Job", "input": {"action": "output", "task_id": "t1"}}
    assert resolved_call(block) == ("Job.output", {"task_id": "t1"})
    nested = {"name": "UseTool", "input": {"name": "Read", "arguments": {"path": "a"}}}
    assert resolved_call(nested) == ("Read", {"path": "a"})


def test_a_call_is_the_reverse_of_its_id():
    for name, given in (
        ("Cron", {"action": "create", "name": "n"}),
        ("Terminal", {"action": "run", "command": "ls"}),
        ("Read", {"path": "a"}),
        ("Visual", {"title": "t", "svg": "<svg/>"}),
    ):
        assert tool_surface.as_call(*tool_surface.resolve(name, given)) == (name, given)


def test_a_job_passes_its_own_schema(surface):
    """The schema of a merged tool cannot say which arguments an action
    needs, so the schema of the job does it after the call has its id."""
    from server.tool_dispatch import with_job_schemas

    schemas = with_job_schemas(schemas_for_tools(surface))
    name, given = tool_surface.resolve("Tasks", {"action": "update", "task_id": "1"})
    with pytest.raises(ToolInputError):
        validate_tool_input(name, given, schemas)  # status is missing
    name, given = tool_surface.resolve(
        "Tasks", {"action": "update", "task_id": "1", "status": "completed"}
    )
    validate_tool_input(name, given, schemas)


def test_prose_names_an_id_the_way_a_model_calls_it():
    assert tool_surface.mention("Read") == "Read"
    assert tool_surface.mention("Cron.create") == "Cron (action create)"
    assert tool_surface.mention("Write.replace") == "Write"
    assert tool_surface.mention("mcp__x__y") == "mcp__x__y"

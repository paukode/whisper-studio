"""The tool surface: what a model sees, and the handler each call stands for.

server/tool_surface.py gives every model the same PascalCase tools, with the
variants of one capability as an ``action`` argument. These tests pin how the
surface relates to the handler catalog, never a count or a list of names.
"""

import re

import pytest

from server import tool_surface
from server.chat.tool_partition import CHAT_CORE_TOOLS, CORE_TOOLS
from server.chat.tool_pool import assemble_full_catalog, assemble_handler_catalog
from server.tool_dispatch import resolve_calls, resolved_call
from server.tool_inputs import ToolInputError, schemas_for_tools, validate_tool_input


@pytest.fixture(scope="module")
def handlers():
    return assemble_handler_catalog(ultracode=True)


@pytest.fixture(scope="module")
def surface():
    return assemble_full_catalog(ultracode=True)


def test_no_handler_name_reaches_a_model(handlers, surface):
    names = {t["name"] for t in surface}
    assert not names & tool_surface.HANDLER_NAMES
    assert len(names) == len(surface)


def test_every_builtin_handler_has_a_place(handlers):
    """A new built-in handler must be given a surface tool or be removed on
    purpose. Only tools from outside the app (MCP, plugins, a skill's own
    tool) pass through under their own name."""
    from server.skills import TOOLS as SKILL_TOOLS

    passes_through = {t["name"] for t in SKILL_TOOLS}
    for tool in handlers:
        name = tool["name"]
        if name.startswith("mcp__") or name in passes_through:
            continue
        assert name in tool_surface.HANDLER_NAMES, f"{name} has no surface tool"


def test_surface_tools_are_pascal_case_words(surface):
    for tool in surface:
        if tool_surface.is_surface(tool["name"]):
            assert re.fullmatch(r"(?:[A-Z][a-z]+|[A-Z]{2,3}){1,3}", tool["name"]), tool["name"]


def test_a_removed_handler_is_offered_to_no_model(handlers, surface):
    offered = set()
    for tool in surface:
        if not tool_surface.is_surface(tool["name"]):
            continue
        spec = tool_surface._BY_NAME[tool["name"]]
        offered |= set(spec.handlers)
    assert not offered & tool_surface.REMOVED
    assert tool_surface.REMOVED <= {t["name"] for t in handlers} | tool_surface.REMOVED


def test_the_core_set_names_surface_tools(surface):
    names = {t["name"] for t in surface}
    assert CORE_TOOLS <= names
    assert CHAT_CORE_TOOLS <= names | {"Memory"}


def test_every_action_reaches_its_handler_with_that_handlers_input(handlers, surface):
    by_handler = schemas_for_tools(handlers)
    for spec in tool_surface.SURFACE:
        if not isinstance(spec, tool_surface.Actions):
            continue
        for action, handler in spec.actions.items():
            if handler not in by_handler:
                continue
            name, given = tool_surface.to_handler(spec.name, {"action": action})
            assert name == handler
            assert "action" not in given
            for key, value in spec.fixed.get(action, {}).items():
                assert given[key] == value


def test_a_merged_tool_shows_every_argument_of_its_handlers(handlers, surface):
    by_handler = {t["name"]: t for t in handlers}
    by_surface = {t["name"]: t for t in surface}
    for spec in tool_surface.SURFACE:
        if not isinstance(spec, tool_surface.Actions) or spec.name not in by_surface:
            continue
        shown = by_surface[spec.name]["input_schema"]["properties"]
        assert shown["action"]["enum"] == [a for a, h in spec.actions.items() if h in by_handler]
        for action, handler in spec.actions.items():
            if handler not in by_handler:
                continue
            own = by_handler[handler]["input_schema"].get("properties") or {}
            assert set(own) - set(spec.fixed.get(action, {})) <= set(shown), (spec.name, action)


def test_a_wrong_action_is_refused_with_the_actions_it_has():
    with pytest.raises(ToolInputError) as err:
        tool_surface.to_handler("Cron", {"action": "explode"})
    assert "create" in str(err.value) and "delete" in str(err.value)
    with pytest.raises(ToolInputError):
        tool_surface.to_handler("Cron", {})


def test_write_is_a_new_file_or_a_whole_rewrite(tmp_path, monkeypatch):
    monkeypatch.setattr("server.workspace.state.get_workspace_path", lambda: str(tmp_path))
    (tmp_path / "old.txt").write_text("x")
    assert tool_surface.to_handler("Write", {"path": "old.txt", "content": "y"})[0] == (
        "ws_write_file"
    )
    assert tool_surface.to_handler("Write", {"path": "new.txt", "content": "y"})[0] == (
        "ws_create_file"
    )
    outside = {"path": "old.txt", "content": "y", "destination_path": "~/Downloads/old.txt"}
    assert tool_surface.to_handler("Write", outside)[0] == "ws_create_file"


def test_visual_needs_one_of_svg_and_spec():
    assert tool_surface.to_handler("Visual", {"title": "t", "svg": "<svg/>"})[0] == "create_visual"
    assert tool_surface.to_handler("Visual", {"title": "t", "spec": {}})[0] == "create_chart"
    for bad in ({"title": "t"}, {"title": "t", "svg": "<svg/>", "spec": {}}):
        with pytest.raises(ToolInputError):
            tool_surface.to_handler("Visual", bad)


def test_skill_runs_a_named_skill_or_lists_them():
    assert tool_surface.to_handler("Skill", {"skill_name": "docx", "input": "x"})[0] == (
        "skill_invoke"
    )
    assert tool_surface.to_handler("Skill", {}) == ("skill_list", {})


def test_a_round_turns_surface_calls_into_handler_calls(surface):
    schemas = schemas_for_tools(surface)
    calls = [
        {"id": "a", "name": "Read", "input": {"path": "x.py"}},
        {"id": "b", "name": "Cron", "input": {"action": "list"}},
        {"id": "c", "name": "UseTool", "input": {"name": "Cron", "arguments": {"action": "list"}}},
        {"id": "d", "name": "ws_read_file", "input": {"path": "x.py"}},
        {"id": "e", "name": "Cron", "input": {"action": "nope"}},
        {"id": "f", "name": "NoSuchTool", "input": {}},
    ]
    out, refused, dispatched = resolve_calls(calls, schemas)
    assert [(c["name"], c["input"]) for c in out[:3]] == [
        ("ws_read_file", {"path": "x.py"}),
        ("cron_list", {}),
        ("cron_list", {}),
    ]
    assert dispatched == {"c"}
    assert set(refused) == {"d", "e", "f"}
    # A handler name is refused with the name to use instead.
    assert tool_surface.mention("ws_read_file") in refused["d"]


def test_a_call_read_from_the_conversation_is_its_handler_call():
    block = {"name": "Job", "input": {"action": "output", "task_id": "t1"}}
    assert resolved_call(block) == ("task_output", {"task_id": "t1"})
    nested = {"name": "UseTool", "input": {"name": "Read", "arguments": {"path": "a"}}}
    assert resolved_call(nested) == ("ws_read_file", {"path": "a"})
    # A stored call from before the surface keeps its handler name.
    assert resolved_call({"name": "ws_grep", "input": {"pattern": "x"}})[0] == "ws_grep"


def test_a_handler_call_passes_its_own_schema(handlers, surface):
    """The surface schema of a merged tool cannot say which arguments an
    action needs, so the handler's own schema does it after the call is
    resolved."""
    from server.tool_dispatch import with_handler_schemas

    schemas = with_handler_schemas(schemas_for_tools(surface))
    name, given = tool_surface.to_handler("Tasks", {"action": "update", "task_id": "1"})
    with pytest.raises(ToolInputError):
        validate_tool_input(name, given, schemas)  # status is missing
    name, given = tool_surface.to_handler(
        "Tasks", {"action": "update", "task_id": "1", "status": "completed"}
    )
    validate_tool_input(name, given, schemas)


def test_prose_names_a_handler_the_way_a_model_calls_it():
    assert tool_surface.mention("ws_read_file") == "Read"
    assert tool_surface.mention("cron_create") == "Cron (action create)"
    assert "git status" in tool_surface.mention("git_status")
    assert tool_surface.mention("mcp__x__y") == "mcp__x__y"

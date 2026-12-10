"""The workflow tools reach the WIRE exactly when the turn's Ultracode switch
is on, at every thinking level.

``assemble_full_catalog(ultracode=True)`` is covered directly (see
test_workflow_tools_routes.py), but the catalog the ENGINE builds per round is
a second reader of the switch, and ToolSearch is a third. When one of them
dropped it, a turn got a system prompt telling it to "write a workflow script
and run it" while the Workflow tool was not in its tools array, so the model
fell back to Agent and no workflow was ever launched.

These tests sit at that altitude: ``_assemble_round_tools`` is the function
whose return value becomes the provider request's tool list
(runner.py, ``ctx.adapter.stream_round(messages, tools, ...)``), and
``route_tool("ToolSearch", ...)`` is what a search in that round answers from.
The one carrier is ``TurnContext.ultracode``. The thinking level
(``effort_label``) decides nothing here: that independence is the contract.
"""

import asyncio
import json

import pytest

from server.chat.engine.policy import CHAT_POLICY
from server.chat.engine.runner import TurnContext, _assemble_round_tools
from server.infrastructure.effort import EFFORT_ORDER
from server.tool_router import route_tool
from server.tool_surface import name_of, surface_names

# The names a model calls these handlers by (server/tool_surface.py).
WORKFLOW_TOOLS = set(
    surface_names({"Workflow.run", "Workflow.status", "Workflow.save", "Workflow.list"})
)

# Every thinking level a turn can carry, plus None (a model with no ladder).
LEVELS = [None, *EFFORT_ORDER]


def _ctx(effort_label: str | None, ultracode: bool | None = None) -> TurnContext:
    """A chat TurnContext as server/chat/routes.py builds one: no
    ``tool_catalog`` override, so the engine assembles the round's tools.
    ``ultracode=None`` leaves the field at its default, as an on-device turn,
    an agent, a cron run and a headless run do."""
    extra = {} if ultracode is None else {"ultracode": ultracode}
    return TurnContext(
        cost_source="chat",
        session_id="sess-ultracode",
        model_key="opus5.0",
        model_id="test-model",
        messages=[],
        adapter=object(),
        policy=CHAT_POLICY,
        loop=None,
        executor=None,
        effort_label=effort_label,
        **extra,
    )


def _names(ctx: TurnContext) -> set[str]:
    tools, _core = _assemble_round_tools(ctx)
    return {t["name"] for t in tools}


def _search(ultracode: bool) -> set[str]:
    """What ToolSearch finds for the Workflow tools, called the way the tool
    batch calls it for a turn with this switch state."""

    async def run():
        output, _ = await route_tool(
            "ToolSearch",
            {"query": "select:" + ",".join(sorted(WORKFLOW_TOOLS))},
            loop=asyncio.get_running_loop(),
            executor=None,
            transcript="",
            attachments=None,
            session_id="",
            model_id="test-model",
            tool_use_id="t0",
            ultracode=ultracode,
        )
        return {m["name"] for m in json.loads(output)["matches"]}

    return asyncio.run(run())


@pytest.mark.parametrize("level", LEVELS)
def test_switch_on_advertises_the_workflow_tools_at_every_level(level):
    missing = WORKFLOW_TOOLS - _names(_ctx(level, ultracode=True))
    assert not missing, f"a round with Ultracode on at {level!r} is missing {sorted(missing)}"


@pytest.mark.parametrize("level", LEVELS)
def test_switch_off_never_advertises_them_at_any_level(level):
    # The deepest level alone does not orchestrate: only the switch does.
    assert not (WORKFLOW_TOOLS & _names(_ctx(level, ultracode=False)))


@pytest.mark.parametrize("level", LEVELS)
def test_the_level_changes_nothing_in_the_tools_array(level):
    for on in (True, False):
        assert _names(_ctx(level, ultracode=on)) == _names(_ctx("medium", ultracode=on))


def test_a_context_that_does_not_set_the_switch_gets_no_workflow_tools():
    # The default is off: an on-device turn, an agent, a cron run and a
    # headless run build their TurnContext without the field.
    assert _ctx("max").ultracode is False
    assert not (WORKFLOW_TOOLS & _names(_ctx("max")))


def test_an_effort_label_never_switches_orchestration_on():
    # "ultracode" was once a level. As a label it is now an unknown string and
    # turns nothing on.
    assert "ultracode" not in EFFORT_ORDER
    assert not (WORKFLOW_TOOLS & _names(_ctx("ultracode")))


def test_switch_on_keeps_the_ordinary_tools_too():
    # The switch ADDS to the catalog; it must not displace the normal pool.
    on, off = _names(_ctx("low", ultracode=True)), _names(_ctx("low", ultracode=False))
    assert name_of("Agent") in on and name_of("Job.status") in on
    assert on - off == WORKFLOW_TOOLS and off <= on


def test_workflow_tools_are_advertised_not_deferred():
    """They are core (tool_partition), so progressive disclosure must never
    hide them behind a ToolSearch round: a turn with Ultracode on has to be
    able to call the Workflow tool at once."""
    tools, core_count = _assemble_round_tools(_ctx("low", ultracode=True))
    if core_count is None:  # progressive_tools off: everything is advertised
        return
    core = {t["name"] for t in tools[:core_count]}
    assert WORKFLOW_TOOLS <= core


@pytest.mark.parametrize("on", [True, False])
def test_tool_search_sees_the_same_catalog_as_the_round(on):
    """A search from a round finds the Workflow tools exactly when the round's
    own array holds them: never a tool the round cannot call, never a miss
    for one it can."""
    in_round = WORKFLOW_TOOLS & _names(_ctx("high", ultracode=on))
    assert _search(on) == in_round
    assert bool(in_round) is on

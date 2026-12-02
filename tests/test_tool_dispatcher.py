"""The dispatcher tool and the fixed tools array (server/tool_dispatch.py).

A tool found mid-turn never joins the running turn's tools array: its schema
arrives as a tool_search result and the model calls it through use_tool. A
dispatcher call is resolved to the real call before any lifecycle step, so
every gate judges the real tool. The provider cases run a whole turn through
each adapter with its existing fake.
"""

import asyncio
import copy
import json
import uuid
from types import SimpleNamespace

import pytest

import server.tool_executor as te
from server.agents.tool_access import ToolScope
from server.tool_dispatch import (
    DISPATCH_SURFACE_NAME,
    DISPATCH_TOOL,
    DISPATCH_TOOL_NAME,
    SEARCH_SURFACE_NAME,
    resolve_calls,
    resolved_call,
)
from server.tool_surface import mention, name_of, to_handler

READ = {
    "type": "object",
    "properties": {"path": {"type": "string"}},
    "required": ["path"],
    "additionalProperties": False,
}
WRITE = {
    "type": "object",
    "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
    "required": ["path", "content"],
    "additionalProperties": False,
}
SCHEMAS = {
    "ws_read_file": READ,
    "ws_write_file": WRITE,
    "probe": READ,
    DISPATCH_TOOL_NAME: DISPATCH_TOOL["input_schema"],
}


def _via(name, arguments, *, id="call"):
    return {
        "type": "tool_use",
        "id": id,
        "name": DISPATCH_TOOL_NAME,
        "input": {"name": name, "arguments": arguments},
    }


def _direct(name, arguments, *, id="call"):
    return {"type": "tool_use", "id": id, "name": name, "input": arguments}


@pytest.fixture
def seen(monkeypatch):
    """Record what the hooks, the loop guard and the router are handed."""
    from server.chat import loop_guard

    log = {"hooks": [], "dispatch": [], "guard": []}

    async def hooks(event, payload, **kwargs):
        log["hooks"].append((event, payload["tool_name"], copy.deepcopy(payload["tool_input"])))
        return SimpleNamespace(blocked=False, contexts=[], updated_input=None, findings=None)

    async def dispatch(name, tool_input, **kwargs):
        log["dispatch"].append((name, {k: v for k, v in tool_input.items() if k[:2] != "__"}))
        return f"ran {name}", []

    real_before = loop_guard.before_call

    def before(scope, name, given):
        log["guard"].append(name)
        return real_before(scope, name, given)

    monkeypatch.setattr(te, "run_hooks", hooks)
    monkeypatch.setattr(te, "route_tool", dispatch)
    monkeypatch.setattr(loop_guard, "before_call", before)
    return log


def _batch(uses, *, safe=lambda name: False, **kw):
    async def run():
        return await te.execute_tool_batch(
            uses,
            tool_schemas=kw.pop("schemas", SCHEMAS),
            is_concurrent_safe=safe,
            loop=asyncio.get_running_loop(),
            executor=None,
            transcript="",
            attachments=None,
            session_id="dispatch-session",
            session_denials={},
            model_id="",
            plan_mode=kw.pop("plan_mode", False),
            **kw,
        )

    return asyncio.run(run())


# ── the helper every history reader uses ────────────────────────────────────


def test_resolved_call_reads_a_dispatcher_call_as_the_tool_it_named():
    assert resolved_call(_via("ws_read_file", {"path": "a.txt"})) == (
        "ws_read_file",
        {"path": "a.txt"},
    )
    assert resolved_call(_direct("ws_read_file", {"path": "a.txt"})) == (
        "ws_read_file",
        {"path": "a.txt"},
    )
    # No arguments: a tool that takes none.
    block = {"name": DISPATCH_TOOL_NAME, "input": {"name": "task_list"}}
    assert resolved_call(block) == ("task_list", {})
    # Arguments sent as a JSON string are the same object.
    block = {"name": DISPATCH_TOOL_NAME, "input": {"name": "probe", "arguments": '{"path": "a"}'}}
    assert resolved_call(block) == ("probe", {"path": "a"})


@pytest.mark.parametrize(
    "given",
    [
        {},
        {"name": ""},
        {"name": 3, "arguments": {}},
        {"name": "probe", "arguments": [1]},
        {"name": "probe", "arguments": "not json"},
        {"name": DISPATCH_TOOL_NAME, "arguments": {"name": "probe", "arguments": {}}},
    ],
)
def test_a_dispatcher_call_that_names_no_tool_stays_a_dispatcher_call(given):
    name, _ = resolved_call({"name": DISPATCH_TOOL_NAME, "input": given})
    assert name == DISPATCH_TOOL_NAME
    calls, refused, dispatched = resolve_calls(
        [{"id": "x", "name": DISPATCH_TOOL_NAME, "input": given}], SCHEMAS
    )
    assert calls[0]["name"] == DISPATCH_TOOL_NAME
    assert list(refused) == ["x"] and not dispatched


# ── the tool batch ──────────────────────────────────────────────────────────


def test_every_lifecycle_step_sees_the_real_tool(seen):
    use = _via("ws_read_file", {"path": "a.txt"})
    emitted = copy.deepcopy(use)
    (state,) = _batch([use], guard_scope=f"g-{uuid.uuid4().hex}")

    assert use == emitted, "the model's own call is left as it was emitted"
    assert state.tool_name == "ws_read_file" and state.tool_id == "call"
    assert state.status == "completed" and state.output == "ran ws_read_file"
    assert seen["guard"] == ["ws_read_file"]
    assert {(name, given["path"]) for _, name, given in seen["hooks"]} == {
        ("ws_read_file", "a.txt")
    }
    assert seen["dispatch"] == [("ws_read_file", {"path": "a.txt"})]


def test_a_dispatched_call_and_a_direct_call_behave_the_same(seen):
    direct = _batch([_direct("ws_read_file", {"path": "a.txt"})])[0]
    via = _batch([_via("ws_read_file", {"path": "a.txt"})])[0]
    assert (via.tool_name, via.status, via.output) == (
        direct.tool_name,
        direct.status,
        direct.output,
    )
    assert seen["dispatch"][0] == seen["dispatch"][1]
    assert seen["hooks"][: len(seen["hooks"]) // 2] == seen["hooks"][len(seen["hooks"]) // 2 :]


def test_the_result_frame_and_the_cap_name_the_real_tool(seen):
    states = _batch([_via("ws_read_file", {"path": "a.txt"})])
    results, frames, _, _ = asyncio.run(te.process_tool_results(states))
    frame = json.loads(frames[0])
    assert frame["skill_result"] == "ws_read_file" and frame["tool_use_id"] == "call"
    assert results == [
        {"type": "tool_result", "tool_use_id": "call", "content": "ran ws_read_file"}
    ]


def test_invalid_arguments_return_the_schema_and_reach_nothing(seen):
    (state,) = _batch([_via("ws_write_file", {"path": "a.txt"})])
    assert state.status == "skipped" and state.tool_name == "ws_write_file"
    assert state.output.startswith("[Refused] This call did not run.")
    assert json.dumps(WRITE) in state.output, "the schema to correct the call with"
    assert seen["hooks"] == [] and seen["dispatch"] == []
    # A direct call's refusal stays short: its schema is in the tools array.
    (direct,) = _batch([_direct("ws_write_file", {"path": "a.txt"})])
    assert json.dumps(WRITE) not in direct.output


@pytest.mark.parametrize(
    ("given", "says"),
    [
        ({"name": "no_such_tool", "arguments": {}}, "not a tool you can call here"),
        ({"name": DISPATCH_TOOL_NAME, "arguments": {}}, "cannot call itself"),
        ({"arguments": {"path": "a"}}, "needs `name`"),
    ],
)
def test_a_dispatcher_call_with_no_real_target_is_refused_with_the_reason(seen, given, says):
    use = {"type": "tool_use", "id": "call", "name": DISPATCH_TOOL_NAME, "input": given}
    (state,) = _batch([use])
    assert state.status == "skipped"
    assert state.output.startswith("[Refused]") and says in state.output
    assert seen["hooks"] == [] and seen["dispatch"] == [] and seen["guard"] == []


def test_a_refused_dispatcher_call_does_not_stop_its_siblings(seen):
    states = _batch(
        [
            _via("no_such_tool", {}, id="a"),
            _via("probe", {"path": "p"}, id="b"),
        ]
    )
    assert [s.status for s in states] == ["skipped", "completed"]
    assert seen["dispatch"] == [("probe", {"path": "p"})]


def test_plan_mode_judges_the_resolved_tool(seen):
    (state,) = _batch([_via("ws_write_file", {"path": "a.txt", "content": "x"})], plan_mode=True)
    assert state.status == "skipped" and state.output.startswith("[Plan Mode]")
    assert state.side_effects[0]["plan_blocked"]["tool_name"] == "ws_write_file"
    assert seen["dispatch"] == []
    (read,) = _batch([_via("ws_read_file", {"path": "a.txt"})], plan_mode=True)
    assert read.status == "completed"


def test_an_agent_reaches_nothing_through_the_dispatcher_it_may_not_call(seen):
    """The scope is checked on the resolved name, whether or not the
    dispatcher itself is one of the agent's tools."""
    for permitted in ({"ws_read_file"}, {"ws_read_file", DISPATCH_TOOL_NAME}):
        scope = ToolScope(permitted=frozenset(permitted))
        states = _batch(
            [
                _via("ws_write_file", {"path": "a.txt", "content": "x"}, id="w"),
                _via("ws_read_file", {"path": "a.txt"}, id="r"),
            ],
            tool_scope=scope,
        )
        assert states[0].status == "skipped"
        refusal = f"[Refused] {mention('ws_write_file')} is not one of this agent's"
        assert states[0].output.startswith(refusal)
        assert states[1].status == "completed"
    assert [name for name, _ in seen["dispatch"]] == ["ws_read_file", "ws_read_file"]


def test_a_dispatcher_refusal_counts_toward_an_agents_refusal_streak(seen):
    scope = ToolScope(permitted=frozenset({"probe"}), budget={})
    _batch([_via("no_such_tool", {}, id=str(i)) for i in range(3)], tool_scope=scope)
    assert scope.budget.get("finish") is True


def test_the_hook_denial_names_the_real_tool(monkeypatch, seen):
    async def deny(event, payload, **kwargs):
        return SimpleNamespace(
            blocked=True, reason="no", contexts=[], updated_input=None, findings=None
        )

    monkeypatch.setattr(te, "run_hooks", deny)
    (state,) = _batch([_via("probe", {"path": "p"})])
    assert state.side_effects == [{"hook_blocked": {"tool_name": "probe", "reason": "no"}}]


# ── concurrency ─────────────────────────────────────────────────────────────


def test_a_dispatched_call_runs_in_parallel_exactly_when_its_tool_does(seen):
    asked: list[str] = []

    def safe(name):
        asked.append(name)
        return name == "ws_read_file"

    uses = [
        _via("ws_read_file", {"path": "a"}, id="1"),
        _direct("ws_read_file", {"path": "b"}, id="2"),
        _via("ws_write_file", {"path": "c", "content": "x"}, id="3"),
        _via("ws_read_file", {"path": "d"}, id="4"),
    ]
    _batch(uses, safe=safe)
    assert DISPATCH_TOOL_NAME not in asked
    resolved, _, _ = resolve_calls(uses, SCHEMAS)
    groups = te.partition_batches(resolved, lambda name: name == "ws_read_file")
    assert [[c["id"] for c in g] for g in groups] == [["1", "2"], ["3"], ["4"]]


def test_the_dispatcher_itself_is_never_marked_concurrent_safe():
    from server.chat.tool_pool import _is_tool_concurrent_safe

    assert not _is_tool_concurrent_safe(DISPATCH_TOOL_NAME)


def test_the_preview_tools_that_only_read_run_in_parallel_and_the_rest_do_not():
    from server.chat.tool_pool import _is_tool_concurrent_safe
    from server.preview.router import _APPROVAL_GATED_NAMES
    from server.preview.tools import PREVIEW_TOOL_NAMES

    reads = PREVIEW_TOOL_NAMES - set(_APPROVAL_GATED_NAMES)
    assert reads, "the preview tools that run with no approval card"
    assert all(_is_tool_concurrent_safe(name) for name in reads)
    assert not any(_is_tool_concurrent_safe(name) for name in _APPROVAL_GATED_NAMES)


# ── the catalog ─────────────────────────────────────────────────────────────


def test_the_dispatcher_is_advertised_wherever_tools_are_deferred():
    from server.chat.tool_pool import assemble_partitioned_pool

    for chat in (True, False):
        advertised, deferred, _ = assemble_partitioned_pool(session_id="s-cat", chat=chat)
        names = {t["name"] for t in advertised}
        assert deferred and {DISPATCH_SURFACE_NAME, SEARCH_SURFACE_NAME} <= names


def test_fixed_for_turn_keeps_the_first_array_and_follows_the_catalog():
    from server.chat.tool_pool import fixed_for_turn
    from server.tool_inputs import ToolCatalog, schemas_for_tools

    def tool(name):
        return {"name": name, "description": "", "input_schema": {"type": "object"}}

    state = {"offered": [tool("a")], "all": [tool("a"), tool("b")]}
    catalog = fixed_for_turn(
        lambda: (ToolCatalog(list(state["offered"]), available=list(state["all"])), 1)
    )
    first, core = catalog()
    # A tool is loaded and a server connects while the turn runs.
    state["offered"].append(tool("b"))
    state["all"].append(tool("c"))
    later, later_core = catalog()
    assert [t["name"] for t in later] == [t["name"] for t in first] == ["a"]
    assert later_core == core == 1
    # What exists now is still what a call is checked against.
    assert set(schemas_for_tools(later)) == {"a", "b", "c"}


def test_the_chat_array_is_the_same_for_the_whole_session():
    from server.agent_tools import execute_tool_search
    from server.chat.engine.policy import CHAT_POLICY
    from server.chat.engine.runner import TurnContext, _assemble_round_tools
    from server.chat.tool_partition import core_names
    from server.chat.tool_pool import assemble_full_catalog

    ctx = TurnContext(
        cost_source="chat",
        session_id=f"s-{uuid.uuid4().hex[:8]}",
        model_key="opus5.5",
        model_id="m",
        messages=[],
        adapter=None,
        policy=CHAT_POLICY,
        loop=None,
        executor=None,
    )
    full = assemble_full_catalog()
    target = sorted({t["name"] for t in full} - core_names())[0]
    before = [t["name"] for t in _assemble_round_tools(ctx)[0]]
    # A search finds the tool; this turn and the next send the same array.
    assert target in execute_tool_search({"query": f"select:{target}"}, full)
    assert [t["name"] for t in _assemble_round_tools(ctx)[0]] == before
    assert target not in before


# ── history readers ─────────────────────────────────────────────────────────


def test_file_read_state_counts_a_read_sent_through_the_dispatcher():
    from server import file_state

    messages = [
        {"role": "assistant", "content": [_via("ws_read_file", {"path": "a.py"}, id="r1")]},
        {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "r1", "content": "     1\tx = 1"}],
        },
    ]
    direct = copy.deepcopy(messages)
    direct[0]["content"] = [_direct("ws_read_file", {"path": "a.py"}, id="r1")]
    found = file_state.reads_in_messages(messages)
    assert found and found == file_state.reads_in_messages(direct)


def test_the_ask_first_reminder_reads_a_dispatched_build_call():
    from server.chat.ask_first import BUILD_TOOLS, reminder_for

    build = sorted(BUILD_TOOLS)[0]
    for call in (_direct(build, {}, id="b"), _via(build, {}, id="b")):
        messages = [
            {"role": "user", "content": "make it"},
            {"role": "assistant", "content": [call]},
            {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "b", "content": "ok"}],
            },
        ]
        assert reminder_for(messages, [call])


def test_a_continuations_cap_is_the_real_tools_cap(monkeypatch):
    from server.chat import result_store

    asked: list[str] = []
    monkeypatch.setattr(
        result_store, "cap_result", lambda s, i, name, text: asked.append(name) or text
    )
    monkeypatch.setattr(result_store, "cap_round", lambda *a, **k: [])
    messages = [
        {"role": "assistant", "content": [_via("ws_run_command", {"command": "ls"}, id="c1")]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "c1", "content": "x"}]},
    ]
    result_store.cap_answers("s", messages)
    assert asked == ["ws_run_command"]


def _turn(call, result="ok", ask="save the chart as a png in Downloads"):
    return [
        {"role": "user", "content": ask},
        {"role": "assistant", "content": [call]},
        {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": call["id"], "content": result}],
        },
        {"role": "assistant", "content": "Done."},
    ]


@pytest.mark.parametrize(
    ("name", "given"),
    [
        ("save_file", {"filename": "chart.png", "destination_path": "~/Downloads"}),
        ("ws_write_file", {"path": "out/chart.png", "content": "x"}),
        ("ws_run_command", {"command": "python plot.py > ~/Downloads/chart.png"}),
    ],
)
def test_a_file_written_through_the_dispatcher_is_a_deliverable_like_a_direct_write(name, given):
    from server.goals import deliverables, requested_files
    from server.goals.call_results import turn_calls
    from server.goals.tail import render_tail

    direct = _turn(_direct(name, given, id="w1"))
    sent = _turn(_via(name, given, id="w1"))

    # A file tool is the file; a command is one only once its file exists.
    made = requested_files.produced_a_file(direct, None)
    assert made is (name != "ws_run_command")
    assert requested_files.produced_a_file(sent, None) is made
    assert requested_files.requested_file_feedback(
        sent, None
    ) == requested_files.requested_file_feedback(direct, None)
    assert deliverables.called_tools(sent) == deliverables.called_tools(direct) == [name]
    assert deliverables.targeted_paths(sent, None) == deliverables.targeted_paths(direct, None)
    assert deliverables.assistant_named_paths(sent, None) == deliverables.assistant_named_paths(
        direct, None
    )
    (one,), (other,) = turn_calls(sent), turn_calls(direct)
    assert (one.name, one.input, one.writes, one.acts, one.ok) == (
        other.name,
        other.input,
        other.writes,
        other.acts,
        other.ok,
    )
    assert one.writes, "the call names the file it writes"
    assert render_tail(sent) == render_tail(direct)


def test_the_memory_skip_check_sees_a_memory_write_sent_through_the_dispatcher():
    from server.memory import extract

    saved = "Memory file saved: role.md [scope: global]"
    given = {"filename": "role.md", "content": "x"}
    direct = _turn(_direct("memory_write", given, id="m1"), saved)
    sent = _turn(_via("memory_write", given, id="m1"), saved)
    read = _turn(_via("memory_read", {"filename": "role.md"}, id="m1"), saved)
    assert extract._has_memory_writes_in_messages(direct, 0)
    assert extract._has_memory_writes_in_messages(sent, 0)
    assert not extract._has_memory_writes_in_messages(read, 0)


def test_the_review_fork_judges_the_tool_a_dispatcher_call_names(monkeypatch):
    """The review may run only its own short list of tools. The dispatcher
    reaches exactly that list: no more, and no less."""
    from server.chat.engine.events import RoundResult, Usage
    from server.memory import review_fork

    allowed, refused = "memory_write", "ws_run_command"
    assert allowed in review_fork.ALLOWED_TOOLS and refused not in review_fork.ALLOWED_TOOLS
    calls = [
        _via(allowed, {"filename": "a.md"}, id="t1"),
        _via(refused, {"command": "rm -rf build"}, id="t2"),
        _via("no_such_tool", {}, id="t3"),
        _direct(allowed, {"filename": "b.md"}, id="t4"),
    ]

    class Adapter:
        provider = "anthropic"
        cached_in_input = False
        requests: list = []

        async def stream_round(self, messages, tools, core_count, round_num, is_last_round):
            self.requests.append(list(messages))
            if len(self.requests) == 1:
                yield RoundResult(stop_reason="tool_use", content=list(calls), usage=Usage())
            else:
                yield RoundResult(
                    stop_reason="end_turn",
                    content=[{"type": "text", "text": "Nothing to save."}],
                    usage=Usage(),
                )

    ran = []

    async def route(name, given, **kw):
        ran.append((name, {k: v for k, v in given.items() if k[:2] != "__"}))
        return "written", []

    monkeypatch.setattr("server.tool_router.route_tool", route)
    monkeypatch.setattr("server.costs.tracker.record_turn", lambda **kw: None)
    monkeypatch.setattr("server.costs.tracker.call_cost", lambda *a, **k: 0.0)

    def tool(name, schema):
        return {"name": name, "description": "stub", "input_schema": schema}

    command = {
        "type": "object",
        "properties": {"command": {"type": "string"}},
        "required": ["command"],
        "additionalProperties": False,
    }
    filename = {
        "type": "object",
        "properties": {"filename": {"type": "string"}},
        "required": ["filename"],
        "additionalProperties": False,
    }
    adapter = Adapter()
    fork = review_fork.ReviewFork(
        adapter=adapter,
        tools=[tool(allowed, filename), tool(refused, command), DISPATCH_TOOL],
        core_count=1,
        messages=[{"role": "user", "content": "remember I prefer tabs"}],
        model_key="m",
        model_id="m",
        session_id="review-dispatch",
        ws_path=None,
        loop=None,
        executor=None,
    )
    stats = asyncio.run(review_fork.run_review(fork, since_index=0))

    assert stats["ended"] == "done"
    assert [name for name, _ in ran] == [allowed, allowed]
    assert [given for _, given in ran] == [{"filename": "a.md"}, {"filename": "b.md"}]
    # The history keeps the calls as the model sent them, each with a result.
    assistant, results = adapter.requests[1][-2:]
    assert assistant["content"] == calls
    by_id = {r["tool_use_id"]: r["content"] for r in results["content"]}
    assert by_id["t1"] == by_id["t4"] == "written"
    assert "not available during the post-turn review" in by_id["t2"]
    assert by_id["t3"].startswith("[Refused]")


# ── a whole turn per provider ───────────────────────────────────────────────

# A deferred handler, the tool a model calls it by, and the call it sends
# (server/tool_surface.py). The frames the UI reads name the handler.
FIND_HANDLER = "config_get"
FIND = name_of(FIND_HANDLER)
FIND_ARGS = {"action": "get"}
assert to_handler(FIND, FIND_ARGS) == (FIND_HANDLER, {})


def _is_deferred(name: str) -> bool:
    from server.chat.tool_pool import assemble_partitioned_pool

    _, deferred, _ = assemble_partitioned_pool(session_id="s-probe")
    return name in {t["name"] for t in deferred}


def _frames(lines, key):
    out = []
    for line in lines:
        try:
            frame = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(frame, dict) and key in frame:
            out.append(frame)
    return out


def _the_call_frames_name_the_real_tool(lines, name, arguments):
    """The engine resolves a dispatched call before it sends the frame with
    the call's input, so every frame reader (the UI, an agent's journal, cron,
    a headless run) gets the tool that runs. That frame and the result frame
    of one call agree on the name."""
    called = {f["tool_use_id"]: f for f in _frames(lines, "skill_input")}
    ran = {f["tool_use_id"]: f["skill_result"] for f in _frames(lines, "skill_result")}
    assert {i: f["skill_input"] for i, f in called.items()} == ran
    assert not {DISPATCH_TOOL_NAME, DISPATCH_SURFACE_NAME} & set(ran.values())
    assert [f["input"] for f in called.values() if f["skill_input"] == name] == [arguments]


def test_gpt_turn_finds_a_tool_and_calls_it_with_the_array_unchanged(monkeypatch):
    """The field case: a tool_search in a GPT turn changed the tools array,
    and the calls after it read no cached tokens."""
    from tests.test_engine_openai import FakeEvent, _completed, _gpt_turn

    assert _is_deferred(FIND)

    def call(item, call_id, name, arguments):
        return [
            FakeEvent(
                type="response.output_item.added",
                item=FakeEvent(type="function_call", id=item, call_id=call_id, name=name),
            ),
            FakeEvent(
                type="response.function_call_arguments.done",
                item_id=item,
                arguments=json.dumps(arguments),
            ),
            _completed(),
        ]

    session = f"gpt-{uuid.uuid4().hex[:8]}"
    lines, fr = _gpt_turn(
        monkeypatch,
        [
            call("i1", "c1", SEARCH_SURFACE_NAME, {"query": f"select:{FIND}"}),
            call("i2", "c2", DISPATCH_SURFACE_NAME, {"name": FIND, "arguments": FIND_ARGS}),
            [FakeEvent(type="response.output_text.delta", delta="Done."), _completed()],
        ],
        body={"session_id": session},
    )
    first, second, third = (json.dumps(r["tools"], sort_keys=True) for r in fr.captured)
    assert first == second == third, "the tools array is the same for every round"
    names = [t["name"] for t in fr.captured[0]["tools"]]
    assert DISPATCH_SURFACE_NAME in names and FIND not in names

    # The schema reached the model as the search's result, at the end.
    found = fr.captured[1]["input"][-1]
    assert found["type"] == "function_call_output"
    match = json.loads(found["output"])["matches"][0]
    assert match["name"] == FIND and "input_schema" in match

    # The call ran as the real tool, and the model's own call is kept.
    results = _frames(lines, "skill_result")
    assert [f["skill_result"] for f in results] == ["tool_search", FIND_HANDLER]
    assert not results[1]["is_error"]
    _the_call_frames_name_the_real_tool(lines, FIND_HANDLER, {})
    sent = [i for i in fr.captured[2]["input"] if i.get("type") == "function_call"]
    assert [i["name"] for i in sent] == [SEARCH_SURFACE_NAME, DISPATCH_SURFACE_NAME]

    # The next turn sends the same array and the same system prompt, so it
    # reads the prompt cache the first turn wrote.
    _, fr2 = _gpt_turn(
        monkeypatch,
        [[FakeEvent(type="response.output_text.delta", delta="Hi."), _completed()]],
        body={"session_id": session},
    )
    assert fr2.captured[0]["tools"] == fr.captured[0]["tools"]
    assert fr2.captured[0]["input"][0] == fr.captured[0]["input"][0]


def test_claude_turn_calls_a_found_tool_by_its_name(monkeypatch):
    from tests.golden_harness import (
        FakeBedrockClient,
        msg_end,
        msg_start,
        run_chat_turn,
        text_block,
        tool_use_block,
    )

    fake = FakeBedrockClient(
        [
            [
                msg_start(),
                *tool_use_block("t1", SEARCH_SURFACE_NAME, {"query": f"select:{FIND}"}),
                *msg_end("tool_use"),
            ],
            [
                msg_start(),
                *tool_use_block("t2", FIND, FIND_ARGS),
                *msg_end("tool_use"),
            ],
            [msg_start(), *text_block("Done."), *msg_end()],
        ]
    )
    lines = run_chat_turn(monkeypatch, fake, {"session_id": f"claude-{uuid.uuid4().hex[:8]}"})
    # The listed tools are the same in every round, with no dispatcher. The
    # found tool is declared deferred, which the provider keeps out of the
    # cached front of the request.
    listed = [
        json.dumps([t for t in r["tools"] if not t.get("defer_loading")], sort_keys=True)
        for r in fake.requests
    ]
    assert listed[0] == listed[1] == listed[2]
    names = {t["name"] for t in fake.requests[0]["tools"]}
    assert FIND not in names and DISPATCH_SURFACE_NAME not in names
    for request in fake.requests[1:]:
        assert [t["name"] for t in request["tools"] if t.get("defer_loading")] == [FIND]
    results = _frames(lines, "skill_result")
    assert [f["skill_result"] for f in results] == ["tool_search", FIND_HANDLER]
    assert not results[1]["is_error"]
    _the_call_frames_name_the_real_tool(lines, FIND_HANDLER, {})
    kept = [
        b
        for m in fake.requests[2]["messages"]
        if m["role"] == "assistant"
        for b in m["content"]
        if b.get("type") == "tool_use"
    ]
    assert [b["name"] for b in kept] == [SEARCH_SURFACE_NAME, FIND]


def test_local_turn_calls_a_tool_through_the_dispatcher(monkeypatch, seen):
    import server.local.server_stream as SS
    from server.chat.engine.local import LocalAdapter
    from server.chat.engine.policy import LOCAL_POLICY
    from server.chat.engine.runner import TurnContext, run_turn
    from tests.test_engine_local import _fake_rounds

    assert _is_deferred(FIND)
    calls = [
        {
            "id": "c1",
            "name": DISPATCH_SURFACE_NAME,
            "input": {"name": FIND, "arguments": FIND_ARGS},
        }
    ]
    fake = _fake_rounds(([], calls), ([("text", "done")], []))
    monkeypatch.setattr(SS, "_stream_round", fake)
    session = f"local-{uuid.uuid4().hex[:8]}"
    ctx = TurnContext(
        cost_source="chat",
        session_id=session,
        model_key="local_gemma",
        model_id="local_gemma",
        messages=[{"role": "user", "content": "hi"}],
        adapter=LocalAdapter(
            model_key="local_gemma",
            base_url="http://127.0.0.1:9999",
            system_prompt="sys",
            thinking_level=None,
            tools_enabled=True,
        ),
        policy=LOCAL_POLICY,
        loop=None,
        executor=None,
        tool_exec_model_id="",
        memory_hooks=lambda msgs: None,
    )

    async def go():
        return [c async for c in run_turn(ctx)]

    blob = "".join(asyncio.run(go()))
    offered = [t["function"]["name"] for t in fake.payloads[0]["tools"]]
    assert DISPATCH_SURFACE_NAME in offered and FIND not in offered
    assert fake.payloads[0]["tools"] == fake.payloads[1]["tools"]
    assert seen["dispatch"] == [(FIND_HANDLER, {})]
    assert f'"skill_result": "{FIND_HANDLER}"' in blob
    # The wire keeps the model's own call and pairs the result with it.
    round2 = fake.payloads[1]["messages"]
    sent = [m for m in round2 if m.get("role") == "assistant" and m.get("tool_calls")]
    assert sent[0]["tool_calls"][0]["function"]["name"] == DISPATCH_SURFACE_NAME
    assert [m["tool_call_id"] for m in round2 if m.get("role") == "tool"] == ["c1"]

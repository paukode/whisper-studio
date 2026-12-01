"""run_headless_turn: the tools array is fixed for the turn, and a tool loaded
with tool_search runs through the dispatcher.
Same fixtures as tests/test_headless_turn.py: FakeBedrockClient scripts the real
AnthropicAdapter, fake route_tool stands in for execution."""

import asyncio
import json

from server.approval.markers import approval_request
from server.chat.engine.pause import paused_sessions
from server.exec.headless import run_headless_turn
from tests.golden_harness import FakeBedrockClient, msg_end, msg_start, text_block, tool_use_block

CFG = {
    "chat_models": {"sonnet": "test-model"},
    "default_chat_model": "sonnet",
    "permission_mode": "default",
    "permission_explainer_enabled": False,
}


async def _collect(gen):
    return [event async for event in gen]


def _patch_common(monkeypatch, fake_stream, catalog):
    monkeypatch.setattr("server.chat.engine.anthropic._get_bedrock_client", lambda: fake_stream)
    monkeypatch.setattr("server.chat.tool_pool.assemble_partitioned_pool", catalog)
    monkeypatch.setattr("server.workspace.get_workspace_path", lambda: None)
    from server.infrastructure import config as config_mod

    monkeypatch.setattr(config_mod, "load_config", lambda *a, **k: dict(CFG))


def test_tools_array_is_fixed_and_a_loaded_tool_runs_through_the_dispatcher(monkeypatch):
    from server.tool_dispatch import DISPATCH_TOOL

    fake_stream = FakeBedrockClient(
        [
            [
                msg_start(),
                *tool_use_block("t1", "tool_search", {"query": "git"}),
                *msg_end(stop_reason="tool_use"),
            ],
            [
                msg_start(),
                *tool_use_block("t2", "use_tool", {"name": "git_branch_list", "arguments": {}}),
                *msg_end(stop_reason="tool_use"),
            ],
            [msg_start(), *text_block("main, dev"), *msg_end(stop_reason="end_turn")],
        ]
    )
    base = [
        {"name": "tool_search", "description": "d", "input_schema": {"type": "object"}},
        DISPATCH_TOOL,
    ]
    extra = {"name": "git_branch_list", "description": "d", "input_schema": {"type": "object"}}
    calls = {"n": 0}

    def catalog(*a, **k):
        calls["n"] += 1
        # Call 1 is the upfront assembly, call 2 is round 1's catalog; from
        # round 2 on the pool would advertise the extra tool (a tool loaded
        # with tool_search, an MCP server that connected).
        if calls["n"] <= 2:
            return base, [extra], len(base)
        return [*base, extra], [], len(base) + 1

    _patch_common(monkeypatch, fake_stream, catalog)
    ran: list[str] = []

    async def fake_route_tool(tool_name, tool_input, **kw):
        ran.append(tool_name)
        return f"{tool_name} ok", []

    monkeypatch.setattr("server.tool_executor.route_tool", fake_route_tool)

    events = asyncio.run(
        _collect(
            run_headless_turn(
                "list branches", model_key="sonnet", ephemeral=True, session_id="sess-cat"
            )
        )
    )
    assert events[-1]["status"] == "completed"
    # Every round of the turn sent the same tools array.
    names_by_round = [[t["name"] for t in req.get("tools", [])] for req in fake_stream.requests]
    assert names_by_round[0] == names_by_round[1] == names_by_round[2]
    assert "git_branch_list" not in names_by_round[0]
    # The loaded tool ran in the same turn, as itself.
    assert ran == ["tool_search", "git_branch_list"]
    called = [e["name"] for e in events if e.get("type") == "tool_call"]
    assert called == ["tool_search", "git_branch_list"]

"""Agents run on the model of the chat that starts them.

An on-device turn hands the tool executor an empty model id on purpose, so
the permission explainer stays offline. The agent tools read the same value,
so every agent of an on-device chat fell back to the default chat model: a
cloud model in Hybrid mode, and another on-device model in Local mode.
"""

import asyncio
import inspect
from concurrent.futures import ThreadPoolExecutor

import server.tool_executor as te
from server.agents.tool_access import ToolScope


def _routed_model(monkeypatch, **models) -> str:
    seen = {}

    async def route(name, tool_input, **kw):
        seen["model_id"] = kw["model_id"]
        return "ok", []

    monkeypatch.setattr(te, "route_tool", route)
    scope = ToolScope(
        permitted=frozenset({"spawn_agent"}),
        activation_key="agent:x",
        budget={"rounds": 0, "seconds": 0.0, "waited": 0.0},
    )
    executor = ThreadPoolExecutor(max_workers=1)

    async def batch():
        return await te.execute_tool_batch(
            [{"id": "a", "name": "spawn_agent", "input": {"task": "look"}}],
            tool_schemas={"spawn_agent": {"type": "object"}},
            is_concurrent_safe=lambda n: False,
            loop=asyncio.get_running_loop(),
            executor=executor,
            transcript="",
            attachments=None,
            session_id="s1",
            session_denials={},
            plan_mode=False,
            tool_scope=scope,
            **models,
        )

    try:
        asyncio.run(batch())
    finally:
        executor.shutdown(wait=False)
    return seen["model_id"]


def test_the_agent_tools_get_the_agent_model_when_the_explainer_model_is_empty(monkeypatch):
    routed = _routed_model(monkeypatch, model_id="", agent_model_id="local:chat-model")
    assert routed == "local:chat-model"


def test_without_an_agent_model_the_agent_tools_get_the_turn_model(monkeypatch):
    assert _routed_model(monkeypatch, model_id="cloud-model") == "cloud-model"


def test_the_engine_hands_the_turn_agent_model_to_the_executor():
    from server.chat.engine import tool_rounds

    assert "agent_model_id=ctx.agent_model_id" in inspect.getsource(tool_rounds)


def test_an_on_device_chat_names_its_own_model_for_its_agents():
    from server.local import route

    src = inspect.getsource(route.local_chat_response)
    assert 'tool_exec_model_id=""' in src
    assert 'agent_model_id=local_model_meta(model_key).get("id")' in src


def test_an_agent_names_its_own_model_for_its_agents():
    from server.agents import runtime

    assert "agent_model_id=model_id" in inspect.getsource(runtime)

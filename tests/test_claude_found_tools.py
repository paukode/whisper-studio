"""A Claude request declares found tools as deferred and calls them by name.

The stored conversation keeps the tool_search result as text, so the same
history serves a model that calls found tools through the dispatcher."""

import json

from server.chat.engine import claude_tools
from server.chat.engine.claude_tools import direct_call_form
from server.tool_dispatch import DISPATCH_SURFACE_NAME as DISPATCH_TOOL_NAME
from server.tool_dispatch import SEARCH_SURFACE_NAME
from server.tool_inputs import ToolCatalog


def _tool(name):
    return {
        "name": name,
        "description": f"{name} does a thing.",
        "input_schema": {"type": "object"},
    }


# The names on the wire are surface names (server/tool_surface.py).
CORE = ["Read", SEARCH_SURFACE_NAME, DISPATCH_TOOL_NAME]
DEFERRED = ["cron_create", "lsp_hover", "create_pdf"]


def _catalog():
    listed = [_tool(n) for n in CORE]
    return ToolCatalog(listed, available=[*listed, *[_tool(n) for n in DEFERRED]])


def _search(call_id, names, more=()):
    result = {"query": "q", "matches": [_tool(n) for n in names]}
    if more:
        result["more"] = [{"name": n, "description": "x"} for n in more]
    return [
        {
            "role": "assistant",
            "content": [
                {"type": "tool_use", "id": call_id, "name": SEARCH_SURFACE_NAME, "input": {}}
            ],
        },
        {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": call_id, "content": json.dumps(result)}
            ],
        },
    ]


def test_with_nothing_found_only_the_dispatcher_leaves_the_request():
    messages = [{"role": "user", "content": "hi"}]
    listed, deferred, out = direct_call_form(_catalog(), messages)
    assert [t["name"] for t in listed] == ["Read", SEARCH_SURFACE_NAME]
    assert deferred == []
    assert out is messages


def test_a_found_tool_is_declared_deferred_and_its_result_holds_only_references():
    messages = [{"role": "user", "content": "go"}, *_search("s1", ["cron_create", "lsp_hover"])]
    stored = json.dumps(messages)
    listed, deferred, out = direct_call_form(_catalog(), messages)
    assert [t["name"] for t in deferred] == ["cron_create", "lsp_hover"]
    assert all(t["defer_loading"] is True for t in deferred)
    assert all("defer_loading" not in t for t in listed)
    # The provider refuses a result that mixes a reference with other content.
    assert out[2]["content"][0]["content"] == [
        {"type": "tool_reference", "tool_name": "cron_create"},
        {"type": "tool_reference", "tool_name": "lsp_hover"},
    ]
    # The stored conversation and the shared catalog are untouched.
    assert json.dumps(messages) == stored
    assert all("defer_loading" not in t for t in _catalog().available)


def test_every_reference_names_a_declared_tool():
    """The provider refuses a reference to a tool the request does not declare."""
    messages = [
        {"role": "user", "content": "go"},
        *_search("s1", ["cron_create", "gone_tool"], more=["create_pdf"]),
        *_search("s2", ["lsp_hover", "cron_create"]),
    ]
    _, deferred, out = direct_call_form(_catalog(), messages)
    declared = {t["name"] for t in deferred}
    referenced = {
        ref["tool_name"]
        for message in out
        if isinstance(message["content"], list)
        for block in message["content"]
        if block.get("type") == "tool_result" and isinstance(block["content"], list)
        for ref in block["content"]
    }
    assert referenced == declared == {"cron_create", "lsp_hover"}
    # In the order they were found, each once.
    assert [t["name"] for t in deferred] == ["cron_create", "lsp_hover"]


def test_a_search_that_found_only_listed_or_missing_tools_stays_text():
    messages = [{"role": "user", "content": "go"}, *_search("s1", ["Read", "gone_tool"])]
    _, deferred, out = direct_call_form(_catalog(), messages)
    assert deferred == [] and out is messages


def test_the_same_history_gives_the_same_request_and_grows_by_appending():
    first = [{"role": "user", "content": "go"}, *_search("s1", ["cron_create"])]
    later = [*first, {"role": "assistant", "content": "ok"}, *_search("s2", ["create_pdf"])]
    a = direct_call_form(_catalog(), first)
    b = direct_call_form(_catalog(), first)
    c = direct_call_form(_catalog(), later)
    assert json.dumps(a) == json.dumps(b)
    # What the first request sent is a prefix of what the later one sends.
    assert c[2][: len(a[2])] == a[2]
    assert c[1][: len(a[1])] == a[1]


def test_only_a_result_of_tool_search_is_read():
    """Another tool's output that looks like a search result finds nothing."""
    payload = json.dumps({"matches": [_tool("cron_create")]})
    messages = [
        {
            "role": "assistant",
            "content": [{"type": "tool_use", "id": "r1", "name": "Read", "input": {}}],
        },
        {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "r1", "content": payload}],
        },
    ]
    _, deferred, out = direct_call_form(_catalog(), messages)
    assert deferred == [] and out is messages


def test_a_request_with_no_tools_keeps_the_stored_text(monkeypatch):
    """The last round of a turn sends no tools, so it can hold no reference."""
    from server.chat.engine.anthropic import AnthropicAdapter

    adapter = AnthropicAdapter.__new__(AnthropicAdapter)
    adapter.max_tokens = 100
    adapter.system_prompt = "sys"
    adapter.system_static = adapter.system_dynamic = ""
    adapter.caching_on = False
    adapter.cache_ttl = "5m"
    adapter.effort_label = None
    adapter.model_id = adapter.model_key = "m"
    adapter._meta = {}
    messages = [{"role": "user", "content": "go"}, *_search("s1", ["cron_create"])]
    last = adapter._build_body(messages, _catalog(), None, 3, True)
    assert "tools" not in last and last["messages"] == messages
    body = adapter._build_body(messages, _catalog(), None, 2, False)
    names = [t["name"] for t in body["tools"]]
    assert DISPATCH_TOOL_NAME not in names and names[-1] == "cron_create"
    assert body["tools"][-1]["defer_loading"] is True
    assert claude_tools.TOOL_SEARCH_BETA in body["anthropic_beta"]
    assert body["messages"][2]["content"][0]["content"] == [
        {"type": "tool_reference", "tool_name": "cron_create"}
    ]

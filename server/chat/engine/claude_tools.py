"""Found tools on Claude: called by their real name, with the cache intact.

A Claude request can declare a tool with ``defer_loading``. The provider keeps
such a tool out of the cached front of the request and shows it to the model
at the place in the conversation where a ``tool_reference`` block names it.
The model then calls the tool by its real name, and the provider checks the
arguments against the schema. Measured on Bedrock (2026-12-02, Sonnet 5.5):
a request that declares one more deferred tool reads the whole prefix from
the prompt cache, and a request that declares one more ordinary tool reads
nothing.

So for a Claude model the request is built from the same turn data in a
different form:

  tools     the listed tools without the dispatcher (use_tool), then every
            tool a tool_search of this conversation found, each declared
            with ``defer_loading``
  messages  each tool_search result that found such a tool carries only the
            references to them

The conversation that is stored stays as tool_search wrote it (names,
descriptions and schemas as text), so the same history serves a GPT or an
on-device model, which call a found tool through the dispatcher. This module
only changes the form of what is sent. It is a pure function of the history,
so every request of a conversation sends the same bytes for the same rows.

Rules the provider enforces (each one measured):
  - a result that holds a reference holds nothing else;
  - a reference must name a tool the request declares;
  - a request with no tools must hold no reference (the caller sends the
    stored text when it sends no tools).
"""

from __future__ import annotations

import json

from server.tool_dispatch import DISPATCH_SURFACE_NAME as DISPATCH_TOOL_NAME
from server.tool_dispatch import SEARCH_SURFACE_NAME
from server.tool_inputs import ToolCatalog

SEARCH_TOOL_NAME = SEARCH_SURFACE_NAME
# The provider gate of defer_loading and tool_reference on Bedrock.
TOOL_SEARCH_BETA = "tool-search-tool-2025-10-19"


def _matches(content) -> list[str]:
    """The names a stored tool_search result returned with their schema."""
    if not isinstance(content, str) or not content.startswith("{"):
        return []
    try:
        parsed = json.loads(content)
    except ValueError:
        return []
    matches = parsed.get("matches") if isinstance(parsed, dict) else None
    if not isinstance(matches, list):
        return []
    return [m["name"] for m in matches if isinstance(m, dict) and isinstance(m.get("name"), str)]


def _search_results(messages: list[dict]):
    """Yield (message index, block index, names) for each tool_search result."""
    searches: set[str] = set()
    for i, message in enumerate(messages or []):
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            continue
        for j, block in enumerate(content):
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use" and block.get("name") == SEARCH_TOOL_NAME:
                searches.add(str(block.get("id") or ""))
            elif block.get("type") == "tool_result" and block.get("tool_use_id") in searches:
                names = _matches(block.get("content"))
                if names:
                    yield i, j, names


def direct_call_form(tools: list[dict], messages: list[dict]) -> tuple[list, list, list]:
    """(listed, deferred, messages) for one Claude request.

    ``listed`` is ``tools`` without the dispatcher. ``deferred`` is the found
    tools that ``tools`` does not list, in the order they were found, each a
    copy with ``defer_loading``. ``messages`` is the history with the results
    that found them turned into references; rows that need no change are the
    same objects. A tool that left the catalog is not declared, and its name
    stays as the text of the stored result."""
    listed = [t for t in tools if t.get("name") != DISPATCH_TOOL_NAME]
    available = tools.available if isinstance(tools, ToolCatalog) else []
    listed_names = {t.get("name") for t in listed}
    by_name = {
        t["name"]: t
        for t in available
        if t.get("name") not in listed_names and t.get("name") != DISPATCH_TOOL_NAME
    }
    found: dict[str, dict] = {}
    out = messages
    for i, j, names in _search_results(messages):
        refs = [n for n in dict.fromkeys(names) if n in by_name]
        if not refs:
            continue
        for name in refs:
            found.setdefault(name, {**by_name[name], "defer_loading": True})
        if out is messages:
            out = list(messages)
        content = list(out[i]["content"])
        content[j] = {
            **content[j],
            "content": [{"type": "tool_reference", "tool_name": n} for n in refs],
        }
        out[i] = {**out[i], "content": content}
    return listed, list(found.values()), out

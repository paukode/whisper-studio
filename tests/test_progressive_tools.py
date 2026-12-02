"""Progressive tool disclosure: partition, index, caching, search."""

import json

import pytest

from server.chat.tool_index import build_deferred_index, estimate_tool_tokens
from server.chat.tool_partition import CORE_TOOLS, core_names, partition_pool


def _tool(name, desc="does things. and more."):
    return {"name": name, "description": desc, "input_schema": {"type": "object"}}


def _catalog():
    return [
        _tool("Read"),
        _tool("ToolSearch"),
        _tool("cron_create"),
        _tool("lsp_hover"),
        _tool("notebook_edit"),
    ]


# ── partition ────────────────────────────────────────────────────────────────


def test_partition_core_vs_deferred():
    advertised, deferred, core_count = partition_pool(_catalog())
    assert [t["name"] for t in advertised] == ["Read", "ToolSearch"]
    assert core_count == 2
    assert {t["name"] for t in deferred} == {"cron_create", "lsp_hover", "notebook_edit"}


def test_core_names_config_overrides(monkeypatch):
    from server.infrastructure import config as config_mod

    real = config_mod.load_config

    def _patched():
        cfg = dict(real())
        cfg["progressive_tools_core_extra"] = ["lsp_hover"]
        cfg["progressive_tools_defer_extra"] = ["Read", "ToolSearch"]
        return cfg

    monkeypatch.setattr(config_mod, "load_config", _patched)
    names = core_names()
    assert "lsp_hover" in names
    assert "Read" not in names
    assert "ToolSearch" in names  # never deferrable, even via config


def test_the_dispatcher_can_never_be_deferred(monkeypatch):
    from server.infrastructure import config as config_mod
    from server.tool_dispatch import DISPATCH_SURFACE_NAME

    real = config_mod.load_config
    monkeypatch.setattr(
        config_mod,
        "load_config",
        lambda: {**real(), "progressive_tools_defer_extra": [DISPATCH_SURFACE_NAME]},
    )
    assert DISPATCH_SURFACE_NAME in core_names()
    assert DISPATCH_SURFACE_NAME in core_names(chat=False)


# ── index ────────────────────────────────────────────────────────────────────


def test_index_deterministic_and_instructive():
    _, deferred, _ = partition_pool(_catalog())
    idx = build_deferred_index(deferred)
    assert "Additional tools (not loaded)" in idx
    from server.tool_dispatch import DISPATCH_SURFACE_NAME, SEARCH_SURFACE_NAME

    assert SEARCH_SURFACE_NAME in idx  # the instruction mentions the way back
    assert DISPATCH_SURFACE_NAME in idx  # and how to call what it finds in this turn
    assert "\u2014" not in idx
    lines = [ln for ln in idx.split("\n") if ln.startswith("- ")]
    assert lines == sorted(lines)
    assert build_deferred_index([]) == ""
    assert estimate_tool_tokens(deferred) > 0


# ── caching breakpoints ──────────────────────────────────────────────────────


def test_core_count_breakpoint_added():
    from server.chat.caching import cached_tools_and_system

    tools = [_tool(f"t{i}") for i in range(5)]
    tools_field, _ = cached_tools_and_system(tools, "static", "", "1h", core_count=3)
    marked = [i for i, t in enumerate(tools_field) if "cache_control" in t]
    assert marked == [2, 4]  # core boundary + last tool
    # No core_count: single breakpoint on the last tool (legacy behavior).
    tools_field2, _ = cached_tools_and_system(tools, "static", "", "1h")
    assert [i for i, t in enumerate(tools_field2) if "cache_control" in t] == [4]
    # Degenerate: no appended tools -> no extra breakpoint.
    tools_field3, _ = cached_tools_and_system(tools, "static", "", "1h", core_count=5)
    assert [i for i, t in enumerate(tools_field3) if "cache_control" in t] == [4]


# ── pool assembly parity ─────────────────────────────────────────────────────


def test_partitioned_pool_is_smaller_than_the_full_catalog():
    from server.chat.tool_pool import assemble_full_catalog, assemble_partitioned_pool

    full = assemble_full_catalog()
    advertised, deferred, core_count = assemble_partitioned_pool(session_id="s-parity")
    assert len(advertised) + len(deferred) == len(full)
    assert 0 < core_count <= len(advertised)
    assert len(advertised) < len(full)  # something actually deferred
    names = {t["name"] for t in advertised}
    assert "ToolSearch" in names


def test_a_found_tool_never_joins_the_tools_array():
    """The array and the index sit before the conversation in every request:
    a search changes neither, so the next turn reads the same prompt cache."""
    from server.agent_tools import execute_tool_search
    from server.chat.tool_pool import assemble_full_catalog, assemble_partitioned_pool

    full = assemble_full_catalog()
    target = sorted({t["name"] for t in full} - core_names())[0]
    before = assemble_partitioned_pool(session_id="s-act")
    out = json.loads(execute_tool_search({"query": f"select:{target}"}, full))
    assert [m["name"] for m in out["matches"]] == [target]
    after = assemble_partitioned_pool(session_id="s-act")
    assert list(after[0]) == list(before[0])
    assert after[1] == before[1] and target in {t["name"] for t in after[1]}


# ── tool_search ──────────────────────────────────────────────────────────────


def test_tool_search_returns_what_a_call_needs():
    from server.agent_tools import execute_tool_search
    from server.tool_dispatch import DISPATCH_SURFACE_NAME

    catalog = _catalog()
    out = json.loads(execute_tool_search({"query": "select:cron_create,lsp_hover"}, catalog))
    assert [m["name"] for m in out["matches"]] == ["cron_create", "lsp_hover"]
    by_name = {t["name"]: t for t in catalog}
    for match in out["matches"]:
        assert match["description"] == by_name[match["name"]]["description"]
        assert match["input_schema"] == by_name[match["name"]]["input_schema"]
    # The model reads this text, so it names the dispatcher as the model calls it.
    assert DISPATCH_SURFACE_NAME in out["how_to_call"]


def test_tool_search_matches_keywords():
    from server.agent_tools import execute_tool_search

    out = json.loads(execute_tool_search({"query": "notebook"}, _catalog()))
    assert [m["name"] for m in out["matches"]] == ["notebook_edit"]


def test_tool_search_with_no_match_gives_no_call_instruction():
    from server.agent_tools import execute_tool_search

    out = json.loads(execute_tool_search({"query": "zzz"}, _catalog()))
    assert out["matches"] == []
    assert "how_to_call" not in out


def test_tool_search_limits_full_schemas_and_lists_the_rest_by_name():
    from server.agent_tools.search_tools import BRIEF_MAX, FULL_MAX, execute_tool_search

    catalog = [_tool(f"widget_{i:02d}", "widget maker") for i in range(FULL_MAX + BRIEF_MAX + 3)]
    out = json.loads(execute_tool_search({"query": "widget", "max_results": len(catalog)}, catalog))
    assert len(out["matches"]) == FULL_MAX
    assert len(out["more"]) == BRIEF_MAX
    assert all("input_schema" not in m for m in out["more"])
    assert out["not_listed"] == 3


def test_tool_search_result_stays_under_the_search_cap():
    """Whatever the query, the result fits the per-result cap, so the model
    reads the schemas and not a preview of a saved file."""
    from server.agent_tools.search_tools import FULL_CHARS_MAX, execute_tool_search
    from server.chat.result_store import SEARCH_CAP, cap_for
    from server.chat.tool_pool import assemble_full_catalog

    catalog = assemble_full_catalog(ultracode=True)
    assert cap_for("tool_search") == SEARCH_CAP
    everything = "select:" + ",".join(t["name"] for t in catalog)
    by_size = sorted(catalog, key=lambda t: -len(json.dumps(t)))
    largest = "select:" + ",".join(t["name"] for t in by_size)
    for query in (everything, largest, "file", "create", "git", "preview"):
        text = execute_tool_search({"query": query, "max_results": 50}, catalog)
        assert len(text) <= SEARCH_CAP, query
        full = json.loads(text)["matches"]
        assert full, query
        assert len(json.dumps(full[1:])) <= FULL_CHARS_MAX


def test_tool_search_returns_one_oversized_match_in_full():
    from server.agent_tools.search_tools import FULL_CHARS_MAX, execute_tool_search

    big = _tool("big_tool", "x" * (FULL_CHARS_MAX + 100))
    out = json.loads(
        execute_tool_search({"query": "select:big_tool,lsp_hover"}, [big, *_catalog()])
    )
    assert [m["name"] for m in out["matches"]] == ["big_tool"]
    assert [m["name"] for m in out["more"]] == ["lsp_hover"]


def test_core_set_contains_the_essentials():
    from server.tool_surface import surface_names

    essentials = surface_names({"tool_search", "use_tool", "skill_invoke", "spawn_agent"})
    assert essentials <= CORE_TOOLS


@pytest.mark.parametrize("on", [True, False])
def test_skill_manage_is_core_exactly_while_its_flag_is_on(monkeypatch, on):
    from server.chat.tool_pool import assemble_partitioned_pool
    from server.infrastructure import feature_flags

    real = feature_flags.is_enabled
    monkeypatch.setattr(
        feature_flags,
        "is_enabled",
        lambda name: on if name == "skill_self_improvement" else real(name),
    )
    advertised, deferred, _core = assemble_partitioned_pool(session_id="s-sk")
    from server.tool_surface import name_of

    tool = name_of("skill_manage")
    assert (tool in {t["name"] for t in advertised}) is on
    assert (tool in {t["name"] for t in deferred}) is not on

"""Progressive tool disclosure: partition, activation, index, caching, search."""

import json

import pytest

from server.chat import tool_activation
from server.chat.tool_index import build_deferred_index, estimate_tool_tokens
from server.chat.tool_partition import CORE_TOOLS, core_names, partition_pool


@pytest.fixture(autouse=True)
def clean_activation():
    with tool_activation._lock:
        tool_activation._advertised.clear()
        tool_activation._found.clear()
    yield


def _tool(name, desc="does things. and more."):
    return {"name": name, "description": desc, "input_schema": {"type": "object"}}


def _catalog():
    return [
        _tool("ws_read_file"),
        _tool("tool_search"),
        _tool("cron_create"),
        _tool("lsp_hover"),
        _tool("notebook_edit"),
    ]


# ── partition ────────────────────────────────────────────────────────────────


def test_partition_core_vs_deferred():
    advertised, deferred, core_count = partition_pool(_catalog(), [])
    assert [t["name"] for t in advertised] == ["ws_read_file", "tool_search"]
    assert core_count == 2
    assert {t["name"] for t in deferred} == {"cron_create", "lsp_hover", "notebook_edit"}


def test_partition_appends_activated_in_order_after_core():
    advertised, deferred, core_count = partition_pool(_catalog(), ["notebook_edit", "cron_create"])
    assert [t["name"] for t in advertised] == [
        "ws_read_file",
        "tool_search",
        "notebook_edit",
        "cron_create",
    ]
    assert core_count == 2
    assert [t["name"] for t in deferred] == ["lsp_hover"]


def test_partition_activated_respects_mode_filters():
    """An activated tool absent from the post-filter catalog (mode-blocked)
    must NOT be advertised — activation cannot bypass plan-mode blocks."""
    catalog = [t for t in _catalog() if t["name"] != "notebook_edit"]
    advertised, _, _ = partition_pool(catalog, ["notebook_edit"])
    assert "notebook_edit" not in {t["name"] for t in advertised}


def test_core_names_config_overrides(monkeypatch):
    from server.infrastructure import config as config_mod

    real = config_mod.load_config

    def _patched():
        cfg = dict(real())
        cfg["progressive_tools_core_extra"] = ["lsp_hover"]
        cfg["progressive_tools_defer_extra"] = ["ws_read_file", "tool_search"]
        return cfg

    monkeypatch.setattr(config_mod, "load_config", _patched)
    names = core_names()
    assert "lsp_hover" in names
    assert "ws_read_file" not in names
    assert "tool_search" in names  # never deferrable, even via config


def test_the_dispatcher_can_never_be_deferred(monkeypatch):
    from server.infrastructure import config as config_mod
    from server.tool_dispatch import DISPATCH_TOOL_NAME

    real = config_mod.load_config
    monkeypatch.setattr(
        config_mod,
        "load_config",
        lambda: {**real(), "progressive_tools_defer_extra": [DISPATCH_TOOL_NAME]},
    )
    assert DISPATCH_TOOL_NAME in core_names()
    assert DISPATCH_TOOL_NAME in core_names(chat=False)


# ── activation registry ──────────────────────────────────────────────────────


def test_activation_order_and_dedup():
    assert tool_activation.activate("s1", ["a", "b"]) == ["a", "b"]
    assert tool_activation.activate("s1", ["b", "c"]) == ["c"]
    tool_activation.begin_turn("s1")
    assert tool_activation.get_ordered("s1") == ["a", "b", "c"]
    assert tool_activation.activate("s1", ["a"]) == []
    tool_activation.begin_turn("s1")
    assert tool_activation.get_ordered("s1") == ["a", "b", "c"]  # no change


def test_a_tool_found_in_a_turn_is_advertised_from_the_next_turn():
    tool_activation.activate("s-turn", ["a"])
    tool_activation.begin_turn("s-turn")
    start = tool_activation.get_ordered("s-turn")
    # Found while the turn runs: the turn's list does not move.
    assert tool_activation.activate("s-turn", ["b", "c"]) == ["b", "c"]
    assert tool_activation.get_ordered("s-turn") == start == ["a"]
    # The next turn appends them in the order they were found.
    assert tool_activation.begin_turn("s-turn") == ["b", "c"]
    assert tool_activation.get_ordered("s-turn") == ["a", "b", "c"]


def test_a_continuation_of_a_paused_turn_keeps_the_turns_list():
    used = [
        {
            "role": "assistant",
            "content": [{"type": "tool_use", "id": "1", "name": "lsp_hover", "input": {}}],
        }
    ]
    tool_activation.activate_from_history("s-cont", [])
    tool_activation.activate("s-cont", ["cron_create"])
    tool_activation.activate_from_history("s-cont", used, new_turn=False)
    assert tool_activation.get_ordered("s-cont") == []
    tool_activation.activate_from_history("s-cont", used)
    assert tool_activation.get_ordered("s-cont") == ["cron_create", "lsp_hover"]


def test_forget_drops_both_lists():
    tool_activation.activate("s-f", ["a"])
    tool_activation.begin_turn("s-f")
    tool_activation.activate("s-f", ["b"])
    tool_activation.forget("s-f")
    assert tool_activation.begin_turn("s-f") == []
    assert tool_activation.get_ordered("s-f") == []


def test_activate_from_history_first_seen_order():
    messages = [
        {"role": "user", "content": "hi"},
        {
            "role": "assistant",
            "content": [
                {"type": "text", "text": "sure"},
                {"type": "tool_use", "id": "1", "name": "lsp_hover", "input": {}},
                {"type": "tool_use", "id": "2", "name": "cron_create", "input": {}},
            ],
        },
        {
            "role": "assistant",
            "content": [{"type": "tool_use", "id": "3", "name": "lsp_hover", "input": {}}],
        },
    ]
    added = tool_activation.activate_from_history("s2", messages)
    assert added == ["lsp_hover", "cron_create"]
    assert tool_activation.get_ordered("s2") == ["lsp_hover", "cron_create"]


def test_history_replay_reads_a_dispatcher_call_as_the_tool_it_named():
    messages = [
        {
            "role": "assistant",
            "content": [
                {
                    "type": "tool_use",
                    "id": "1",
                    "name": "use_tool",
                    "input": {"name": "cron_create", "arguments": {"name": "demo"}},
                },
                {"type": "tool_use", "id": "2", "name": "use_tool", "input": {}},
            ],
        },
    ]
    tool_activation.activate_from_history("s-d", messages)
    assert tool_activation.get_ordered("s-d") == ["cron_create"]


# ── index ────────────────────────────────────────────────────────────────────


def test_index_deterministic_and_instructive():
    _, deferred, _ = partition_pool(_catalog(), [])
    idx = build_deferred_index(deferred)
    assert "Additional tools (not loaded)" in idx
    assert "tool_search" in idx  # the instruction mentions the way back
    assert "use_tool" in idx  # and how to call what it finds in this turn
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
    assert "tool_search" in names


def test_progressive_pool_includes_activated():
    from server.chat.tool_pool import assemble_full_catalog, assemble_partitioned_pool

    full_names = {t["name"] for t in assemble_full_catalog()}
    target = next(iter(full_names - core_names()))
    tool_activation.activate("s-act", [target])
    advertised, deferred, _core = assemble_partitioned_pool(session_id="s-act")
    assert target in {t["name"] for t in deferred}  # found mid-turn: not yet
    tool_activation.begin_turn("s-act")
    advertised, _deferred, _core = assemble_partitioned_pool(session_id="s-act")
    assert [t["name"] for t in advertised][-1] == target


# ── tool_search ──────────────────────────────────────────────────────────────


def test_tool_search_returns_what_a_call_needs_and_advertises_next_turn():
    from server.agent_tools import execute_tool_search
    from server.tool_dispatch import DISPATCH_TOOL_NAME

    catalog = _catalog()
    out = json.loads(
        execute_tool_search({"query": "select:cron_create,lsp_hover"}, catalog, session_id="s3")
    )
    assert [m["name"] for m in out["matches"]] == ["cron_create", "lsp_hover"]
    by_name = {t["name"]: t for t in catalog}
    for match in out["matches"]:
        assert match["description"] == by_name[match["name"]]["description"]
        assert match["input_schema"] == by_name[match["name"]]["input_schema"]
    assert DISPATCH_TOOL_NAME in out["how_to_call"]
    assert out["next_turn"] == ["cron_create", "lsp_hover"]
    # This turn's tools array is untouched; the next turn's carries them.
    assert tool_activation.get_ordered("s3") == []
    tool_activation.begin_turn("s3")
    assert tool_activation.get_ordered("s3") == ["cron_create", "lsp_hover"]


def test_tool_search_keyword_activation_and_opt_out():
    from server.agent_tools import execute_tool_search

    out = json.loads(
        execute_tool_search({"query": "notebook", "activate": False}, _catalog(), session_id="s4")
    )
    assert [m["name"] for m in out["matches"]] == ["notebook_edit"]
    assert "next_turn" not in out
    assert tool_activation.begin_turn("s4") == []


def test_tool_search_with_no_match_gives_no_call_instruction():
    from server.agent_tools import execute_tool_search

    out = json.loads(execute_tool_search({"query": "zzz"}, _catalog(), session_id="s6"))
    assert out["matches"] == []
    assert "how_to_call" not in out


def test_tool_search_limits_full_schemas_and_lists_the_rest_by_name():
    from server.agent_tools.search_tools import BRIEF_MAX, FULL_MAX, execute_tool_search

    catalog = [_tool(f"widget_{i:02d}", "widget maker") for i in range(FULL_MAX + BRIEF_MAX + 3)]
    out = json.loads(
        execute_tool_search(
            {"query": "widget", "max_results": len(catalog)}, catalog, session_id="s5"
        )
    )
    assert len(out["matches"]) == FULL_MAX
    assert len(out["more"]) == BRIEF_MAX
    assert all("input_schema" not in m for m in out["more"])
    assert out["not_listed"] == 3
    # Only what came back with a schema joins the next turn's tools.
    assert out["next_turn"] == [m["name"] for m in out["matches"]]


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
    assert {"tool_search", "use_tool", "skill_invoke", "spawn_agent", "team_create"} <= CORE_TOOLS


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
    assert ("skill_manage" in {t["name"] for t in advertised}) is on
    assert ("skill_manage" in {t["name"] for t in deferred}) is not on

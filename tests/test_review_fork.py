"""server.memory.review_fork: the post-turn learning review replays the turn's
own request (cache parity), runs only memory and skill tools, records usage,
and is routed from the extraction hook when a fork is available."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from server.chat.engine.events import RoundResult, Usage
from server.memory import extract, review_fork


class FakeAdapter:
    provider = "anthropic"
    cached_in_input = False

    def __init__(self):
        self.calls: list[dict] = []

    async def stream_round(self, messages, tools, core_count, round_num, is_last_round):
        self.calls.append({"messages": list(messages), "tools": tools, "round": round_num})
        if len(self.calls) == 1:
            yield RoundResult(
                stop_reason="tool_use",
                content=[
                    {"type": "text", "text": "Saving."},
                    {
                        "type": "tool_use",
                        "id": "t1",
                        "name": "memory_write",
                        "input": {"filename": "a.md"},
                    },
                    {
                        "type": "tool_use",
                        "id": "t2",
                        "name": "ws_run_command",
                        "input": {"command": "rm -rf"},
                    },
                ],
                usage=Usage(input_tokens=5, output_tokens=7, cache_read_tokens=9000),
            )
        else:
            yield RoundResult(
                stop_reason="end_turn",
                content=[{"type": "text", "text": "Nothing to save."}],
                usage=Usage(input_tokens=1, output_tokens=2, cache_read_tokens=9100),
            )


def _fork(adapter, messages=None):
    return review_fork.ReviewFork(
        adapter=adapter,
        # STUB descriptors for fake_route: this memory writer only takes a filename.
        tools=[
            {
                "name": "memory_write",
                "description": "Stub memory writer",
                "input_schema": {
                    "type": "object",
                    "properties": {"filename": {"type": "string"}},
                    "required": ["filename"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "ws_run_command",
                "description": "Stub command, restricted during review",
                "input_schema": {
                    "type": "object",
                    "properties": {"command": {"type": "string"}},
                    "required": ["command"],
                    "additionalProperties": False,
                },
            },
        ],
        core_count=1,
        messages=messages
        or [
            {"role": "user", "content": "remember I prefer tabs"},
            {"role": "assistant", "content": [{"type": "text", "text": "Noted."}]},
        ],
        model_key="opus5.0",
        model_id="model-id",
        session_id="s1",
        ws_path=None,
        loop=None,
        executor=None,
    )


@pytest.fixture
def _plumbing(monkeypatch):
    dispatched = []

    async def fake_route(tool_name, call_input, **kw):
        dispatched.append((tool_name, call_input.get("__agent__")))
        return ("written", [])

    recorded = []
    monkeypatch.setattr("server.tool_router.route_tool", fake_route)
    monkeypatch.setattr("server.costs.tracker.record_turn", lambda **kw: recorded.append(kw))
    monkeypatch.setattr("server.costs.tracker.call_cost", lambda *a, **k: 0.0)
    return dispatched, recorded


def test_fork_replays_the_turn_and_only_runs_allowed_tools(_plumbing):
    dispatched, recorded = _plumbing
    adapter = FakeAdapter()
    fork = _fork(adapter)
    stats = asyncio.run(review_fork.run_review(fork, since_index=0))

    assert stats["ended"] == "done" and stats["rounds"] == 2
    # Cache parity: the first request is the turn's messages plus ONE review message,
    # with the identical tools list object.
    first = adapter.calls[0]
    assert first["messages"][: len(fork.messages)] == fork.messages
    assert len(first["messages"]) == len(fork.messages) + 1
    assert first["messages"][-1]["role"] == "user"
    assert "Post-turn learning review" in first["messages"][-1]["content"]
    assert first["tools"] is fork.tools
    # Only memory_write reached the router, stamped as an agent call.
    assert dispatched == [("memory_write", True)]
    results = adapter.calls[1]["messages"][-1]["content"]
    by_id = {r["tool_use_id"]: r["content"] for r in results}
    assert by_id["t1"] == "written"
    assert "not available during the post-turn review" in by_id["t2"]
    # Usage is recorded per round under the review turn numbers.
    assert [r["turn_number"] for r in recorded] == [900, 901]
    assert stats["cache_read_tokens"] == 18100


def test_a_chat_round_offers_every_tool_the_review_may_run(monkeypatch):
    """The fork replays the round's tools array byte for byte and refuses
    tool_search, so a tool it may run that the round deferred is out of reach:
    the review asks for memory_write and skill_manage, and neither was core."""
    from server.chat.tool_pool import assemble_handler_catalog, assemble_partitioned_pool
    from server.infrastructure import feature_flags
    from server.tool_surface import surface_names

    real = feature_flags.is_enabled
    on = {"auto_memory", "skill_self_improvement", "progressive_tools"}
    monkeypatch.setattr(feature_flags, "is_enabled", lambda name: name in on or real(name))
    catalog = {t["name"] for t in assemble_handler_catalog()}
    advertised, _deferred, _core = assemble_partitioned_pool(session_id="s-review-fresh")

    runnable = review_fork.ALLOWED_TOOLS & catalog
    assert {"memory_write", "skill_manage"} <= runnable
    # The round lists the surface tool of every handler the review may run.
    assert surface_names(runnable) <= {t["name"] for t in advertised}


def test_supports_fork_and_prompt_contents():
    assert review_fork.supports_fork(SimpleNamespace(provider="anthropic"))
    assert review_fork.supports_fork(SimpleNamespace(provider="openai"))
    assert not review_fork.supports_fork(SimpleNamespace(provider="local"))
    from server.memory.prompts import build_learning_review_prompt

    p = build_learning_review_prompt(recent_user_turns=2, review_skills=True, project_scope=True)
    from server.tool_surface import mention

    assert "last 2 user turn" in p and mention("skill_manage") in p and "scope='project'" in p
    assert p.rstrip().endswith("Nothing to save.")
    assert mention("skill_manage") not in build_learning_review_prompt(review_skills=False)


def test_fork_route_follows_flag_and_auxiliary_setting(monkeypatch):
    fork = _fork(FakeAdapter())
    flags = {"learning_review_fork": True}
    monkeypatch.setattr(
        "server.infrastructure.feature_flags.is_enabled", lambda name: flags.get(name, False)
    )
    monkeypatch.setattr("server.infrastructure.auxiliary._map", lambda config=None: {})
    assert extract._fork_route(fork) is True
    monkeypatch.setattr(
        "server.infrastructure.auxiliary._map", lambda config=None: {"learning_review": "opus5.0"}
    )
    assert extract._fork_route(fork) is True
    monkeypatch.setattr(
        "server.infrastructure.auxiliary._map", lambda config=None: {"learning_review": "haiku"}
    )
    assert extract._fork_route(fork) is False
    monkeypatch.setattr("server.infrastructure.auxiliary._map", lambda config=None: {})
    flags["learning_review_fork"] = False
    assert extract._fork_route(fork) is False
    flags["learning_review_fork"] = True
    assert extract._fork_route(_fork(SimpleNamespace(provider="local"))) is False


def test_extraction_hook_prefers_the_fork(tmp_path, monkeypatch):
    global_dir = tmp_path / "global"
    global_dir.mkdir()
    monkeypatch.setattr(extract, "ensure_global_memory_dir", lambda: str(global_dir))
    monkeypatch.setattr(extract, "ensure_memory_dir", lambda ws: None)
    monkeypatch.setattr(extract, "DEFAULT_EXTRACT_INTERVAL", 1)
    monkeypatch.setattr(extract, "_fork_route", lambda fork: True)
    seen = {}

    async def fake_fork(fork, *, since_index, global_dir, project_dir, session_id):
        seen.update(since_index=since_index, session_id=session_id, fork=fork)

    async def fake_legacy(*a, **k):
        seen["legacy"] = True

    monkeypatch.setattr(extract, "_run_review_fork", fake_fork)
    monkeypatch.setattr(extract, "_run_extraction", fake_legacy)
    fork = _fork(FakeAdapter())
    asyncio.run(
        extract.maybe_extract_memory(
            messages=fork.messages, session_id="fork-sess", ws_path=None, model_id="m", fork=fork
        )
    )
    assert seen["since_index"] == 0 and seen["session_id"] == "fork-sess" and seen["fork"] is fork
    assert "legacy" not in seen


def test_runner_builds_a_fork_only_for_forkable_providers(monkeypatch):
    from server.chat.engine import runner

    monkeypatch.setattr("server.infrastructure.feature_flags.is_enabled", lambda name: True)
    ctx = SimpleNamespace(
        adapter=SimpleNamespace(provider="anthropic"),
        model_key="k",
        model_id="id",
        session_id="s",
        ws_path=None,
        loop=None,
        executor=None,
        transcript="",
        current_attachments={},
    )
    msgs = [{"role": "user", "content": "hi"}]
    fork = runner._build_review_fork(
        ctx, [{"name": "x"}], 1, msgs, [{"type": "text", "text": "yo"}]
    )
    assert fork is not None and fork.messages[-1] == {
        "role": "assistant",
        "content": [{"type": "text", "text": "yo"}],
    }
    assert fork.messages[0] == msgs[0] and fork.core_count == 1
    ctx.adapter = SimpleNamespace(provider="local")
    assert runner._build_review_fork(ctx, [], None, msgs, []) is None


# ── What the review may add, and when it runs ────────────────────────────────


class _ReadingAdapter:
    """Asks for one tool per round from ``plan``, then ends."""

    provider = "anthropic"

    def __init__(self, plan, never_stop=False):
        self.plan = list(plan)
        self.never_stop = never_stop
        self.calls: list[dict] = []

    async def stream_round(self, messages, tools, core_count, round_num, is_last_round):
        self.calls.append(
            {"messages": list(messages), "tools": tools, "core": core_count, "last": is_last_round}
        )
        n = len(self.calls)
        if n <= len(self.plan) or self.never_stop:
            name, call_input = self.plan[min(n, len(self.plan)) - 1]
            yield RoundResult(
                stop_reason="tool_use",
                content=[{"type": "tool_use", "id": f"c{n}", "name": name, "input": call_input}],
                usage=Usage(input_tokens=1, output_tokens=1),
            )
        else:
            yield RoundResult(
                stop_reason="end_turn",
                content=[{"type": "text", "text": "Nothing to save."}],
                usage=Usage(input_tokens=1, output_tokens=1),
            )


def _open_tool(name):
    return {"name": name, "description": "Stub", "input_schema": {"type": "object"}}


def _reading_fork(adapter):
    fork = _fork(adapter)
    fork.tools = [_open_tool(n) for n in ("ws_read_file", "ws_grep", "memory_read")]
    return fork


def test_review_results_pass_the_intake_limits(monkeypatch, tmp_path):
    """A file read and a search stay within the review's own limit, and every
    other result within the limit a chat turn gives that tool."""
    from server.chat import result_store

    monkeypatch.setattr(result_store, "data_root", lambda: str(tmp_path))
    sizes = {
        "ws_read_file": review_fork.REVIEW_READ_CAP + 1,
        "ws_grep": review_fork.REVIEW_READ_CAP + 1,
        "memory_read": result_store.cap_for("memory_read") + 1,
    }

    async def big_route(tool_name, call_input, **kw):
        return ("x" * sizes[tool_name], [])

    monkeypatch.setattr("server.tool_router.route_tool", big_route)
    monkeypatch.setattr("server.costs.tracker.record_turn", lambda **kw: None)
    adapter = _ReadingAdapter([(name, {}) for name in sizes])
    asyncio.run(review_fork.run_review(_reading_fork(adapter)))

    results = {}
    for call in adapter.calls[1:]:
        block = call["messages"][-1]["content"][0]
        results[block["tool_use_id"]] = block["content"]
    read, grep, memory = results["c1"], results["c2"], results["c3"]
    assert len(read) < 500 and "smaller range" in read
    assert not list(tmp_path.rglob("c1*"))  # a file on disk is not copied
    for saved in (grep, memory):
        assert saved.startswith(result_store.SAVED_PREFIX)
        assert len(saved) < review_fork.REVIEW_READ_CAP
    assert (tmp_path / "tool-results" / "s1" / "c2.txt").read_text() == "x" * sizes["ws_grep"]
    # The review's limit is below what a chat turn allows for the same tools.
    assert review_fork.REVIEW_READ_CAP < result_store.cap_for("ws_grep")
    assert review_fork.READ_TOOLS <= review_fork.ALLOWED_TOOLS


def test_a_read_within_the_review_limit_is_whole(monkeypatch):
    text = "y" * review_fork.REVIEW_READ_CAP

    async def route(tool_name, call_input, **kw):
        return (text, [])

    monkeypatch.setattr("server.tool_router.route_tool", route)
    monkeypatch.setattr("server.costs.tracker.record_turn", lambda **kw: None)
    adapter = _ReadingAdapter([("ws_read_file", {})])
    asyncio.run(review_fork.run_review(_reading_fork(adapter)))
    assert adapter.calls[1]["messages"][-1]["content"][0]["content"] == text


def test_review_stops_at_the_round_limit_and_never_changes_the_request(monkeypatch):
    async def route(tool_name, call_input, **kw):
        return ("ok", [])

    monkeypatch.setattr("server.tool_router.route_tool", route)
    monkeypatch.setattr("server.costs.tracker.record_turn", lambda **kw: None)
    adapter = _ReadingAdapter([("memory_read", {})], never_stop=True)
    fork = _reading_fork(adapter)
    stats = asyncio.run(review_fork.run_review(fork))

    assert stats["ended"] == "round_cap"
    assert len(adapter.calls) == review_fork.MAX_ROUNDS <= 5
    for call in adapter.calls:
        # The parent's tools array and core boundary, and never a last round
        # (a last round drops the tools or forces the tool choice).
        assert call["tools"] is fork.tools and call["core"] == fork.core_count
        assert call["last"] is False
        assert call["messages"][: len(fork.messages)] == fork.messages


def test_review_message_lists_the_existing_memory_files(tmp_path):
    from server.memory.prompts import build_learning_review_prompt

    for scope, name, desc in (
        ("global", "zeta.md", "Prefers tabs"),
        ("global", "alpha.md", "Works in  Python\nmostly"),
        ("project", "notes.md", ""),
    ):
        folder = tmp_path / scope
        folder.mkdir(exist_ok=True)
        (folder / name).write_text(
            f"---\nname: {name[:-3]}\ndescription: {desc!r}\ntype: user\n---\n\nbody\n"
        )
    listing = extract._review_manifest(str(tmp_path / "global"), str(tmp_path / "project"))
    lines = listing.splitlines()
    assert [line.split()[1] for line in lines] == [
        "global/alpha.md",
        "global/zeta.md",
        "project/notes.md",
    ]
    assert all(len(line) < 250 for line in lines)
    # The same store gives the same text, whatever the file times are.
    import os

    os.utime(tmp_path / "global" / "alpha.md", (1, 1))
    assert extract._review_manifest(str(tmp_path / "global"), str(tmp_path / "project")) == listing

    prompt = build_learning_review_prompt(existing_memory=listing)
    from server.tool_surface import mention

    assert listing in prompt and f"Do not call {mention('memory_list')}" in prompt
    assert extract._review_manifest(None, None) in build_learning_review_prompt()


def test_run_review_puts_the_listing_in_the_one_appended_message(_plumbing):
    adapter = FakeAdapter()
    fork = _fork(adapter)
    asyncio.run(review_fork.run_review(fork, existing_memory="- global/tabs.md [user]: Tabs"))
    assert "- global/tabs.md [user]: Tabs" in adapter.calls[0]["messages"][-1]["content"]


def _memory_turn(name, result, *, is_error=False):
    block = {"type": "tool_result", "tool_use_id": "m1", "content": result}
    if is_error:
        block["is_error"] = True
    return [
        {"role": "user", "content": "please note that"},
        {
            "role": "assistant",
            "content": [{"type": "tool_use", "id": "m1", "name": name, "input": {}}],
        },
        {"role": "user", "content": [block]},
        {"role": "assistant", "content": [{"type": "text", "text": "Done."}]},
    ]


@pytest.fixture
def _review_hook(tmp_path, monkeypatch):
    global_dir = tmp_path / "global"
    global_dir.mkdir()
    monkeypatch.setattr(extract, "ensure_global_memory_dir", lambda: str(global_dir))
    monkeypatch.setattr(extract, "ensure_memory_dir", lambda ws: None)
    monkeypatch.setattr(extract, "DEFAULT_EXTRACT_INTERVAL", 1)
    monkeypatch.setattr(extract, "_fork_route", lambda fork: True)
    monkeypatch.setattr("server.infrastructure.cloud_guard.cloud_allowed", lambda: True)
    for state in (extract._cursors, extract._turn_counters, extract._inflight, extract._queued):
        state.clear()
    runs: list[dict] = []
    yield runs
    for state in (extract._cursors, extract._turn_counters, extract._inflight, extract._queued):
        state.clear()


def _end_turn(session_id, messages):
    fork = _fork(FakeAdapter(), messages=messages)
    return extract.maybe_extract_memory(
        messages=messages, session_id=session_id, ws_path=None, model_id="m", fork=fork
    )


@pytest.mark.parametrize(
    ("name", "result", "is_error", "reviewed"),
    [
        ("memory_write", "Memory file saved: a.md [scope: global]", False, False),
        ("memory_delete", "Memory file deleted: a.md [scope: global]", False, False),
        ("memory_write", "BLOCKED: content contains potential secrets (key).", False, True),
        ("memory_delete", "Memory file not found in global: a.md", False, True),
        ("memory_write", "Memory file saved: a.md [scope: global]", True, True),
        ("ws_read_file", "Memory file saved: a.md [scope: global]", False, True),
    ],
)
def test_a_turn_that_changed_memory_itself_gets_no_review(
    _review_hook, monkeypatch, name, result, is_error, reviewed
):
    runs = _review_hook

    async def fake_fork(fork, *, since_index, **kw):
        runs.append({"since": since_index})

    monkeypatch.setattr(extract, "_run_review_fork", fake_fork)
    messages = _memory_turn(name, result, is_error=is_error)
    asyncio.run(_end_turn("wrote", messages))
    assert bool(runs) is reviewed
    # Reviewed or not, the slice is done: the next review starts after it.
    assert extract._cursors["wrote"] == len(messages)

    later = messages + [{"role": "user", "content": "one more thing"}]
    runs.clear()
    asyncio.run(_end_turn("wrote", later))
    assert runs == [{"since": len(messages)}]


def test_turns_that_end_during_a_review_queue_one_review_of_the_latest_state(
    _review_hook, monkeypatch
):
    runs = _review_hook
    base = [{"role": "user", "content": "first"}]
    second = base + [{"role": "user", "content": "second"}]
    third = second + [{"role": "user", "content": "third"}]

    async def scenario():
        gate = asyncio.Event()

        async def slow_fork(fork, *, since_index, **kw):
            runs.append({"since": since_index, "seen": len(fork.messages)})
            if len(runs) == 1:
                await gate.wait()

        monkeypatch.setattr(extract, "_run_review_fork", slow_fork)
        first = asyncio.ensure_future(_end_turn("busy", base))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert len(runs) == 1
        # Two turns end while the first review runs: neither starts a review.
        await _end_turn("busy", second)
        await _end_turn("busy", third)
        assert len(runs) == 1 and set(extract._queued) == {"busy"}
        gate.set()
        await first

    asyncio.run(scenario())
    # One more review ran, on the latest messages, from where the first ended.
    assert runs == [
        {"since": 0, "seen": len(base)},
        {"since": len(base), "seen": len(third)},
    ]
    assert not extract._queued and not extract._inflight

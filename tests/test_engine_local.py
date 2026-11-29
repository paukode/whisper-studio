"""The local (llama-server) adapter on the unified turn engine (offline).

Ports the loop coverage from the pre-engine local path: thinking/text
normalization, tool rounds through the shared safety gate, approval pauses via
the unified store, unmodified arguments before dispatch, the empty-turn message,
token accounting (cached-prefix semantics), and the offline invariants (no
Bedrock client, empty tool-executor model id).
"""

import asyncio
import json

import server.local.server_stream as SS
from server.chat.engine.local import LocalAdapter
from server.chat.engine.pause import paused_sessions
from server.chat.engine.policy import LOCAL_POLICY
from server.chat.engine.runner import TurnContext, run_turn


def _fake_rounds(*rounds):
    """Stand-in for SS._stream_round: each round is
    (pieces, calls[, usage[, finish_reason]])."""
    box = {"i": 0}

    async def gen(base_url, payload):
        gen.payloads.append(payload)
        i = min(box["i"], len(rounds) - 1)
        box["i"] = i + 1
        pieces, calls, *rest = rounds[i]
        for kind, piece in pieces:
            yield (kind, piece)
        yield (
            "done",
            {
                "calls": calls,
                "finish_reason": rest[1] if len(rest) > 1 else ("tool_calls" if calls else "stop"),
                "usage": rest[0] if rest else {},
            },
        )

    gen.payloads = []
    return gen


def _assert_alternates(wire: list[dict]) -> None:
    """Strict chat templates need user and assistant turns to alternate. Tool
    traffic is the one exception: tool messages follow the assistant turn
    that called them, and a user turn may follow the tool messages."""
    body = [m for m in wire if m["role"] != "system"]
    assert body and body[0]["role"] == "user"
    for prev, cur in zip(body, body[1:], strict=False):
        if cur["role"] == "tool":
            assert prev["role"] == "tool" or prev.get("tool_calls")
        elif prev["role"] != "tool":
            assert prev["role"] != cur["role"], (prev, cur)


def _fake_tool_pipeline(monkeypatch, results_by_id=None, pending=False, capture=None):
    """Fake execute_tool_batch/process_tool_results with the given outcomes."""
    import server.tool_executor as TE

    async def fake_batch(tool_uses, **kw):
        if capture is not None:
            capture["tool_uses"] = tool_uses
            capture["batch_kwargs"] = kw
        return list(tool_uses)

    async def fake_process(states, budget_fn, **kw):
        if capture is not None:
            capture["process_kwargs"] = kw
        results = [
            {
                "type": "tool_result",
                "tool_use_id": t["id"],
                "content": (results_by_id or {}).get(t["id"], "ok"),
            }
            for t in states
        ]
        return (results, [], pending, False)

    monkeypatch.setattr(TE, "execute_tool_batch", fake_batch)
    monkeypatch.setattr(TE, "process_tool_results", fake_process)


def _run_local_turn(
    monkeypatch,
    rounds,
    *,
    messages=None,
    session_id="local-t",
    tools_enabled=False,
    thinking_level=None,
    **pipeline_kw,
):
    fake = _fake_rounds(*rounds)
    monkeypatch.setattr(SS, "_stream_round", fake)
    _fake_tool_pipeline(monkeypatch, **pipeline_kw)
    adapter = LocalAdapter(
        model_key="local_gemma",
        base_url="http://127.0.0.1:9999",
        system_prompt="sys",
        thinking_level=thinking_level,
        tools_enabled=tools_enabled,
    )
    ctx = TurnContext(
        cost_source="chat",
        session_id=session_id,
        model_key="local_gemma",
        model_id="local_gemma",
        messages=messages or [{"role": "user", "content": "hi"}],
        adapter=adapter,
        policy=LOCAL_POLICY,
        loop=None,
        executor=None,
        tool_exec_model_id="",
        memory_hooks=lambda msgs: None,
    )

    async def go():
        return [c async for c in run_turn(ctx)]

    return "".join(asyncio.run(go())), fake


def test_reasoning_becomes_thinking_events(monkeypatch):
    blob, _ = _run_local_turn(
        monkeypatch, [([("thinking", "hmm"), ("text", "answer")], [])], thinking_level="max"
    )
    assert '"thinking_start": true' in blob
    assert '"thinking": "hmm"' in blob
    assert '"thinking_stop": true' in blob
    assert '"text": "answer"' in blob
    assert blob.index('"thinking_stop"') < blob.index('"text": "answer"')
    assert blob.strip().endswith("data: [DONE]")


def test_thinking_stop_emitted_when_round_has_no_answer_text(monkeypatch):
    blob, _ = _run_local_turn(monkeypatch, [([("thinking", "only")], [])])
    assert '"thinking_start": true' in blob and '"thinking_stop": true' in blob


def test_tool_round_flows_the_shared_gate_and_feeds_results_back(monkeypatch):
    calls = [{"id": "c1", "name": "ws_read_file", "input": {"path": "a.py"}}]
    capture: dict = {}
    blob, fake = _run_local_turn(
        monkeypatch,
        [([], calls), ([("text", "done")], [])],
        tools_enabled=True,
        results_by_id={"c1": "print(1)"},
        capture=capture,
    )
    assert '"skill": "ws_read_file"' in blob
    assert '"path": "a.py"' in blob
    assert '"text": "done"' in blob
    # Offline invariant: the tool pipeline got the EMPTY model id (permission
    # explainer / auto-mode classifier stay off).
    assert capture["batch_kwargs"]["model_id"] == ""
    assert capture["process_kwargs"]["model_id"] == ""
    # Round 2's payload carries the native tool traffic (assistant tool_calls
    # + role:tool result), not user-folded text.
    round2 = fake.payloads[1]["messages"]
    assistant = [m for m in round2 if m.get("role") == "assistant" and m.get("tool_calls")]
    assert assistant and assistant[0]["tool_calls"][0]["function"]["name"] == "ws_read_file"
    tool_msgs = [m for m in round2 if m.get("role") == "tool"]
    assert tool_msgs and tool_msgs[0]["tool_call_id"] == "c1"
    assert tool_msgs[0]["content"] == "print(1)"


def test_parallel_calls_execute_in_one_round(monkeypatch):
    calls = [
        {"id": "a", "name": "ws_read_file", "input": {"path": "x"}},
        {"id": "b", "name": "ws_read_file", "input": {"path": "y"}},
    ]
    capture: dict = {}
    _run_local_turn(
        monkeypatch,
        [([], calls), ([("text", "ok")], [])],
        tools_enabled=True,
        capture=capture,
    )
    assert len(capture["tool_uses"]) == 2


def test_pause_on_approval_stashes_unified_state(monkeypatch):
    calls = [{"id": "w1", "name": "ws_write_file", "input": {"path": "a.txt"}}]
    paused_sessions.pop("local-pause", None)
    blob, _ = _run_local_turn(
        monkeypatch,
        [([], calls), ([("text", "after")], [])],
        session_id="local-pause",
        tools_enabled=True,
        results_by_id={"w1": "[Not executed]"},
        pending=True,
    )
    assert '"text"' not in blob  # the destructive action did NOT run
    assert "local-pause" in paused_sessions
    assert paused_sessions["local-pause"]["provider"] == "local"
    # The stashed canonical messages end with the assistant tool_use turn.
    stashed = paused_sessions.pop("local-pause")
    assert stashed["messages"][-1]["content"][-1]["type"] == "tool_use"
    assert blob.strip().endswith("data: [DONE]")


def test_last_round_payload_forbids_tools(monkeypatch):
    adapter = LocalAdapter(
        model_key="k",
        base_url="http://x",
        system_prompt="",
        thinking_level=None,
        tools_enabled=True,
    )
    fake = _fake_rounds(([("text", "final")], []))
    monkeypatch.setattr(SS, "_stream_round", fake)
    tools = [{"name": "t", "description": "", "input_schema": {}}]

    async def go():
        return [
            e
            async for e in adapter.stream_round(
                [{"role": "user", "content": "q"}], tools, None, 49, True
            )
        ]

    asyncio.run(go())
    assert fake.payloads[0]["tool_choice"] == "none"


def test_adapter_preserves_unmodified_argument_values(monkeypatch):
    import pytest

    from server.tool_inputs import ToolInputError, schemas_for_tools, validate_tool_input

    adapter = LocalAdapter(
        model_key="k",
        base_url="http://x",
        system_prompt="",
        thinking_level=None,
        tools_enabled=True,
    )
    given = {"n": "5", "b": "true"}
    fake = _fake_rounds(([], [{"id": "c", "name": "t", "input": given}]))
    monkeypatch.setattr(SS, "_stream_round", fake)
    tools = [
        {
            "name": "t",
            "description": "Stub integer and boolean inputs",
            "input_schema": {
                "type": "object",
                "properties": {"n": {"type": "integer"}, "b": {"type": "boolean"}},
            },
        }
    ]

    async def go():
        return [
            e
            async for e in adapter.stream_round(
                [{"role": "user", "content": "q"}], tools, None, 0, False
            )
        ]

    evs = asyncio.run(go())
    from server.chat.engine.events import ToolCall

    call = next(e for e in evs if isinstance(e, ToolCall))
    assert call.input == given == {"n": "5", "b": "true"}
    with pytest.raises(ToolInputError, match="type constraint"):
        validate_tool_input(call.name, call.input, schemas_for_tools(tools))
    assert call.input == given


def test_empty_turn_gets_an_explanatory_line(monkeypatch):
    blob, fake = _run_local_turn(monkeypatch, [([], [])])
    assert "No answer: the model ended its turn without producing any text" in blob
    # One retry is attempted before giving up.
    assert len(fake.payloads) == 2


def test_no_fallback_line_when_the_turn_produced_text(monkeypatch):
    blob, _ = _run_local_turn(monkeypatch, [([("text", "real answer")], [])])
    assert "No answer" not in blob


def test_empty_completion_retries_once_and_recovers(monkeypatch):
    """The exact stall reported live: a fine-tune decodes nothing after a tool
    result, then answers normally once nudged to continue."""
    blob, fake = _run_local_turn(monkeypatch, [([], []), ([("text", "recovered")], [])])
    assert "recovered" in blob
    assert "No answer" not in blob
    assert len(fake.payloads) == 2
    first_messages = fake.payloads[0]["messages"]
    retry_messages = fake.payloads[1]["messages"]
    # The nudge rides on the user's own turn instead of a second user turn,
    # and a plain chat round is not told about a tool result it never had.
    _assert_alternates(retry_messages)
    assert retry_messages[-1]["content"].startswith(first_messages[-1]["content"])
    assert "Continue" in retry_messages[-1]["content"]
    assert "tool result" not in retry_messages[-1]["content"]


def test_empty_completion_retry_still_empty_falls_back_once(monkeypatch):
    """Both attempts empty: exactly one retry, then the explanatory line — no
    infinite retry loop."""
    blob, fake = _run_local_turn(monkeypatch, [([], [])])
    assert "No answer" in blob
    assert len(fake.payloads) == 2


def test_context_overflow_raises_prompt_too_long_and_salvages(monkeypatch):
    calls_round = {"n": 0}

    async def overflow_then_answer(base_url, payload):
        calls_round["n"] += 1
        if calls_round["n"] == 1:
            raise RuntimeError(
                "the request exceeds the available context size (exceed_context_size)"
            )
        yield ("text", "Salvaged locally.")
        yield ("done", {"calls": [], "finish_reason": "stop", "usage": {}})

    monkeypatch.setattr(SS, "_stream_round", overflow_then_answer)
    _fake_tool_pipeline(monkeypatch)
    adapter = LocalAdapter(
        model_key="local_gemma",
        base_url="http://x",
        system_prompt="s",
        thinking_level=None,
        tools_enabled=False,
    )
    ctx = TurnContext(
        cost_source="chat",
        session_id="local-ptl",
        model_key="local_gemma",
        model_id="local_gemma",
        messages=[{"role": "user", "content": "big"}],
        adapter=adapter,
        policy=LOCAL_POLICY,
        loop=None,
        executor=None,
        tool_exec_model_id="",
        memory_hooks=lambda msgs: None,
    )

    async def go():
        return [c async for c in run_turn(ctx)]

    blob = "".join(asyncio.run(go()))
    assert "Context compaction failed" in blob
    assert "history is unchanged" in blob
    assert "Salvaged locally." not in blob
    assert calls_round["n"] == 1
    assert ctx.messages == [{"role": "user", "content": "big"}]
    assert blob.count("data: [DONE]") == 1


def test_usage_frame_reports_cached_prefix_semantics(monkeypatch):
    usage = {
        "prompt_tokens": 1000,
        "completion_tokens": 40,
        "prompt_tokens_details": {"cached_tokens": 900},
    }
    blob, _ = _run_local_turn(monkeypatch, [([("text", "hi")], [], usage)])
    frames = [
        json.loads(ln[6:])["usage"]
        for ln in blob.splitlines()
        if ln.startswith("data: ") and '"usage"' in ln
    ]
    assert frames[0]["input_tokens"] == 100  # prompt minus cached prefix
    assert frames[0]["cache_read_tokens"] == 900
    assert frames[0]["output_tokens"] == 40
    assert frames[0]["context_used"] == 1000  # full prompt: real window fill
    assert frames[0]["estimated_cost_usd"] == 0.0


def test_usage_falls_back_to_char_estimate_without_usage(monkeypatch):
    # No usage from the server: characters / 4 of the body posted and of the
    # text received, never 0 for an input that was certainly sent.
    from server.costs.capture import estimate_tokens, json_chars

    blob, fake = _run_local_turn(monkeypatch, [([("text", "x" * 80)], [])])
    frames = [
        json.loads(ln[6:])["usage"]
        for ln in blob.splitlines()
        if ln.startswith("data: ") and '"usage"' in ln
    ]
    assert frames[0]["input_tokens"] == estimate_tokens(json_chars(fake.payloads[-1])) > 0
    assert frames[0]["output_tokens"] == 20  # 80 chars / 4


def test_transport_error_surfaces_and_ends(monkeypatch):
    async def boom(base_url, payload):
        raise RuntimeError("connection refused")
        yield  # pragma: no cover

    monkeypatch.setattr(SS, "_stream_round", boom)
    _fake_tool_pipeline(monkeypatch)
    adapter = LocalAdapter(
        model_key="k",
        base_url="http://x",
        system_prompt="",
        thinking_level=None,
        tools_enabled=False,
    )
    ctx = TurnContext(
        cost_source="chat",
        session_id="local-err",
        model_key="k",
        model_id="k",
        messages=[{"role": "user", "content": "q"}],
        adapter=adapter,
        policy=LOCAL_POLICY,
        loop=None,
        executor=None,
        tool_exec_model_id="",
        memory_hooks=lambda msgs: None,
    )

    async def go():
        return [c async for c in run_turn(ctx)]

    blob = "".join(asyncio.run(go()))
    assert "connection refused" in blob
    assert blob.strip().endswith("data: [DONE]")


def test_conversion_flattens_blocks_and_keeps_tool_fidelity():
    adapter = LocalAdapter(
        model_key="k",
        base_url="http://x",
        system_prompt="SYS",
        thinking_level=None,
        tools_enabled=True,
    )
    msgs = adapter.to_openai_messages(
        [
            {"role": "user", "content": [{"type": "text", "text": "look"}, {"type": "image"}]},
            {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "Reading."},
                    {"type": "tool_use", "id": "c1", "name": "read", "input": {"p": 1}},
                ],
            },
            {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "c1", "content": "body"}],
            },
        ]
    )
    assert msgs[0] == {"role": "system", "content": "SYS"}
    assert msgs[1] == {"role": "user", "content": "look"}  # image dropped
    assert msgs[2]["tool_calls"][0]["function"]["name"] == "read"
    assert msgs[3] == {"role": "tool", "tool_call_id": "c1", "name": "read", "content": "body"}


def test_picture_tool_result_reaches_the_model_as_caption_and_note():
    """A screenshot result is an image block plus a caption. The model cannot
    see pictures, so it reads the caption and a note, never the payload."""
    from server.local.server_stream import IMAGE_NOT_SHOWN

    payload = "QUJD" * 5000
    msgs = _adapter().to_openai_messages(
        [
            {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": "c1", "name": "preview_screenshot", "input": {}}
                ],
            },
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "c1",
                        "content": [
                            {
                                "type": "image",
                                "source": {
                                    "type": "base64",
                                    "media_type": "image/jpeg",
                                    "data": payload,
                                },
                            },
                            {"type": "text", "text": "Screenshot of the page"},
                        ],
                    }
                ],
            },
        ]
    )
    tool = next(m for m in msgs if m["role"] == "tool")
    assert payload not in tool["content"]
    assert "Screenshot of the page" in tool["content"]
    assert IMAGE_NOT_SHOWN in tool["content"]
    assert len(tool["content"]) < len(payload)


def test_empty_completion_after_a_tool_result_keeps_the_tool_wording(monkeypatch):
    calls = [{"id": "c1", "name": "ws_read_file", "input": {"path": "a.py"}}]
    blob, fake = _run_local_turn(
        monkeypatch,
        [([], calls), ([], []), ([("text", "done")], [])],
        tools_enabled=True,
    )
    assert "done" in blob
    retry = fake.payloads[2]["messages"]
    _assert_alternates(retry)
    assert retry[-2]["role"] == "tool"
    assert "tool result" in retry[-1]["content"]


def _adapter():
    return LocalAdapter(
        model_key="k",
        base_url="http://x",
        system_prompt="SYS",
        thinking_level=None,
        tools_enabled=True,
    )


def test_conversion_keeps_block_boundaries():
    """A reminder or mid-turn note is its own block; on the wire it must not
    run straight into the user's words."""
    reminder = "<system-reminder>near the cap</system-reminder>"
    msgs = _adapter().to_openai_messages(
        [
            {
                "role": "user",
                "content": [{"type": "text", "text": "fix it"}, {"type": "text", "text": reminder}],
            }
        ]
    )
    user = msgs[-1]["content"]
    assert "fix it" in user and reminder in user
    between = user[user.index("fix it") + len("fix it") : user.index(reminder)]
    assert between and not between.strip()


def test_conversion_alternates_roles_for_every_source_of_neighbours():
    """An empty assistant row dropped from the history, the attachment lead
    before the first user turn, and the text after tool results all used to
    put two user turns side by side."""
    msgs = _adapter().to_openai_messages(
        [
            {"role": "user", "content": "[Files attached earlier in this session]"},
            {"role": "user", "content": "hey!"},
            {"role": "assistant", "content": ""},
            {"role": "user", "content": "second"},
            {
                "role": "assistant",
                "content": [{"type": "tool_use", "id": "c1", "name": "read", "input": {}}],
            },
            {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "c1", "content": "body"},
                    {"type": "text", "text": "<system-reminder>x</system-reminder>"},
                ],
            },
            {"role": "user", "content": "and a third"},
        ]
    )
    _assert_alternates(msgs)
    wire_text = json.dumps(msgs)
    for said in ("hey!", "second", "and a third", "Files attached", "system-reminder"):
        assert said in wire_text  # merged, never dropped
    assert any(m["role"] == "tool" and m["tool_call_id"] == "c1" for m in msgs)


def test_history_window_opening_on_an_assistant_reply_starts_at_the_user():
    msgs = _adapter().to_openai_messages(
        [
            {"role": "assistant", "content": "an old answer cut by the history cap"},
            {"role": "user", "content": "next question"},
        ]
    )
    _assert_alternates(msgs)
    assert msgs[1] == {"role": "user", "content": "next question"}


def test_conversion_tolerates_null_text_blocks():
    msgs = _adapter().to_openai_messages(
        [
            {
                "role": "user",
                "content": [{"type": "text", "text": None}, {"type": "text", "text": "q"}],
            }
        ]
    )
    assert msgs[-1] == {"role": "user", "content": "q"}


# ── finish_reason "length": the output cap cut the round off ────────────────


def test_answer_cut_by_the_output_cap_is_continued_not_committed(monkeypatch):
    """Cut off mid-answer, the round reports max_tokens: the engine says so and
    continues the answer instead of ending the turn on a half sentence."""
    blob, fake = _run_local_turn(
        monkeypatch,
        [([("text", "The first half of")], [], {}, "length"), ([("text", " the answer.")], [])],
    )
    assert "Output limit reached" in blob
    assert "The first half of" in blob and " the answer." in blob
    assert len(fake.payloads) == 2
    continued = fake.payloads[1]["messages"]
    _assert_alternates(continued)
    assert continued[-2] == {"role": "assistant", "content": "The first half of"}


def test_thinking_that_spends_the_whole_cap_names_the_limit(monkeypatch):
    """A thinking model can spend the whole cap reasoning. That is not a stall
    after a tool result: no nudge retry, no continuation, and the note names
    the output limit."""
    blob, fake = _run_local_turn(
        monkeypatch, [([("thinking", "a long chain")], [], {}, "length")], thinking_level="max"
    )
    assert len(fake.payloads) == 1
    assert "output limit" in blob
    assert "stall after a tool result" not in blob
    assert blob.strip().endswith("data: [DONE]")


def test_tool_call_cut_by_the_output_cap_is_never_run(monkeypatch):
    calls = [{"id": "w1", "name": "ws_write_file", "input": {}}]
    capture: dict = {}
    blob, fake = _run_local_turn(
        monkeypatch,
        [([("text", "Writing it now.")], calls, {}, "length")],
        tools_enabled=True,
        capture=capture,
    )
    assert "tool_uses" not in capture  # the truncated call never reached the pipeline
    assert '"skill_input"' not in blob
    assert "output limit" in blob and "ws_write_file" in blob
    assert len(fake.payloads) == 1

"""The memory check at the end of a turn (server/memory/turn_check.py): a turn
of real work that saved nothing is sent back once to save memory."""

import asyncio

import pytest

from server.infrastructure import session_paths
from server.memory import turn_check


@pytest.fixture
def ws(tmp_path, monkeypatch):
    monkeypatch.setenv("WHISPER_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr("server.infrastructure.config.load_config", lambda: {"memory": True})
    folder = tmp_path / "app"
    folder.mkdir()
    return str(folder)


def _turn(*rounds):
    """The prompt, then one assistant row per round with its calls."""
    messages = [{"role": "user", "content": "fix the build"}]
    for i, calls in enumerate(rounds):
        messages.append(
            {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": f"t{i}{j}", "name": name, "input": given}
                    for j, (name, given) in enumerate(calls)
                ],
            }
        )
        messages.append(
            {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": f"t{i}{j}", "content": "ok"}
                    for j in range(len(calls))
                ],
            }
        )
    return messages


READ = [("Read", {"path": "a.py"})]


def test_a_long_turn_that_saved_nothing_is_sent_back(ws):
    assert turn_check.nudge(_turn(*[READ] * 5), ws) == turn_check.NUDGE


def test_a_short_turn_is_not_sent_back(ws):
    assert turn_check.nudge(_turn(*[READ] * (turn_check.MIN_TOOL_ROUNDS - 1)), ws) is None


@pytest.mark.parametrize("tier", ["global", "project"])
def test_a_turn_that_saved_a_fact_is_not_sent_back(ws, tier):
    folder = (
        session_paths.global_memory_dir()
        if tier == "global"
        else session_paths.project_memory_dir(ws)
    )
    save = [("Write", {"action": "create", "path": f"{folder}/fact.md", "content": "x"})]
    assert turn_check.nudge(_turn(*[READ] * 5, save), ws) is None


def test_a_write_outside_memory_does_not_count(ws):
    write = [("Write", {"action": "create", "path": f"{ws}/notes.md", "content": "x"})]
    assert turn_check.nudge(_turn(*[READ] * 4, write), ws) == turn_check.NUDGE


def test_a_rule_recorded_with_remember_counts_as_a_save(ws):
    rule = [("Remember", {"target": "global_rules", "content": "Use pnpm."})]
    assert turn_check.nudge(_turn(*[READ] * 5, rule), ws) is None


def test_the_check_asks_once_per_turn(ws):
    messages = _turn(*[READ] * 5)
    messages.append({"role": "user", "content": f"[completion gate] {turn_check.NUDGE}"})
    assert turn_check.nudge(messages, ws) is None


def test_memory_off_never_sends_back(ws, monkeypatch):
    monkeypatch.setattr("server.infrastructure.config.load_config", lambda: {"memory": False})
    assert turn_check.nudge(_turn(*[READ] * 5), ws) is None


def test_only_the_current_turn_counts(ws):
    earlier = _turn(*[READ] * 5)
    earlier.append({"role": "assistant", "content": [{"type": "text", "text": "Done."}]})
    earlier.append({"role": "user", "content": "thanks, one more question"})
    earlier.append(
        {
            "role": "assistant",
            "content": [{"type": "tool_use", "id": "x", "name": "Read", "input": {"path": "a.py"}}],
        }
    )
    assert turn_check.nudge(earlier, ws) is None


def _run_turn(monkeypatch, ws, rounds, *, finish_check=None):
    from server import tool_executor
    from server.chat.engine import runner
    from server.chat.engine.events import RoundResult, Usage
    from server.chat.engine.policy import TurnPolicy
    from server.goals import GateDecision

    results = [
        RoundResult(stop_reason="tool_use", content=[call], usage=Usage()) for call in rounds
    ]
    done = RoundResult(
        stop_reason="end_turn", content=[{"type": "text", "text": "Done."}], usage=Usage()
    )
    sent: list[list] = []

    class Adapter:
        provider = "test"

        async def stream_round(self, *args):
            sent.append(list(args[0]) if args and isinstance(args[0], list) else [])
            yield results.pop(0) if results else done

    async def ran(name, tool_input, **kwargs):
        return "ok", []

    async def gate_passes(ctx):
        yield GateDecision()

    monkeypatch.setattr(tool_executor, "route_tool", ran)
    monkeypatch.setattr("server.goals.gate.run_gate_with_progress", gate_passes)

    async def run():
        ctx = runner.TurnContext(
            session_id="memory-check-turn",
            model_key="gpt6-luna",
            model_id="openai.gpt-6-luna",
            messages=[{"role": "user", "content": "fix the build"}],
            adapter=Adapter(),
            policy=TurnPolicy(max_rounds=12),
            loop=asyncio.get_running_loop(),
            executor=None,
            cost_source="chat",
            tool_exec_model_id="",
            ws_path=ws,
            mode="bypassPermissions",
            tool_catalog=lambda: ([{"name": "Read", "input_schema": {"type": "object"}}], None),
            finish_check=finish_check,
        )
        frames = [frame async for frame in runner.run_turn(ctx)]
        return frames, ctx

    return asyncio.run(run())


def _read(i):
    return {"type": "tool_use", "id": f"r{i}", "name": "Read", "input": {"path": "a.py"}}


def test_the_engine_sends_a_long_turn_back_once(monkeypatch, ws):
    frames, ctx = _run_turn(monkeypatch, ws, [_read(i) for i in range(5)])
    assert frames[-1] == "data: [DONE]\n\n"
    asked = [
        m
        for m in ctx.messages
        if m.get("role") == "user"
        and isinstance(m.get("content"), str)
        and turn_check.MARKER in m["content"]
    ]
    assert len(asked) == 1


def test_an_agent_run_is_not_sent_back(monkeypatch, ws):
    async def no_reason(reply, again):
        return None

    _frames, ctx = _run_turn(monkeypatch, ws, [_read(i) for i in range(5)], finish_check=no_reason)
    assert not any(
        isinstance(m.get("content"), str) and turn_check.MARKER in m["content"]
        for m in ctx.messages
    )

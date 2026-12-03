"""The completion gate's judge reads the reply it is gating.

The runner hands the gate the history and, apart from it, the reply being
gated (``GateContext.final_reply``): the reply is persisted only after the
decision. The context here is built the way the runner builds it, with the
reply only in ``final_reply``.
"""

import asyncio
from types import SimpleNamespace

from server.goals import GateContext, Verdict, gate
from server.goals import store as goal_store


def test_the_judge_reads_the_history_with_the_gated_reply(monkeypatch):
    from server import hooks
    from server.goals import evaluator

    async def no_stop(*a, **k):
        return SimpleNamespace(blocked=False, reason="")

    seen: list[list] = []

    def judge(goal, messages, **k):
        seen.append(messages)
        return Verdict("achieved", "done", 0.9)

    monkeypatch.setattr(hooks, "check_stop_hooks", no_stop)
    monkeypatch.setattr(gate, "_flag_on", lambda name: name == "goal_loop")
    monkeypatch.setattr(evaluator, "evaluate", judge)
    sid = "gate-one-transcript"
    goal_store.set_goal(sid, "ship the report")

    history = [{"role": "user", "content": "write the report"}]
    reply = [{"type": "text", "text": "The report is in the chat above."}]
    ctx = GateContext(
        session_id=sid, goal="ship the report", messages=list(history), final_reply=reply
    )
    assert asyncio.run(gate.run_completion_gate(ctx)).goal_achieved

    assert seen == [[*history, {"role": "assistant", "content": reply}]]
    # Judged on a copy: the runner's own list is left as it was.
    assert ctx.messages == history

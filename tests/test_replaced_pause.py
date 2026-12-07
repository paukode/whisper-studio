"""Card publication and resumption across a Clear while a chat stream still runs."""

import asyncio
import json
import uuid

import pytest

from server.chat import routes, stream_slot, turn_end_compaction
from server.chat.engine.events import RoundResult, Usage
from server.chat.engine.local import LocalAdapter
from server.chat.engine.pause import paused_sessions
from server.chat.session_reset import reset_turn_state
from tests.local_chat_stack import LOCAL_KEY, FakeRequest, install_local_stack
from tests.session_helpers import seed
from tests.test_turn_end_replaced_turn import _clear_and_reset, _Summaries, _text


@pytest.fixture
def chat(monkeypatch):
    install_local_stack(monkeypatch)
    sid = f"card-{uuid.uuid4()}"
    seed(sid)
    requests = []

    async def ask_or_answer(self, messages, tools, core_count, round_num, is_last_round):
        requests.append(messages)
        if any(b.get("type") == "tool_result" for b in _blocks(messages[-1])):
            yield RoundResult(
                stop_reason="end_turn",
                content=[{"type": "text", "text": "Finished."}],
                usage=Usage(input_tokens=312_000),
            )
            return
        plan = "old" if "old plan" in _text(messages) else "new"
        call = {
            "type": "tool_use",
            "id": f"q-{plan}",
            "name": "AskUser",
            "input": {"question": f"Which {plan} file?", "options": []},
        }
        yield RoundResult(stop_reason="tool_use", content=[call], usage=Usage())

    monkeypatch.setattr(LocalAdapter, "stream_round", ask_or_answer)
    try:
        yield sid, requests
    finally:
        reset_turn_state(sid)
        turn_end_compaction.cancel(sid)


def _blocks(message):
    return message["content"] if isinstance(message["content"], list) else []


async def _post(sid, rev, **body):
    return await routes.chat_endpoint(
        FakeRequest({"session_id": sid, "history_rev": rev, "model": LOCAL_KEY, **body})
    )


async def _read(response):
    return "".join([chunk async for chunk in response.body_iterator])


def _answer(plan):
    return {"tool_use_id": f"q-{plan}", "content": f"use {plan}.txt"}


def test_a_late_question_cannot_replace_the_pause_of_the_new_turn(chat, monkeypatch):
    sid, requests = chat
    summaries = _Summaries(monkeypatch)
    real = LocalAdapter.stream_round
    entered, release = asyncio.Event(), asyncio.Event()

    async def hold_old(self, messages, *args, **kwargs):
        if "old plan" in _text(messages):
            entered.set()
            await release.wait()
        async for event in real(self, messages, *args, **kwargs):
            yield event

    monkeypatch.setattr(LocalAdapter, "stream_round", hold_old)

    async def go():
        old = asyncio.create_task(_read(await _post(sid, 0, question="old plan")))
        await asyncio.wait_for(entered.wait(), 5)
        _clear_and_reset(sid)
        new = await _read(await _post(sid, 1, question="new plan"))
        assert '"user_question"' in new
        new_pause = paused_sessions[sid]
        release.set()
        frames = await old
        assert paused_sessions[sid] is new_pause
        assert '"user_question"' not in frames

        # A real answer resumes the replacement's model history and summary.
        await _read(await _post(sid, 1, approved_tool_result=_answer("new")))
        await turn_end_compaction._running[sid].task
        assert sid not in paused_sessions

    asyncio.run(go())
    (summary,) = summaries.calls
    for messages in [requests[-1], summary]:
        text = _text(messages)
        assert "new plan" in text and "use new.txt" in text and "old plan" not in text


def test_a_continuation_in_setup_cannot_take_a_pause_published_after_clear(chat, monkeypatch):
    sid, requests = chat
    from server.chat import mentions

    real = mentions.resolve_mentions
    entered, release = asyncio.Event(), asyncio.Event()

    async def hold_answer(question, *args):
        if not question:
            entered.set()
            await release.wait()
        return await real(question, *args)

    monkeypatch.setattr(mentions, "resolve_mentions", hold_answer)

    async def go():
        await _read(await _post(sid, 0, question="old plan"))
        old = asyncio.create_task(_read(await _post(sid, 0, approved_tool_result=_answer("old"))))
        await asyncio.wait_for(entered.wait(), 5)
        # The original pause remains available if setup fails. It does not
        # entitle a duplicate submission to take the new continuation's slot.
        duplicate = await _post(sid, 0, approved_tool_result=_answer("old"))
        assert duplicate.status_code == 409
        _clear_and_reset(sid)
        await _read(await _post(sid, 1, question="new plan"))
        pause = paused_sessions[sid]
        release.set()
        await old
        assert paused_sessions[sid] is pause
        assert len(requests) == 2  # Neither turn's model was sent the late answer.

    asyncio.run(go())


@pytest.mark.parametrize("skip", [False, True])
def test_only_the_card_that_paused_the_turn_can_resume_it(chat, monkeypatch, skip):
    sid, requests = chat
    summaries = _Summaries(monkeypatch)

    def body(plan):
        if skip:
            return {"skipped_cards": [f"q-{plan}"], "question": "skip this question"}
        return {"approved_tool_result": [_answer(plan)]}

    async def go():
        await _read(await _post(sid, 0, question="new plan"))
        pause = paused_sessions[sid]
        refused = await _post(sid, 0, **body("old"))
        assert refused.status_code == 409
        assert sid not in stream_slot.active_streams and paused_sessions[sid] is pause
        assert len(requests) == 1

        await _read(await _post(sid, 0, **body("new")))
        await turn_end_compaction._running[sid].task
        assert sid not in paused_sessions

    asyncio.run(go())
    (summary,) = summaries.calls
    for messages in [requests[-1], summary]:
        assert "new plan" in _text(messages)
        assert ("skip this question" if skip else "use new.txt") in _text(messages)
        assert "q-new" in json.dumps(messages) and "q-old" not in json.dumps(messages)


def test_a_card_can_resume_before_the_paused_stream_releases_its_slot(chat, monkeypatch):
    sid, requests = chat
    _Summaries(monkeypatch)

    async def go():
        asking = await _post(sid, 0, question="new plan")
        async for chunk in asking.body_iterator:
            if '"user_question"' in chunk:
                break
        assert stream_slot.is_live(sid)
        await _read(await _post(sid, 0, approved_tool_result=_answer("new")))
        await turn_end_compaction._running[sid].task
        assert "use new.txt" in _text(requests[-1])
        # The stream was parked just past the card. Finishing it must not
        # publish the consumed pause again.
        assert (await _read(asking)).endswith("data: [DONE]\n\n")
        assert sid not in paused_sessions

    asyncio.run(go())


def test_skipping_a_card_keeps_queued_messages_and_pre_pause_reads(chat, monkeypatch):
    from server.chat.engine import midturn_inbox
    from tests.session_helpers import history_of, set_history
    from tests.test_turn_end_boundaries import task_report

    sid, requests = chat
    summaries = _Summaries(monkeypatch)
    before, late = task_report("read-before-card", 1), task_report("not-delivered", 2)
    note = "Please include the appendix"

    async def go():
        asking = await _post(sid, 0, question="new plan")
        assert midturn_inbox.push(
            sid,
            before["taskReport"]["output_tail"],
            midturn_inbox.TASK_REPORT,
            {**before["taskReport"], "row_ids": [before["id"]]},
        )
        async for chunk in asking.body_iterator:
            if '"user_question"' in chunk:
                question_id = json.loads(chunk.removeprefix("data:"))["user_question"][
                    "tool_use_id"
                ]
                break
        queued = await _post(sid, 0, midturn=True, question=note)
        assert json.loads(queued.body) == {"queued_into_running_turn": True}
        set_history(sid, [before, late])
        resumed = await _post(sid, 0, skipped_cards=[question_id], question="Use the default")
        frames = await _read(resumed)
        assert note in frames and '"midturn_read"' in frames
        await _read(asking)
        await turn_end_compaction._running[sid].task

    asyncio.run(go())
    (summary,) = summaries.calls
    for messages in (requests[-1], summary):
        assert note in _text(messages) and before["taskReport"]["output_tail"] in _text(messages)
        assert "Use the default" in _text(messages)
    (row,) = [r for r in history_of(sid) if r["role"] == "compact_summary"]
    assert row["compactSummary"]["unread"] == [late["id"]]


def test_clear_during_an_approval_check_leaves_no_runnable_card(monkeypatch):
    from server.approval import cards
    from server.approval.bootstrap import register_defaults
    from server.approval.markers import approval_request
    from server.tool_executor import ToolState, process_tool_results

    register_defaults()
    sid = f"approval-{uuid.uuid4()}"
    token = 1.0
    state = ToolState(
        {"id": "tu1", "name": "Bash"}, output=approval_request({"action": "Bash", "command": "pwd"})
    )
    entered, release = asyncio.Event(), asyncio.Event()

    async def explain(**kwargs):
        entered.set()
        await release.wait()

    monkeypatch.setattr("server.tool_approvals.explain_permission", explain)

    async def go():
        stream_slot.claim(sid, token, fresh=True)
        gate = asyncio.create_task(
            process_tool_results(
                [state],
                session_id=sid,
                cost_session_id=sid,
                slot_token=token,
                model_id="test",
                config={"enabled": True},
            )
        )
        await asyncio.wait_for(entered.wait(), 5)
        reset_turn_state(sid)
        release.set()
        _, frames, _, _ = await gate
        assert not any('"approval_request"' in frame for frame in frames)
        assert cards.forget_session(sid) == 0

    try:
        asyncio.run(go())
    finally:
        reset_turn_state(sid)

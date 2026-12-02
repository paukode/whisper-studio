"""Golden-frame acceptance tests for the chat turn loop.

These pin the exact SSE frame sequences the Anthropic chat loop emits for the
core scenarios. They are the parity contract for the P2+ turn-engine cutover:
the new engine must reproduce every fixture frame-for-frame. See
tests/golden_harness.py for the harness and the GOLDEN_RECORD regen flow.
"""

from tests.golden_harness import (
    FakeBedrockClient,
    assert_golden,
    msg_end,
    msg_start,
    run_chat_turn,
    text_block,
    thinking_block,
    tool_use_block,
)


def test_golden_plain_text_turn(monkeypatch):
    client = FakeBedrockClient(
        [
            [msg_start(), *text_block("Hello there."), *msg_end()],
        ]
    )
    lines = run_chat_turn(monkeypatch, client, {"question": "say hello"})
    assert_golden("plain_text", lines)


def test_golden_thinking_then_text(monkeypatch):
    client = FakeBedrockClient(
        [
            [
                msg_start(),
                *thinking_block("pondering...", index=0),
                *text_block("Answer after thought.", index=1),
                *msg_end(),
            ],
        ]
    )
    lines = run_chat_turn(monkeypatch, client, {"question": "think first"})
    assert_golden("thinking_then_text", lines)


def test_golden_tool_round_then_answer(monkeypatch):
    # Round 1: the model calls AnalyzeDocument, the surface name of
    # analyze_document (deterministic offline result: "No documents
    # attached."). Round 2: it answers from the tool result. The frames name
    # the handler, as the UI reads them.
    client = FakeBedrockClient(
        [
            [
                msg_start(),
                *tool_use_block("tu_1", "AnalyzeDocument", {"filename": "x.md", "question": "?"}),
                *msg_end(stop_reason="tool_use"),
            ],
            [msg_start(), *text_block("Nothing attached."), *msg_end()],
        ]
    )
    lines = run_chat_turn(monkeypatch, client, {"question": "read my file"})
    assert_golden("tool_round_then_answer", lines)
    # The follow-up request must carry the tool_use/tool_result pair.
    round2_msgs = client.requests[1]["messages"]
    assert round2_msgs[-2]["role"] == "assistant"
    assert round2_msgs[-1]["role"] == "user"
    assert round2_msgs[-1]["content"][0]["type"] == "tool_result"


def test_golden_ask_user_pause_and_resume(monkeypatch):
    from server.chat.engine.pause import paused_sessions

    paused_sessions.clear()
    client = FakeBedrockClient(
        [
            [
                msg_start(),
                *tool_use_block(
                    "tu_q",
                    "AskUser",
                    {"question": "Which env?", "options": ["dev", "prod"]},
                ),
                *msg_end(stop_reason="tool_use"),
            ],
            [msg_start(), *text_block("Deploying to prod."), *msg_end()],
        ]
    )
    lines = run_chat_turn(monkeypatch, client, {"question": "deploy"})
    assert_golden("ask_user_pause", lines)
    assert "golden-session" in paused_sessions

    resume_lines = run_chat_turn(
        monkeypatch,
        client,
        {
            "question": "",
            "approved_tool_result": {"tool_use_id": "tu_q", "content": "prod"},
        },
    )
    assert_golden("ask_user_resume", resume_lines)
    assert "golden-session" not in paused_sessions


def test_golden_mid_stream_error(monkeypatch):
    client = FakeBedrockClient(
        [
            [
                msg_start(),
                *text_block("partial"),
                {"internalServerException": {"message": "boom"}},
            ],
        ]
    )
    lines = run_chat_turn(monkeypatch, client, {"question": "explode"})
    assert_golden("mid_stream_error", lines)


def test_golden_midturn_message_splits_the_reply(monkeypatch):
    # The user adds a note once the first answer is written, as the turn takes
    # its last look at the inbox. The turn answers it in a second round, and
    # the midturn_read frame between the two answers is where the client
    # starts a new reply.
    from server.chat.engine import midturn_inbox

    real_close = midturn_inbox.close_if_empty
    sent = []

    def note_at_the_last_look(session_id):
        if not sent:
            sent.append(midturn_inbox.push(session_id, "Dana and Miles are from my team"))
        return real_close(session_id)

    monkeypatch.setattr(midturn_inbox, "close_if_empty", note_at_the_last_look)
    client = FakeBedrockClient(
        [
            [msg_start(), *text_block("First draft."), *msg_end()],
            [msg_start(), *text_block("Second draft."), *msg_end()],
        ]
    )
    lines = run_chat_turn(monkeypatch, client, {"question": "write a short email"})
    assert sent == [True]
    assert_golden("midturn_note_splits_reply", lines)


def test_golden_midturn_message_restarts_an_unanswered_round(monkeypatch):
    # The note is waiting before the round has shown any answer: the round
    # stops (round_discarded), the next one reads the note (midturn_read) and
    # is the only answer. The first round's draft never reaches the client.
    from server.chat.engine import midturn_inbox

    def user_sends_a_note():
        assert midturn_inbox.push("golden-session", "Dana and Miles are from my team")

    client = FakeBedrockClient(
        [
            [
                user_sends_a_note,
                msg_start(),
                *thinking_block("drafting for all three", index=0),
                *text_block("First draft.", index=1),
                *msg_end(),
            ],
            [msg_start(), *text_block("Second draft."), *msg_end()],
        ]
    )
    lines = run_chat_turn(monkeypatch, client, {"question": "write a short email"})
    assert not any("First draft" in ln for ln in lines)
    assert_golden("midturn_note_restarts_round", lines)


def test_golden_verified_claim_receipt(monkeypatch):
    # The reply says it saved a memory after a memory_write that succeeded:
    # the claim holds, and a deliveries frame follows the sentence
    # (server/chat/claim_guard.py).
    import server.memory.executor  # noqa: F401 - registers memory_write

    note = {
        "filename": "golden_note.md",
        "name": "golden note",
        "type": "user",
        "scope": "global",
        "description": "answer length",
        "content": "Prefers short answers.",
    }
    client = FakeBedrockClient(
        [
            [
                msg_start(),
                *tool_use_block("tu_m", "Memory", {"action": "write", **note}),
                *msg_end(stop_reason="tool_use"),
            ],
            [msg_start(), *text_block("Saved that to your memory."), *msg_end()],
        ]
    )
    lines = run_chat_turn(monkeypatch, client, {"question": "remember I like short answers"})
    assert_golden("verified_claim_receipt", lines)


def test_golden_false_claim_held(monkeypatch):
    # The reply says it saved a file that does not exist: the sentence is never
    # sent, the gate sends the model back with no card in the chat, and the
    # corrected answer is what the user reads.
    client = FakeBedrockClient(
        [
            [
                msg_start(),
                *text_block("Saved the report to /Users/nobody-golden/report.docx."),
                *msg_end(),
            ],
            [msg_start(), *text_block("I could not write report.docx."), *msg_end()],
        ]
    )
    lines = run_chat_turn(monkeypatch, client, {"question": "summarize the meeting"})
    assert_golden("false_claim_held", lines)

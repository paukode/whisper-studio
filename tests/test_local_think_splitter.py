"""Inline <think> splitting on the local SSE stream (server/local/server_stream.py).

mlx_lm reports ``has_thinking`` False for many Qwen MLX finetunes, so it does
not separate reasoning onto its own field: the whole thought block arrives inline
in ``content`` as ``<think>...</think>``. _ThinkSplitter routes that leading
block to the thinking channel so the UI shows "Thinking...", not just
"Generating...". These assert the channel each piece lands on, across chunk
boundaries, never a frozen internal shape.
"""

from __future__ import annotations

from server.local.server_stream import _ThinkSplitter


def _split(chunks: list[str]) -> list[tuple[str, str]]:
    """Feed ``chunks`` through a fresh splitter and merge neighbours of the same
    channel, so a test asserts WHICH channel text landed on, not how the stream
    happened to be cut."""
    s = _ThinkSplitter()
    out: list[tuple[str, str]] = []
    for c in chunks:
        out += s.feed(c)
    out += s.flush()
    merged: list[list] = []
    for kind, piece in out:
        if merged and merged[-1][0] == kind:
            merged[-1][1] += piece
        else:
            merged.append([kind, piece])
    return [(k, v) for k, v in merged]


def _thinking(parts: list[tuple[str, str]]) -> str:
    return "".join(v for k, v in parts if k == "thinking")


def _text(parts: list[tuple[str, str]]) -> str:
    return "".join(v for k, v in parts if k == "text")


def test_leading_block_splits_into_thinking_then_answer():
    parts = _split(["<think>reasoning here</think>the answer"])
    assert _thinking(parts) == "reasoning here"
    assert _text(parts) == "the answer"


def test_tags_split_across_chunks_are_not_missed():
    parts = _split(["<thi", "nk>reason", "ing</thi", "nk>ans", "wer"])
    assert _thinking(parts) == "reasoning"
    assert _text(parts) == "answer"


def test_token_by_token_stream():
    parts = _split(list("<think>a b c</think>done"))
    assert _thinking(parts) == "a b c"
    assert _text(parts) == "done"


def test_plain_answer_has_no_thinking_and_is_not_held_back():
    answer = "Let me use Python to extract the key from the data files right now"
    parts = _split([answer])
    assert _thinking(parts) == ""
    assert _text(parts) == answer


def test_short_plain_answer():
    parts = _split(["hi"])
    assert parts == [("text", "hi")]


def test_close_only_stream_is_left_as_text():
    # A block is recognized only when <think> OPENS the content. A stream that
    # emits just a closing tag (a model whose prompt opened the block) is left
    # as text rather than guessed at, so a plain answer is never mis-split.
    text = "reasoning only</think>final answer"
    parts = _split([text])
    assert _thinking(parts) == ""
    assert _text(parts) == text


def test_unclosed_block_at_stream_end_is_still_thinking():
    parts = _split(["<think>cut off while still thinking"])
    assert _thinking(parts) == "cut off while still thinking"
    assert _text(parts) == ""


def test_leading_whitespace_before_tag_is_dropped_not_shown_as_answer():
    parts = _split(["\n", "<think>r</think>", "A"])
    assert _thinking(parts) == "r"
    assert _text(parts) == "A"


def test_literal_tag_in_prose_after_answer_started_stays_in_answer():
    # Once the answer is flowing, a later "<think>" is prose, not a new block.
    answer = "Here is how you write a thought block: <think>like this</think> ok"
    parts = _split([answer])
    assert _thinking(parts) == ""
    assert _text(parts) == answer

"""The map-reduce chunker: line-anchored, structure-aware chunks."""

from server.summarize.chunker import chunk_text


def test_chunk_text_line_ranges_and_overlap():
    text = "\n".join(f"line {i}" for i in range(1, 401))  # 400 plain lines, no boundaries
    chunks = chunk_text(text, max_tokens=20, overlap_tokens=4)
    assert len(chunks) > 1
    assert chunks[0]["start_line"] == 1
    # contiguous + overlapping: each chunk starts at/before the previous end.
    for a, b in zip(chunks, chunks[1:], strict=False):
        assert b["start_line"] <= a["end_line"] + 1
    assert chunks[-1]["end_line"] == 400  # full coverage


def test_chunk_text_empty():
    assert chunk_text("", max_tokens=20, overlap_tokens=4) == []
    assert chunk_text("   \n  \n", max_tokens=20, overlap_tokens=4) == []


def test_chunk_splits_at_code_definitions():
    text = (
        "def alpha():\n    a = 1\n    return a\n"
        "\n"
        "def beta():\n    b = 2\n    return b\n"
        "\n"
        "def gamma():\n    c = 3\n    return c\n"
    )
    chunks = chunk_text(text, max_tokens=20, overlap_tokens=2)
    firsts = [c["text"].splitlines()[0] for c in chunks]
    assert firsts == ["def alpha():", "def beta():", "def gamma():"]  # each chunk = one function


def test_chunk_splits_at_markdown_headings():
    md = "# Intro\nsome intro text\n\n# Details\nmore detail text\n\n# End\nfinal text\n"
    chunks = chunk_text(md, max_tokens=12, overlap_tokens=2)
    firsts = [c["text"].splitlines()[0] for c in chunks]
    assert firsts[0].startswith("# Intro")
    assert any(f.startswith("# Details") for f in firsts)

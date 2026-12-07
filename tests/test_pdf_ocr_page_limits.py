"""A scanned PDF says which pages its text leaves out.

Two limits bound the OCR of a scan: the extractor renders a fixed number of
pages, and the cloud reader takes fewer pictures in one call than that. The
text names every page of the document that no reader read, whichever limit
left it out, and has no such note when the text covers every page. A reader
that fails or answers empty covers no page. Pages that Apple Vision examined
and found blank count as read.
"""

from __future__ import annotations

import io
import json
import re

import pytest
from PIL import Image

import server.extract.ocr as ocr
import server.extract.pdf as pdf
from server.extract import convert_document

RENDER_LIMIT = pdf._MAX_OCR_PAGES
CLOUD_LIMIT = ocr._MAX_HAIKU_IMAGES


def _scan(pages: int) -> bytes:
    """A PDF of blank page pictures: no text layer, so it goes to OCR."""
    sheets = [Image.new("L", (24, 24), 255) for _ in range(pages)]
    buf = io.BytesIO()
    sheets[0].save(buf, format="PDF", save_all=True, append_images=sheets[1:])
    return buf.getvalue()


@pytest.fixture
def readers(monkeypatch):
    """Both OCR readers as placeholders that write ``PAGE n`` for the n-th
    picture they get. ``use("vision")`` lets Apple Vision read;
    ``use("cloud")`` makes it find nothing, so the cloud reader runs.
    ``sent`` holds the number of pictures of each cloud call."""
    state = {"reader": "vision", "sent": []}

    def vision(images):
        if state["reader"] != "vision":
            return ""
        return "\n\n".join(f"PAGE {i}" for i in range(1, len(images) + 1))

    def invoke(client, *, model_id, body, source, **kwargs):
        content = json.loads(body)["messages"][0]["content"]
        pictures = [b for b in content if b["type"] == "image"]
        state["sent"].append(len(pictures))
        text = "\n\n".join(f"PAGE {i}" for i in range(1, len(pictures) + 1))
        return {
            "stop_reason": state.get("stop_reason", "end_turn"),
            "content": [{"type": "text", "text": state.get("text", text)}],
        }

    import server.chat.infra as infra
    import server.costs.calls as calls
    from server.infrastructure import cloud_guard

    monkeypatch.setattr(ocr, "_ocr_with_apple_vision", vision)
    monkeypatch.setattr(ocr, "_aws_available", lambda: True)
    monkeypatch.setattr(cloud_guard, "cloud_allowed", lambda: True)
    monkeypatch.setattr(infra, "_get_bedrock_client", lambda: object())
    monkeypatch.setattr(infra, "_get_chat_models", lambda: {"haiku": "invented-haiku"})
    monkeypatch.setattr(calls, "invoke_claude", invoke)

    def use(reader: str):
        state["reader"] = reader
        return state

    return use


def _pages_in(text: str) -> list[int]:
    return [int(n) for n in re.findall(r"^PAGE (\d+)$", text, flags=re.M)]


def _note(text: str) -> str:
    """The bracketed line that follows the page text, '' when there is none."""
    tail = text.rsplit("\n\n", 1)[-1]
    return tail if tail.startswith("[") else ""


def test_the_cloud_reader_names_the_pages_it_left_out(readers):
    total = RENDER_LIMIT - 1  # every page is rendered
    assert total > CLOUD_LIMIT
    state = readers("cloud")

    text = convert_document(_scan(total), ".pdf", "scan.pdf")

    assert state["sent"] == [CLOUD_LIMIT]  # the limit of one call is kept
    assert _pages_in(text) == list(range(1, CLOUD_LIMIT + 1))
    note = _note(text)
    assert f"pages {CLOUD_LIMIT + 1} to {total}" in note
    assert f"{CLOUD_LIMIT} of {total}" in note


@pytest.mark.parametrize("total", [CLOUD_LIMIT, RENDER_LIMIT + 3])
def test_a_truncated_reply_keeps_text_without_claiming_page_coverage(readers, total):
    state = readers("cloud")
    state.update(stop_reason="max_tokens", text="Invoice 721\n\nTotal due: ")

    text = convert_document(_scan(total), ".pdf", "scan.pdf")

    assert state["sent"] == [CLOUD_LIMIT]
    note = _note(text)
    assert note, "a partial transcription must not be presented as complete"
    assert text.removesuffix("\n\n" + note) == state["text"].strip()
    assert "incomplete" in note.lower() and "output limit" in note.lower()
    assert f"first {CLOUD_LIMIT} of {total} pages" in note and "sent" in note
    assert "unverified" in note and "read the first" not in note
    if total > CLOUD_LIMIT:
        assert f"pages {CLOUD_LIMIT + 1} to {total} were not sent" in note.lower()
    else:
        assert "not sent" not in note


@pytest.mark.parametrize("reason", ["model_context_window_exceeded", "pause_turn", None])
def test_an_unfinished_or_unconfirmed_cloud_reply_is_not_a_complete_image(readers, reason):
    state = readers("cloud")
    state.update(stop_reason=reason, text="Invoice 721")

    text = ocr.ocr_images([Image.new("L", (24, 24))])

    assert text.startswith("Invoice 721\n\n[")
    assert "unverified" in text.lower() or "incomplete" in text.lower()


def test_an_empty_truncated_reply_does_not_imply_blank_pages(readers):
    state = readers("cloud")
    state.update(stop_reason="max_tokens", text="")

    text = convert_document(_scan(CLOUD_LIMIT), ".pdf", "scan.pdf")

    assert "incomplete" in text.lower() and "unverified" in text.lower()
    assert "No text recognized" not in text


def test_a_scan_that_one_reader_read_in_full_has_no_note(readers):
    total = RENDER_LIMIT - 1
    readers("vision")
    text = convert_document(_scan(total), ".pdf", "scan.pdf")
    assert _pages_in(text) == list(range(1, total + 1))
    assert _note(text) == ""

    state = readers("cloud")
    text = convert_document(_scan(CLOUD_LIMIT), ".pdf", "scan.pdf")
    assert state["sent"] == [CLOUD_LIMIT]
    assert _pages_in(text) == list(range(1, CLOUD_LIMIT + 1))
    assert _note(text) == ""


def test_a_scan_of_exactly_the_render_limit_has_no_note(readers):
    readers("vision")
    text = convert_document(_scan(RENDER_LIMIT), ".pdf", "scan.pdf")
    assert _pages_in(text) == list(range(1, RENDER_LIMIT + 1))
    assert _note(text) == ""


@pytest.mark.parametrize(("reader", "read"), [("vision", RENDER_LIMIT), ("cloud", CLOUD_LIMIT)])
def test_a_scan_longer_than_the_render_limit_names_all_unread_pages(readers, reader, read):
    total = RENDER_LIMIT + 3
    readers(reader)

    text = convert_document(_scan(total), ".pdf", "scan.pdf")

    assert _pages_in(text) == list(range(1, read + 1))
    note = _note(text)
    assert f"pages {read + 1} to {total}" in note
    assert f"{read} of {total}" in note
    assert text.count("[") == 1  # one note, not one for each limit


def test_one_page_left_out_is_named_as_one_page(readers):
    total = CLOUD_LIMIT + 1
    readers("cloud")
    text = convert_document(_scan(total), ".pdf", "scan.pdf")
    note = _note(text)
    assert f"page {total}" in note and f"pages {total}" not in note


def test_no_text_on_the_rendered_pages_still_names_the_pages_not_rendered(readers, monkeypatch):
    total = RENDER_LIMIT + 2
    readers("cloud")
    monkeypatch.setattr(ocr, "_aws_available", lambda: False)  # no reader finds text

    text = convert_document(_scan(total), ".pdf", "scan.pdf")

    assert _pages_in(text) == []
    assert f"pages {RENDER_LIMIT + 1} to {total}" in _note(text)


def _no_vision(monkeypatch):
    """Apple Vision does not complete (not installed, or it raised)."""

    def broken(images):
        raise RuntimeError("ocrmac is not installed")

    monkeypatch.setattr(ocr, "_ocr_with_apple_vision", broken)


def _range_in(note: str) -> tuple[int, int]:
    first, last = re.search(r"pages (\d+) to (\d+) are not in this text", note).groups()
    return int(first), int(last)


@pytest.mark.parametrize("total", [RENDER_LIMIT - 1, RENDER_LIMIT + 3])
@pytest.mark.parametrize("answer", ["empty", "raises"])
def test_a_cloud_reader_that_finds_nothing_leaves_every_page_unread(
    readers, monkeypatch, total, answer
):
    """No reader covered a page: the note names all of them, the pages sent
    and not answered, the rendered pages not sent and the pages not rendered."""
    state = readers("cloud")
    _no_vision(monkeypatch)
    import server.costs.calls as calls

    def invoke(client, *, model_id, body, source, **kwargs):
        content = json.loads(body)["messages"][0]["content"]
        state["sent"].append(len([b for b in content if b["type"] == "image"]))
        if answer == "raises":
            # Not an access error: that would turn the reader off for the process.
            raise RuntimeError("the model stream stopped")
        return {"stop_reason": "end_turn", "content": [{"type": "text", "text": ""}]}

    monkeypatch.setattr(calls, "invoke_claude", invoke)

    text = convert_document(_scan(total), ".pdf", "scan.pdf")

    assert state["sent"] == [CLOUD_LIMIT]  # the limit of one call is kept
    assert _pages_in(text) == []
    assert text.startswith("[No text recognized]")
    assert _range_in(_note(text)) == (1, total)


def test_no_reader_used_names_every_page(readers, monkeypatch):
    total = RENDER_LIMIT + 2
    readers("cloud")
    _no_vision(monkeypatch)
    monkeypatch.setattr(ocr, "_aws_available", lambda: False)  # no credentials

    text = convert_document(_scan(total), ".pdf", "scan.pdf")

    assert _pages_in(text) == []
    assert _range_in(_note(text)) == (1, total)


def test_pages_apple_vision_examined_and_found_blank_count_as_read(readers, monkeypatch):
    """Apple Vision completed on every rendered page and found no text, and the
    cloud reader found none either: the pages were read, so no note."""
    total = RENDER_LIMIT - 1
    state = readers("cloud")
    import server.costs.calls as calls

    def empty(client, *, model_id, body, source, **kwargs):
        state["sent"].append(1)
        return {"stop_reason": "end_turn", "content": [{"type": "text", "text": ""}]}

    monkeypatch.setattr(calls, "invoke_claude", empty)

    text = convert_document(_scan(total), ".pdf", "scan.pdf")

    assert state["sent"] == [1]
    assert text == "[No text recognized]"

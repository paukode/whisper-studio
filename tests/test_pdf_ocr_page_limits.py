"""A scanned PDF says which pages its text leaves out.

Two limits bound the OCR of a scan: the extractor renders a fixed number of
pages, and the cloud reader takes fewer pictures in one call than that. The
text names every page of the document that no reader read, whichever limit
left it out, and has no such note when the text covers every page.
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
        return {"content": [{"type": "text", "text": text}]}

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

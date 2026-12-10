"""WebFetch reads a long page in parts, and a URL with a #fragment starts at
the element that the fragment names (server/executors/web.py).

Field case: an explore agent could not read the str.rstrip section of the
Python "Built-in Types" page. The text stopped at 30,000 characters, and the
HTML read stopped at 512 KB, so the end of the page could not be reached.

The real exec_web_fetch, parser and part logic run; only the HTTP response
is faked.
"""

from __future__ import annotations

import re

import pytest

from server.executors import web
from server.executors.web import PAGE_CHARS, _HTMLToText
from server.security.outside_content import unframe


class _Response:
    def __init__(self, html: str):
        self.status = 200
        self.headers = {"Content-Type": "text/html; charset=utf-8"}
        self._body = html.encode("utf-8")

    def read(self, n: int) -> bytes:
        return self._body[:n]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def serve(monkeypatch):
    """serve(html) makes every fetch return that page; the requests it got are
    in the returned list."""
    requests: list = []

    def install(html: str) -> list:
        class _Opener:
            def open(self, req, timeout):
                requests.append(req)
                return _Response(html)

        monkeypatch.setattr(web, "_is_safe_public_url", lambda url: (True, ""))
        monkeypatch.setattr(web.urllib.request, "build_opener", lambda *handlers: _Opener())
        return requests

    return install


def _fetch(url: str, **extra) -> str:
    """The result as the model reads it, without its outside-content frame
    (tests/test_outside_content.py covers the frame)."""
    return unframe(web.exec_web_fetch({"url": url, **extra}, "", {}))


def _body(result: str) -> str:
    """The page text of a result: after the header and the note lines."""
    head, _, rest = result.partition("\n\n")
    notes, sep, text = rest.partition("\n\n")
    return text if sep and notes.startswith(("Text:", "The text", "No element")) else rest


def _page(paragraphs: int) -> str:
    return (
        "<html><head><title>Long</title></head><body>"
        + "".join(f'<p id="p{i}">Paragraph {i} ' + "x" * 90 + "</p>" for i in range(paragraphs))
        + "</body></html>"
    )


def _text_of(html: str) -> str:
    parser = _HTMLToText()
    parser.feed(html)
    return parser.get_text()


def test_following_each_named_offset_reads_the_whole_page_exactly(serve):
    html = _page(800)
    serve(html)
    full = _text_of(html)
    assert len(full) > 2 * PAGE_CHARS

    parts, offset, calls = [], None, 0
    while True:
        result = _fetch(
            "https://docs.example/long", **({} if offset is None else {"offset": offset})
        )
        calls += 1
        parts.append(_body(result))
        named = re.search(r"The next part starts at offset (\d+)", result)
        if named is None:
            assert "This is the end of the page." in result
            break
        offset = int(named.group(1))
    assert "".join(parts) == full
    assert calls == -(-len(full) // PAGE_CHARS)


def test_a_fragment_starts_the_text_at_its_element(serve):
    html = _page(800)
    serve(html)
    full = _text_of(html)

    result = _fetch("https://docs.example/long#p500")

    assert "The text starts at the element with the id 'p500'." in result
    assert _body(result).startswith("Paragraph 500 ")
    start = int(re.search(r"Text: characters (\d+) to", result).group(1))
    assert full[start:].startswith("Paragraph 500 ")


def _read_to_the_end(url: str) -> tuple[int, str]:
    """Fetch ``url``, then each next part by the offset the result names.
    Returns where the first part starts in the page text, and all the text."""
    first = _fetch(url)
    start = int(re.search(r"Text: characters (\d+) to", first).group(1))
    parts, result = [_body(first)], first
    while (named := re.search(r"The next part starts at offset (\d+)", result)) is not None:
        result = _fetch(url, offset=int(named.group(1)))
        parts.append(_body(result))
    assert "This is the end of the page." in result
    return start, "".join(parts)


def _inline_page(paragraphs: int, marked: int) -> str:
    """A long page with an id inside the sentence of one paragraph."""

    def _p(i: int) -> str:
        middle = '<span id="mid">the marked words</span>' if i == marked else "plain words"
        return f"<p>Paragraph {i} has {middle} and then " + "y" * 80 + ".</p>"

    return "<html><body>" + "".join(_p(i) for i in range(paragraphs)) + "</body></html>"


def test_the_parts_from_a_fragment_inside_a_sentence_join_to_the_exact_rest_of_the_page(serve):
    html = _inline_page(900, marked=200)
    serve(html)
    full = _text_of(html)

    start, read = _read_to_the_end("https://docs.example/long#mid")

    assert len(full) - start > 2 * PAGE_CHARS
    assert read.startswith("the marked words and then ")
    # The offsets of every part are positions in one text: the text of the
    # page as an offset read gives it. No character is lost or added.
    assert read == full[start:]
    assert _fetch("https://docs.example/long#mid", offset=start).endswith(
        full[start : start + PAGE_CHARS]
    )


@pytest.mark.parametrize(
    ("html", "anchor", "starts"),
    [
        (
            "<p>Intro words.   </p>\n\n<div><div><h2 id='s'>Setup</h2></div></div><p>Run it.</p>",
            "s",
            "## Setup",
        ),
        ("<ul><li>one</li><li id='s'>two</li></ul>", "s", "- two"),
        ("<p>See <a href='https://e.x/'>the docs <b id='s'>now</b></a> please.</p>", "s", "now"),
        ("<p>A line.   <br><em id='s'>   Next</em> line.</p>", "s", "Next line."),
        ("<h1 id='s'>Top</h1><p>Body.</p>", "s", "# Top"),
        ("<p>Body.</p><p id='s'></p>", "s", ""),
    ],
)
def test_the_fragment_position_is_a_position_in_the_plain_text(html, anchor, starts):
    plain = _text_of(html)
    parser = _HTMLToText(anchor=anchor)
    parser.feed(html)
    # Looking for the element changes no character of the text.
    assert parser.get_text() == plain
    assert plain[parser.anchor_at :].startswith(starts)
    assert plain[parser.anchor_at :] == plain[parser.anchor_at :].lstrip()


def test_a_contents_link_gives_the_fragment_that_reads_its_section(serve):
    # What the Explore agent is told to do: take the #fragment of a section
    # from a link in the contents of the page, and fetch the URL with it.
    html = (
        "<html><body><ul>"
        '<li><a href="#install">Install</a></li><li><a href="#usage">Use the tool</a></li>'
        "</ul>"
        + '<h2 id="install">Install</h2>'
        + "".join(f"<p>Install step {i}.</p>" for i in range(40))
        + '<h2 id="usage">Use the tool</h2><p>Run northwind-export.</p>'
        + "</body></html>"
    )
    serve(html)

    contents = _fetch("https://docs.example/guide")
    fragment = re.search(r"\[Use the tool\]\((#[^)]+)\)", contents).group(1)
    section = _fetch("https://docs.example/guide" + fragment)

    assert _body(section).startswith("## Use the tool\n\nRun northwind-export.")


def test_an_offset_wins_over_the_fragment(serve):
    html = _page(800)
    serve(html)
    result = _fetch("https://docs.example/long#p500", offset=0)
    assert _body(result) == _text_of(html)[:PAGE_CHARS]
    assert "id 'p500'" not in result


def test_a_fragment_that_names_no_element_starts_at_the_top(serve):
    html = _page(10)
    serve(html)
    result = _fetch("https://docs.example/short#missing")
    assert "No element on the page has the id 'missing', so the text starts at the top." in result
    assert _body(result) == _text_of(html)


def test_the_fragment_is_not_sent_to_the_server(serve):
    requests = serve(_page(10))
    _fetch("https://docs.example/short#p3")
    assert "#" not in requests[0].selector


def test_a_short_page_from_the_top_comes_whole_with_no_note(serve):
    html = _page(10)
    serve(html)
    result = _fetch("https://docs.example/short")
    assert (
        result
        == f"[Fetched https://docs.example/short]\nStatus: 200 OK\nTitle: Long\n\n{_text_of(html)}"
    )


def test_an_offset_past_the_end_says_so(serve):
    serve(_page(10))
    result = _fetch("https://docs.example/short", offset=10**6)
    assert "Offset 1000000 is past the end of the page text" in result


@pytest.mark.parametrize("offset", [-1, "5", True, 2.5])
def test_an_offset_that_is_not_a_whole_number_of_0_or_more_is_refused(serve, offset):
    serve(_page(10))
    assert _fetch("https://docs.example/short", offset=offset) == (
        "[error] offset must be a whole number of 0 or more"
    )


def test_html_past_the_read_limit_is_cut_and_the_result_says_so(serve, monkeypatch):
    monkeypatch.setattr(web, "MAX_HTML_BYTES", 2_000)
    serve(_page(100))
    result = _fetch("https://docs.example/long")
    assert "The page is longer than" in result
    assert "Paragraph 99 " not in result


def test_the_parser_finds_an_a_name_anchor_and_keeps_the_text_the_same():
    html = '<p>Intro text.</p><a name="setup"></a><h2>Setup</h2><p>Run it.</p>'
    plain = _text_of(html)
    parser = _HTMLToText(anchor="setup")
    parser.feed(html)
    text = parser.get_text()
    assert text[parser.anchor_at :].startswith("## Setup")
    assert text == plain

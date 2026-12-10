"""The HTML-to-text converter behind WebFetch promises readable markdown:
<a href> must come out as a balanced [text](href) link, never a stray "[".
A link to a section of the same page keeps its destination, which is the
fragment to fetch that section with. A javascript: href and a bare "#" go
nowhere, so they stay plain text."""

from server.executors.web import _HTMLToText


def convert(html: str) -> str:
    parser = _HTMLToText()
    parser.feed(html)
    return parser.get_text()


def test_link_becomes_markdown():
    out = convert('<p>See <a href="https://example.com/docs">the docs</a> for more.</p>')
    assert "[the docs](https://example.com/docs)" in out


def test_multiple_links_stay_balanced():
    out = convert(
        '<p><a href="https://a.example/">one</a> and <a href="https://b.example/">two</a></p>'
    )
    assert "[one](https://a.example/)" in out
    assert "[two](https://b.example/)" in out
    assert out.count("[") == out.count("]")


def test_a_same_page_link_keeps_its_destination():
    out = convert(
        '<ul><li><a href="#install">Install</a></li><li><a href="#usage">Use</a></li></ul>'
    )
    assert "[Install](#install)" in out
    assert "[Use](#usage)" in out


def test_javascript_and_bare_hash_hrefs_are_plain_text():
    out = convert('<a href="#">top</a> <a href="javascript:void(0)">click</a>')
    assert out == "top click"


def test_link_without_href_is_plain_text():
    out = convert("<a>bare</a>")
    assert out == "bare"


def test_unclosed_link_still_balances():
    out = convert('<p><a href="https://example.com/">dangling</p>')
    assert out.count("[") == out.count("]")
    assert "(https://example.com/)" in out


def test_nested_links_close_in_order():
    out = convert('<a href="https://outer.example/">out<a href="https://inner.example/">in</a></a>')
    assert "[in](https://inner.example/)" in out
    assert out.count("[") == out.count("]")


def test_svg_text_stays_out_after_a_nested_end_tag():
    out = convert('<p>before</p><svg><path d="M0"></path><text>icon label</text></svg><p>after</p>')
    assert "icon label" not in out
    assert "before" in out and "after" in out


def test_code_inside_pre_keeps_the_block_whitespace():
    out = convert("<pre><code>a = 1</code>\n    indented\n</pre>")
    assert "\n    indented" in out


def test_words_around_an_inline_element_keep_their_space():
    """Field case: the Python docs page read "Thecharsargument" and
    "Seeremovesuffix()for", because the space at the edge of each text run
    was dropped."""
    out = convert(
        "<p>The <code>chars</code> argument. See <a href='#x'>removesuffix()</a> for one.</p>"
    )
    assert out == "The chars argument. See [removesuffix()](#x) for one."


def test_whitespace_between_two_inline_elements_is_one_space():
    assert convert("<p><code>a</code> <em>b</em>\n   <b>c</b></p>") == "a b c"


def test_no_space_starts_a_line_a_heading_a_bullet_or_ends_a_link():
    out = convert(
        '<h2> Title </h2><ul><li> one </li></ul><p> See <a href="https://e.x/"> it </a></p>'
    )
    assert "## Title" in out
    assert "- one" in out
    assert out.endswith("See [it](https://e.x/)")
    assert not any(line.startswith(" ") for line in out.splitlines())
    assert "  " not in out


def test_a_space_at_the_end_of_link_text_goes_after_the_link():
    assert convert('<p><a href="https://e.x/">docs </a>here</p>') == "[docs](https://e.x/) here"

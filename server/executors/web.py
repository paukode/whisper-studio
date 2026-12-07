import logging
import re
import urllib.request
from html.parser import HTMLParser

from tavily import TavilyClient

from server.approval.markers import approval_request
from server.executors import register_executor
from server.infrastructure.config import get as config_value
from server.security import outside_content

log = logging.getLogger("whisper-studio")

# WebFetch returns a page's text in parts of this many characters. A longer
# page says where its next part starts, and the offset argument reads it.
PAGE_CHARS = 30_000
# The most HTML read from one response. A longer page is cut there, and the
# result says so.
MAX_HTML_BYTES = 2_000_000


def _cut_runs(pattern: str, keep: str, text: str, at: int | None) -> tuple[str, int | None]:
    """``text`` with each run that ``pattern`` matches cut to ``keep``, which
    is how the run starts, and where the position ``at`` of ``text`` is in the
    result. A position in the cut part of a run moves to the end of what the
    run keeps."""
    moved = at

    def _kept(run: re.Match) -> str:
        nonlocal moved
        if at is not None and run.start() < at:
            moved -= max(0, min(run.end(), at) - run.start() - len(keep))
        return keep

    return re.sub(pattern, _kept, text), moved


class _HTMLToText(HTMLParser):
    """Converts fetched HTML into readable markdown-ish text: headings become
    #-prefixed lines, list items get bullets, and <a href> becomes
    [text](href). A link to a section of the same page keeps its destination
    ([text](#id)): that id is the #fragment to fetch the section with. A
    javascript: link and a bare # are left as plain text.

    With ``anchor`` (the URL's #fragment), the first element whose id (or an
    <a> whose name) is that value is found: after get_text, ``anchor_at`` is
    the position in the text where that element starts, else None. The text
    is the same with and without ``anchor``, so that position and the offset
    of each part of the page are positions in one text."""

    def __init__(self, anchor: str | None = None):
        super().__init__()
        self._anchor = anchor
        self.anchor_at: int | None = None
        # How many parts the text had when the anchor's element opened.
        self._anchor_part: int | None = None
        self._parts = []
        # Depths, not flags: a nested end tag (</code> inside <pre>) must not
        # end the outer element early.
        self._skip = 0
        self._in_pre = 0
        self._block_tags = {
            "p",
            "div",
            "br",
            "h1",
            "h2",
            "h3",
            "h4",
            "h5",
            "h6",
            "li",
            "tr",
            "blockquote",
            "section",
            "article",
            "header",
            "footer",
        }
        self._heading_tags = {"h1", "h2", "h3", "h4", "h5", "h6"}
        self._skip_tags = {"script", "style", "noscript", "svg"}
        self._current_heading = None
        self._link_hrefs = []

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if self._anchor is not None and any(
            val == self._anchor and (name == "id" or (tag == "a" and name == "name"))
            for name, val in attrs
        ):
            self._anchor_part = len(self._parts)
            self._anchor = None
        if tag in self._skip_tags:
            self._skip += 1
        if tag == "pre" or tag == "code":
            self._in_pre += 1
        if tag in self._heading_tags:
            level = int(tag[1])
            self._current_heading = "#" * level + " "
            self._parts.append("\n\n")
        elif tag in self._block_tags:
            self._parts.append("\n")
        if tag == "li":
            self._parts.append("- ")
        if tag == "a":
            href = next((val for name, val in attrs if name == "href"), None)
            if href and href != "#" and not href.startswith("javascript:"):
                self._parts.append("[")
                self._link_hrefs.append(href)
        if tag == "img":
            alt = ""
            for name, val in attrs:
                if name == "alt" and val:
                    alt = val
            if alt:
                self._parts.append(f"[Image: {alt}]")

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in self._skip_tags:
            self._skip = max(0, self._skip - 1)
        if tag == "pre" or tag == "code":
            self._in_pre = max(0, self._in_pre - 1)
        if tag in self._heading_tags:
            self._current_heading = None
            self._parts.append("\n")
        if tag in self._block_tags:
            self._parts.append("\n")
        if tag == "a" and self._link_hrefs:
            # A space at the end of the link text goes after the link.
            space = bool(self._parts) and self._parts[-1].endswith(" ")
            if space:
                self._parts[-1] = self._parts[-1].rstrip(" ")
            self._parts.append(f"]({self._link_hrefs.pop()})" + (" " if space else ""))

    def handle_data(self, data):
        if self._skip:
            return
        if self._current_heading:
            self._parts.append(self._current_heading)
            self._current_heading = None
        if not self._in_pre:
            data = self._collapse(data)
        if data:
            self._parts.append(data)

    def _collapse(self, data: str) -> str:
        """``data`` with each run of whitespace made one space. A space at an
        edge stays, so that the words around an inline element (``<code>``,
        ``<a>``, ``<em>``) do not join, unless the text before already ends
        with a space, a new line, or the opening ``[`` of a link."""
        words = " ".join(data.split())
        if data[:1].isspace():
            last = self._parts[-1] if self._parts else ""
            if last and not last[-1].isspace() and last != "[":
                words = " " + words
        if words.strip() and data[-1:].isspace():
            words += " "
        return words

    def get_text(self):
        # Pages that never close an <a> would otherwise leave a dangling "[".
        while self._link_hrefs:
            self._parts.append(f"]({self._link_hrefs.pop()})")
        # The anchor is a position, never a character of the text: each step
        # below moves it with the characters the step takes out before it.
        at = None
        if self._anchor_part is not None:
            at = sum(len(part) for part in self._parts[: self._anchor_part])
        text, at = _cut_runs(r" +(?=\n)", "", "".join(self._parts), at)
        text, at = _cut_runs(r"\n{3,}", "\n\n", text, at)
        lead = len(text) - len(text.lstrip())
        text = text.strip()
        if at is not None:
            # The element starts at its first character that is not white space.
            first = re.compile(r"\S").search(text, min(max(at - lead, 0), len(text)))
            self.anchor_at = first.start() if first else len(text)
        return text


def _is_safe_public_url(url: str) -> tuple[bool, str]:
    """SSRF guard for WebFetch. The URL is model-controlled, so before
    fetching we require an http(s) scheme and confirm the host resolves only to
    public (global) IP addresses — blocking localhost, private RFC1918 ranges,
    link-local (incl. the cloud-metadata address 169.254.169.254), and other
    reserved space. Resolving here also defeats DNS names that point at
    internal IPs. Returns (ok, reason)."""
    import ipaddress
    import socket
    from urllib.parse import urlsplit

    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        return False, f"blocked URL scheme: {parts.scheme or '(none)'}"
    host = parts.hostname
    if not host:
        return False, "URL has no host"
    port = parts.port or (443 if parts.scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        return False, "could not resolve host"
    for info in infos:
        try:
            addr = ipaddress.ip_address(info[4][0])
        except ValueError:
            return False, "host resolved to an invalid address"
        # Allow-list, not a deny-list: anything not globally routable
        # (shared 100.64/10 space, IPv4-mapped loopback, ...) is refused.
        if not addr.is_global or addr.is_multicast:
            return False, "refusing to fetch a private or internal address"
    return True, ""


class _BlockedRedirect(Exception):
    """Raised when a 30x redirect points at an address the SSRF guard rejects.
    Carries the target url and the guard's reason so the caller can surface a
    clear error instead of silently following the redirect."""

    def __init__(self, reason: str, url: str):
        super().__init__(reason)
        self.reason = reason
        self.url = url


class _SSRFSafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """urllib follows HTTP 30x redirects automatically, and the initial
    ``_is_safe_public_url`` check only validates the first URL. Without per-hop
    re-validation a public URL could redirect to an internal address (loopback,
    RFC1918, or the cloud-metadata IP) and defeat the SSRF guard. This handler
    re-runs the guard on every redirect target and blocks unsafe hops. The
    inherited ``max_redirections`` cap (10) still applies."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        ok, reason = _is_safe_public_url(newurl)
        if not ok:
            raise _BlockedRedirect(reason, newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _agentcore_browser_enabled() -> bool:
    """True if an Amazon Bedrock AgentCore MCP server (browser tools) is enabled,
    so web search can fall back to browsing on the user's AWS account."""
    try:
        from server.mcp import mcp_manager

        servers = mcp_manager.load_config().get("servers", {})
        for conf in servers.values():
            if conf.get("enabled") and "agentcore" in " ".join(conf.get("args", [])).lower():
                return True
    except Exception:  # noqa: BLE001 — never let provider detection break a search
        pass
    return False


@register_executor("WebSearch", read_only=True, concurrent_safe=True)
def exec_web_search(tool_input, transcript, current_attachments):
    query = tool_input["query"]
    api_key = config_value("tavily_api_key", "")
    # Tier 1: Tavily, if a key is configured (fast, one-shot results).
    if api_key:
        try:
            client = TavilyClient(api_key=api_key)
            log.info("Tavily search: %s", query)
            results = client.search(query, max_results=5)
            log.info("Tavily results: %d", len(results.get("results", [])))
            parts = []
            for r in results.get("results", []):
                parts.append(f"Title: {r['title']}\nURL: {r['url']}\n{r['content']}")
            if not parts:
                return "No results found."
            # The results are outside content; the guidance below is the app's.
            return outside_content.frame(
                "\n\n".join(parts), f"web search: {query}", tool_input.get("__session_id__")
            )
        except Exception as e:
            log.error("Tavily search error: %s", e, exc_info=True)
            return f"Search error: {e}"
    # Tier 2: no Tavily key, but the AgentCore browser is enabled — drive it.
    if _agentcore_browser_enabled():
        log.info("WebSearch → AgentCore browser fallback: %s", query)
        return (
            "No Tavily key is set, but the Amazon Bedrock AgentCore browser is enabled. "
            "Answer this query by driving that browser: call start_browser_session, then "
            f'browser_navigate to a page that answers "{query}" (a specific authoritative '
            "site, or a search-results URL), read it with browser_evaluate "
            "(e.g. () => document.body.innerText) or browser_snapshot, then call "
            "stop_browser_session. Cite the page you used."
        )
    # Tier 3: nothing set up — guide the user to configure a provider.
    return (
        "Web search isn't set up. Add a Tavily API key in Settings → General, or add and "
        "enable an Amazon Bedrock AgentCore MCP server (browser tools) in Settings → MCP to "
        "search the web using your AWS account."
    )


def _page_part(text: str, offset: int | None, anchor: str, anchor_at: int | None) -> str:
    """The part of a page's text that one WebFetch call returns, after a line
    that says where it is in the page and where the next part starts. A short
    page read from the top comes whole, with no such line."""
    from server.tool_surface import mention

    start = offset if offset is not None else (anchor_at or 0)
    notes = []
    if anchor and offset is None:
        notes.append(
            f"The text starts at the element with the id '{anchor}'."
            if anchor_at is not None
            else f"No element on the page has the id '{anchor}', so the text starts at the top."
        )
    if start >= len(text) > 0:
        notes.append(f"Offset {start} is past the end of the page text ({len(text)} characters).")
        return "\n".join(notes)
    part = text[start : start + PAGE_CHARS]
    end = start + len(part)
    if start > 0 or end < len(text):
        notes.append(
            f"Text: characters {start} to {end} of {len(text)}. "
            + (
                f"The next part starts at offset {end}: call {mention('WebFetch')} again with "
                "that offset."
                if end < len(text)
                else "This is the end of the page."
            )
        )
    return "\n".join([*notes, "", part]) if notes else part


@register_executor("WebFetch", read_only=True, concurrent_safe=True)
def exec_web_fetch(tool_input, transcript, current_attachments):
    url = tool_input.get("url", "").strip()
    if not url:
        return "[error] No URL provided"
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    offset = tool_input.get("offset")
    if offset is not None and (
        isinstance(offset, bool) or not isinstance(offset, int) or offset < 0
    ):
        return "[error] offset must be a whole number of 0 or more"
    ok, reason = _is_safe_public_url(url)
    if not ok:
        log.warning("WebFetch blocked %s: %s", url, reason)
        return f"[error] {reason}"
    # After the chat read outside content, a URL that came from no person, no
    # search result and no fetched page waits for the permission mode: a URL
    # the model builds can carry data out (server/security/outside_content.py).
    session_id = tool_input.get("__session_id__") or ""
    if outside_content.needs_send_card(session_id, url):
        payload = {"action": "WebFetch", "url": url, "session_id": session_id}
        if offset is not None:
            payload["offset"] = offset
        return approval_request(payload)
    return fetch_page(url, offset, session_id)


def fetch_page(url: str, offset: int | None, session_id: str) -> str:
    """The text of ``url`` (from ``offset``, or from its #fragment), framed as
    outside content and recorded for ``session_id``."""
    import urllib.error
    from urllib.parse import unquote, urlsplit

    ok, reason = _is_safe_public_url(url)
    if not ok:
        log.warning("WebFetch blocked %s: %s", url, reason)
        return f"[error] {reason}"
    # Not sent to the server (urllib drops it): it names where the text starts.
    anchor = unquote(urlsplit(url).fragment)

    log.info("WebFetch: %s", url)
    try:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (compatible; WhisperStudio/1.0)",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            },
        )
        # Build an opener whose redirect handler re-validates every hop, so a
        # public URL that 30x-redirects to an internal address can't slip past
        # the SSRF guard that only saw the original URL.
        opener = urllib.request.build_opener(_SSRFSafeRedirectHandler())
        with opener.open(req, timeout=15) as resp:
            status = resp.status
            content_type = resp.headers.get("Content-Type", "")
            raw = resp.read(MAX_HTML_BYTES + 1)
            html_cut = len(raw) > MAX_HTML_BYTES
            raw = raw[:MAX_HTML_BYTES]

            charset = "utf-8"
            if "charset=" in content_type:
                charset = content_type.split("charset=")[-1].split(";")[0].strip()
            try:
                html = raw.decode(charset)
            except (UnicodeDecodeError, LookupError):
                html = raw.decode("utf-8", errors="replace")

            parser = _HTMLToText(anchor=anchor if anchor and offset is None else None)
            parser.feed(html)
            text = parser.get_text()

            title = ""
            m = re.search(r"<title[^>]*>(.*?)</title>", html, re.IGNORECASE | re.DOTALL)
            if m:
                title = m.group(1).strip()

            header = f"[Fetched {url}]\nStatus: {status} OK"
            if title:
                header += f"\nTitle: {title}"
            if html_cut:
                header += (
                    f"\nThe page is longer than {MAX_HTML_BYTES // 1_000_000} MB: its text "
                    "stops there."
                )
            page = header + "\n\n" + _page_part(text, offset, anchor, parser.anchor_at)
            return outside_content.frame(page, url, session_id)

    except _BlockedRedirect as e:
        log.warning("WebFetch blocked redirect to %s: %s", e.url, e.reason)
        return f"[error] blocked redirect to {e.reason}"
    # An error text can carry the server's words (a reason phrase, a
    # message), so it is outside content from the same source as the page.
    except urllib.error.HTTPError as e:
        log.warning("WebFetch HTTP error: %s %s", e.code, url)
        return outside_content.frame(
            f"[Fetched {url}]\nStatus: {e.code} {e.reason}\n\n"
            "[HTTP error: the page could not be retrieved]",
            url,
            session_id,
        )
    except urllib.error.URLError as e:
        log.warning("WebFetch URL error: %s %s", e.reason, url)
        return outside_content.frame(
            f"[Fetched {url}]\nStatus: Connection failed\nError: {e.reason}", url, session_id
        )
    except TimeoutError:
        return f"[Fetched {url}]\nStatus: Timeout\n\n[Request timed out after 15 seconds]"
    except Exception as e:
        log.error("WebFetch error: %s", e, exc_info=True)
        return outside_content.frame(f"[Fetched {url}]\nStatus: Error\n\n{e}", url, session_id)


def _fetch_summary(payload: dict) -> str:
    return (
        f"Fetch {payload.get('url') or '?'}. This chat read text from outside the app, and "
        "this URL is not in your messages, in a search result or in a fetched page. A URL "
        "can carry data out of the chat."
    )


async def _do_web_fetch(payload: dict):
    """The card's Yes: fetch the URL the card showed."""
    import asyncio

    from server.approval.spec import ApprovalOutcome, refuse_if_agent

    refusal = refuse_if_agent(payload, what="Fetching a URL that a person must approve")
    if refusal:
        return refusal
    offset = payload.get("offset")
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        offset = None
    output = await asyncio.to_thread(
        fetch_page, str(payload.get("url") or ""), offset, str(payload.get("session_id") or "")
    )
    return ApprovalOutcome(ok=True, output=output)


def register_web_fetch_approval() -> None:
    """The ApprovalSpec of a WebFetch that waits for the permission mode
    (outside_content.needs_send_card), called from
    server/approval/bootstrap.py's register_defaults()."""
    from server.approval.registry import register
    from server.approval.spec import ApprovalSpec

    register(
        "WebFetch",
        ApprovalSpec(
            category=outside_content.SEND_CATEGORY,
            preview="text",
            summary=_fetch_summary,
            executor=_do_web_fetch,
            risk_hint="medium",
            payload_fields=["url", "offset", "session_id"],
        ),
    )

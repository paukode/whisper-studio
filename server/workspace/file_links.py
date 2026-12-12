"""The chat link to a file the assistant just wrote.

The link is a markdown link whose fragment the chat UI intercepts:

    [<display path>](#wsfile=<url-quoted absolute path>&open=os)

The ``#wsfile=`` fragment survives HTML sanitization. ``quote`` percent-encodes
any literal ``&`` in the path, so the FIRST raw ``&`` in the fragment is the
path/params boundary. The ``&open=os`` marker tells the client to open the file
with the OS default app, the way a Finder double-click would: a just-created
deliverable is meant to be read or used outside the app.
"""

from __future__ import annotations

from urllib.parse import quote


def created_file_link(display_path: str, href_path: str) -> str:
    """Build the ``#wsfile`` link for a file the assistant just wrote."""
    return f"[{display_path}](#wsfile={quote(href_path)}&open=os)"

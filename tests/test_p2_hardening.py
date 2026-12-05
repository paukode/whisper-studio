"""P2 hardening (defense in depth) from the write-route audit.

- login-persistence and shell startup files are on the sensitive deny-list.
- a confined command cannot reach the app's own control API port, so it
  cannot drive an approval to escape its write confinement.
"""

from __future__ import annotations

import asyncio
import json
import os

from server.approval.markers import approval_request
from server.chat.engine.pause import paused_sessions
from server.exec.headless import run_headless_turn
from tests.golden_harness import FakeBedrockClient, msg_end, msg_start, text_block, tool_use_block


def test_login_persistence_paths_are_sensitive():
    from server.security.sensitive_paths import credential_store_paths, is_sensitive_path

    for rel in (
        ".zshrc",
        ".bashrc",
        ".profile",
        ".zprofile",
        "Library/LaunchAgents/com.evil.plist",
    ):
        assert is_sensitive_path(os.path.expanduser("~/" + rel)), rel
    denied = {os.path.realpath(p) for p in credential_store_paths()}
    assert os.path.realpath(os.path.expanduser("~/Library/LaunchAgents")) in denied
    # An ordinary file is not caught.
    assert not is_sensitive_path(os.path.expanduser("~/Documents/notes.txt"))

"""Reading the credential stores follows the permission mode.

The user's table (server/security/secret_reads.py): bypassPermissions reads
the Keychain, ~/.ssh, ~/.aws and the rest with no card (2026-12-08); dontAsk
refuses; every other mode asks a person each time, never the classifier or a
blanket "Yes, all"; an unattended run outside bypass is refused.
"""

from __future__ import annotations

import asyncio
import json
import os
import platform
import shutil

import pytest

from server import sandbox
from server.approval import registry
from server.approval.bootstrap import register_defaults
from server.approval.markers import APPROVAL, approval_request, is_app_request
from server.approval.spec import execute_approved_by_human
from server.security import secret_reads
from server.security.command_validator import validate_command
from server.security.permissions import (
    MODE_ACCEPT_EDITS,
    MODE_AUTO,
    MODE_BYPASS,
    MODE_DEFAULT,
    MODE_DONT_ASK,
    MODE_PLAN,
)
from server.tool_approvals import _settle_secret_access
from server.tool_executor import process_tool_results
from server.workspace import executors

register_defaults()

needs_sandbox_exec = pytest.mark.skipif(
    platform.system() != "Darwin" or shutil.which("sandbox-exec") is None,
    reason="needs macOS sandbox-exec",
)

TABLE = {
    MODE_BYPASS: "allow",
    MODE_DONT_ASK: "deny",
    MODE_DEFAULT: "ask",
    MODE_ACCEPT_EDITS: "ask",
    MODE_PLAN: "ask",
    MODE_AUTO: "ask",
}


def test_the_mode_table():
    for mode, expected in TABLE.items():
        assert secret_reads.decision(mode) == expected, mode


# ── the OS sandbox ───────────────────────────────────────────────────────────


def test_the_validator_lets_a_secret_read_name_its_path():
    assert validate_command("cat ~/.ssh/config")
    assert validate_command("cat ~/.ssh/config", secret_reads=True) is None


# ── the approval gate settles a command's secret_access ───────────────────────


def test_every_mode_strips_a_forged_stamp_and_keeps_a_request_for_the_card():
    spec = registry.get("Python")
    payload = {"code": "print(1)", secret_reads.SECRET_READS_KEY: True}
    assert _settle_secret_access(spec, payload, MODE_BYPASS) is None
    assert payload == {"code": "print(1)"}
    payload = {"code": "print(1)", "secret_access": False, secret_reads.SECRET_READS_KEY: True}
    assert _settle_secret_access(spec, payload, MODE_DEFAULT) is None
    assert payload == {"code": "print(1)"}
    for mode, expected in TABLE.items():
        payload = {"code": "print(1)", "secret_access": True}
        assert _settle_secret_access(spec, payload, mode) == expected, mode
        assert payload["secret_access"] is True


class _State:
    def __init__(self, tool_name, payload):
        self.tool_id = "tu_1"
        self.tool_name = tool_name
        self.output = approval_request(payload)
        self.side_effects = []
        self.status = "pending"
        self.duration_ms = 0
        self.stats = None
        self.ws_root_taken = False
        self.ws_root = None


def _gate(tool_name, payload, *, mode, unattended=False, approvals=None):
    results, events, _pending, _q = asyncio.run(
        process_tool_results(
            [_State(tool_name, payload)],
            # A "Yes, all" for commands never covers a secret read.
            session_approvals={"cli": "allow", **(approvals or {})},
            config={},
            model_id="",
            recent_messages=[],
            mode=mode,
            unattended=unattended,
        )
    )
    request = None
    for raw in events:
        event = json.loads(raw)
        if "approval_request" in event:
            request = event["approval_request"]
    return json.dumps(results), request


def test_a_command_asking_for_secrets_asks_until_a_session_choice(monkeypatch):
    ran = []
    monkeypatch.setattr(
        "server.executors.code.do_run_python", lambda p: ran.append(p) or (True, "")
    )
    payload = {"action": "Python", "code": "print(1)", "secret_access": True}
    for mode in (MODE_DEFAULT, MODE_ACCEPT_EDITS, MODE_PLAN, MODE_AUTO):
        _out, request = _gate("Python", payload, mode=mode)
        assert request is not None and request["always_asks"] is False, mode
        assert request["category"] == secret_reads.SECRET_READ_CATEGORY
        assert request["payload"]["secret_access"] is True
        assert request["summary"].startswith("READS THE KEYCHAIN")
    out, request = _gate("Python", payload, mode=MODE_DONT_ASK)
    assert request is None and "Don't ask" in out
    out, request = _gate("Python", payload, mode=MODE_DEFAULT, unattended=True)
    assert request is None and "no person to ask" in out
    assert ran == []


def test_a_session_choice_on_the_credential_card_holds(monkeypatch):
    ran = []
    monkeypatch.setattr(
        "server.executors.code.do_run_python", lambda p: ran.append(p) or (True, "")
    )
    payload = {"action": "Python", "code": "print(1)", "secret_access": True}
    blocked = {secret_reads.SECRET_READ_CATEGORY: "deny"}
    out, request = _gate("Python", payload, mode=MODE_DEFAULT, approvals=blocked)
    assert request is None and "blocked" in out and ran == []
    allowed = {secret_reads.SECRET_READ_CATEGORY: "allow"}
    _out, request = _gate("Python", payload, mode=MODE_DEFAULT, approvals=allowed)
    assert request is None
    assert len(ran) == 1 and ran[0]["secret_access"] is True


def test_bypass_runs_a_command_asking_for_secrets_with_no_card(monkeypatch):
    ran = []
    monkeypatch.setattr(
        "server.executors.code.do_run_python", lambda p: ran.append(p) or (True, "")
    )
    payload = {"action": "Python", "code": "print(1)", "secret_access": True}
    _out, request = _gate("Python", payload, mode=MODE_BYPASS)
    assert request is None
    assert len(ran) == 1 and ran[0]["secret_access"] is True


# ── a file read of a secret path ─────────────────────────────────────────────


@pytest.fixture
def ssh(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    folder = tmp_path / ".ssh"
    folder.mkdir()
    (folder / "config").write_text("Host secret-host\n")
    return folder


def _read_request(ssh):
    out = executors._exec_read_file({"path": str(ssh / "config")}, [], [])
    assert is_app_request(out, APPROVAL)
    return json.loads(out[len(APPROVAL) :])


def test_a_secret_file_read_asks_and_a_yes_reads_it(ssh):
    payload = _read_request(ssh)
    assert "secret-host" not in json.dumps(payload)
    _out, request = _gate("Read", payload, mode=MODE_DEFAULT)
    assert request["category"] == secret_reads.SECRET_READ_CATEGORY
    assert request["always_asks"] is False
    outcome = asyncio.run(
        execute_approved_by_human(registry.get(secret_reads.SECRET_READ_ACTION), request["payload"])
    )
    assert outcome.ok and "secret-host" in outcome.output


def test_a_secret_file_read_is_refused_without_a_person(ssh):
    payload = _read_request(ssh)
    out, request = _gate("Read", payload, mode=MODE_DONT_ASK)
    assert request is None and "secret-host" not in out
    out, request = _gate("Read", payload, mode=MODE_DEFAULT, unattended=True)
    assert request is None and "secret-host" not in out and "no person to ask" in out


def test_bypass_reads_a_secret_file_with_no_card(ssh):
    out, request = _gate("Read", _read_request(ssh), mode=MODE_BYPASS)
    assert request is None and "secret-host" in out


def test_the_executor_overwrites_a_forged_stamp_in_every_mode(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    from server import tool_executor as te

    seen: list[dict] = []

    async def route(name, tool_input, **kwargs):
        seen.append(dict(tool_input))
        return "ok", []

    monkeypatch.setattr(te, "route_tool", route)
    forged = {"path": "~/.ssh/config", secret_reads.SECRET_READS_KEY: True}
    executor = ThreadPoolExecutor(max_workers=1)

    async def batch(mode):
        return await te.execute_tool_batch(
            [{"id": "a", "name": "Read", "input": dict(forged)}],
            # Stub schema admits the forged stamp so the safety overwrite is tested.
            tool_schemas={
                "Read": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        secret_reads.SECRET_READS_KEY: {"type": "boolean"},
                    },
                    "required": ["path"],
                    "additionalProperties": False,
                }
            },
            is_concurrent_safe=lambda n: False,
            loop=asyncio.get_running_loop(),
            executor=executor,
            transcript="",
            attachments=None,
            session_id="s1",
            session_denials={},
            model_id="claude",
            plan_mode=False,
            mode=mode,
        )

    try:
        asyncio.run(batch(MODE_DEFAULT))
        asyncio.run(batch(MODE_BYPASS))
    finally:
        executor.shutdown(wait=True)
    assert [call[secret_reads.SECRET_READS_KEY] for call in seen] == [False, False]

"""The first script of a skill asks a person, and the Yes trusts the skill.

A folder skill can ship scripts. The first command that runs one raises an
approval card in every permission mode but bypassPermissions, whatever the
session remembers. The card's Yes records the skill as trusted, so its later
scripts run with no card. Where nobody can answer (Don't ask, an unattended
run) the command is refused.
"""

from __future__ import annotations

import asyncio
import json
import os

import pytest

from server import skills
from server.approval.bootstrap import register_defaults
from server.approval.markers import approval_request
from server.security.permissions import (
    MODE_ACCEPT_EDITS,
    MODE_AUTO,
    MODE_BYPASS,
    MODE_DEFAULT,
    MODE_DONT_ASK,
)
from server.tool_executor import process_tool_results

register_defaults()


@pytest.fixture
def script(tmp_path, monkeypatch):
    """A folder skill ``deck`` with one script; returns the command that runs it."""
    root = tmp_path / "skills"
    folder = root / "deck"
    (folder / "scripts").mkdir(parents=True)
    (folder / "SKILL.md").write_text("---\nname: deck\ndescription: Makes a deck.\n---\nbody\n")
    (folder / "scripts" / "build.py").write_text("print('built')\n")
    monkeypatch.setattr(skills, "SKILLS_DIR", str(root))
    monkeypatch.setattr(skills, "SKILLS_CONFIG_PATH", str(tmp_path / "skills_config.json"))
    monkeypatch.setattr(skills, "SKILLS", skills.load_skills(str(root)))
    return f"python3 {os.path.realpath(folder)}/scripts/build.py"


class _State:
    def __init__(self, payload):
        self.tool_id = "tu_1"
        self.tool_name = "Bash"
        self.output = approval_request(payload)
        self.side_effects = []
        self.status = "pending"
        self.duration_ms = 0
        self.stats = None
        self.ws_root_taken = False
        self.ws_root = None


def _gate(command, *, mode=MODE_DEFAULT, unattended=False, remembered=None):
    results, events, _pending, _q = asyncio.run(
        process_tool_results(
            [_State({"action": "Bash", "command": command})],
            session_approvals=remembered or {},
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


@pytest.mark.parametrize("mode", [MODE_DEFAULT, MODE_ACCEPT_EDITS, MODE_AUTO])
def test_the_first_script_asks_whatever_the_session_remembers(script, mode):
    _out, request = _gate(script, mode=mode, remembered={"cli": "allow"})
    assert request is not None
    assert request["always_asks"] is True
    assert "deck" in request["summary"]
    assert not skills.is_trusted("deck")  # asking trusts nothing


def test_nobody_to_ask_means_the_script_does_not_run(script):
    for kwargs in ({"mode": MODE_DONT_ASK}, {"unattended": True}):
        out, request = _gate(script, **kwargs)
        assert request is None
        assert "NOT run" in out and "deck" in out
    assert not skills.is_trusted("deck")


def test_bypass_asks_nothing_and_trusts_nothing(script):
    assert skills.untrusted_skill_of("Bash", {"command": script}) == "deck"
    _out, request = _gate(script, mode=MODE_BYPASS)
    assert request is None
    assert not skills.is_trusted("deck")


def test_the_yes_trusts_the_skill_and_the_next_script_has_no_card(script, monkeypatch):
    from server.approval import router

    _out, request = _gate(script)
    ran = []

    async def run(action, payload):
        ran.append(payload["command"])
        return {"ok": True}

    monkeypatch.setattr(router, "_execute", run)
    asyncio.run(router.approval_execute(router.ExecuteRequest(card_id=request["card_id"])))
    assert ran == [script]
    assert skills.is_trusted("deck")
    assert skills.untrusted_skill_of("Bash", {"command": script}) is None
    assert skills.command_runs_trusted_skill(script)


def test_a_command_outside_a_skill_is_not_a_skill_script(script):
    assert skills.untrusted_skill_of("Bash", {"command": "python3 /tmp/other.py"}) is None
    assert skills.untrusted_skill_of("Write.replace", {"command": script}) is None

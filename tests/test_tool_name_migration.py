"""Migration 027: stored tool names follow the one tool namespace."""

import importlib
import json
import sqlite3

from server import tool_surface
from server.chat.tool_pool import assemble_definitions
from server.tool_dispatch import resolved_call

m027 = importlib.import_module("server.migrations.027_one_tool_namespace")


# Tools the app had when migration 027 was written and has no more: git and
# gh run through Bash now (the CI watch went with them), Tasks is one
# whole-list call, memory is plain files, and Agent is the one way to start
# agents (no teams, no saved inline types). The folder index and its search
# tools are gone. A stored call of one stays in the transcript.
_REMOVED_SINCE = ("Git.", "GitHub.", "CI.", "Tasks.", "Memory.", "Team.")
_REMOVED_TOOLS = ("PromoteAgentType", "SemanticSearch", "GraphQuery")


def _still_a_tool(tool_id: str) -> bool:
    return not tool_id.startswith(_REMOVED_SINCE) and tool_id not in _REMOVED_TOOLS


def test_every_new_name_is_a_tool_of_the_app():
    ids = {t["name"] for t in assemble_definitions(ultracode=True)}
    assert {n for n in m027.RENAMED.values() if _still_a_tool(n)} <= ids
    assert not set(m027.RENAMED) & ids


def test_a_stored_call_reads_back_as_the_id_it_was_renamed_to():
    """A raw tool_use block gets the call a model makes now, so every reader
    of the conversation resolves it to the new id with the same input."""
    inputs = {
        "Skill.run": {"skill_name": "x", "input": "y"},
        "Visual.diagram": {"svg": "<svg/>"},
        "Visual.chart": {"spec": {}},
    }
    for old, new in m027.RENAMED.items():
        if new.startswith("Write."):
            continue  # which job runs depends on the file on disk
        if not _still_a_tool(new):
            continue
        given = inputs.get(new, {})
        block = {"type": "tool_use", "id": "t", "name": old, "input": dict(given)}
        assert m027.rename_in(block)
        assert "." not in block["name"]
        if tool_surface.is_steps(block["name"]):
            # A stored step from before the list form: it has no `actions`,
            # so it reads back as a call of the tool and is never run again.
            assert resolved_call(block)[0] == tool_surface.name_of(new)
            continue
        assert tool_surface.as_call(*resolved_call(block)) == (block["name"], block["input"])
        assert resolved_call(block)[0] == new


def test_a_dispatcher_call_names_the_new_tool():
    block = {
        "type": "tool_use",
        "name": "use_tool",
        "input": {"name": "cron_create", "arguments": {"name": "n"}},
    }
    m027.rename_in(block)
    assert block["name"] == "UseTool"
    assert resolved_call(block) == ("Cron.create", {"name": "n"})


def test_the_transcript_rows_of_a_session_get_the_ids(tmp_path):
    history = [
        {"role": "user", "content": "use ws_read_file please"},
        {
            "role": "assistant",
            "content": "done",
            "toolUse": [
                {"toolId": "t1", "toolName": "ws_read_file", "input": {"path": "a"}},
                {"toolId": "t2", "toolName": "cron_create", "input": {"name": "n"}},
                {"toolId": "t3", "toolName": "git_status", "input": {}},
                {"toolId": "t4", "toolName": "mcp__x__sleep", "input": {}},
            ],
            "skills": ["docx", "ws_read_file", "github", "cron_create"],
            "traces": [
                {"id": "t1", "name": "ws_read_file", "input": {"path": "a"}, "output": "x"},
            ],
        },
    ]
    conn = sqlite3.connect(tmp_path / "sessions.db")
    conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, chat_history TEXT)")
    conn.execute("INSERT INTO sessions VALUES ('s', ?)", (json.dumps(history),))
    m027._migrate_sessions(conn)
    rows = json.loads(conn.execute("SELECT chat_history FROM sessions").fetchone()[0])
    assert [t["toolName"] for t in rows[1]["toolUse"]] == [
        "Read",
        "Cron.create",
        "git_status",  # no tool has this name now: it stays as stored
        "mcp__x__sleep",
    ]
    # The input of a transcript row is the input of the job: no action is added.
    assert rows[1]["toolUse"][1]["input"] == {"name": "n"}
    assert rows[1]["traces"][0]["name"] == "Read"
    # The list of a row's tools and skills: a name that a skill of the user
    # may have stays.
    assert rows[1]["skills"] == ["docx", "Read", "github", "Cron.create"]
    # What the user wrote stays.
    assert rows[0]["content"] == "use ws_read_file please"


def test_an_agent_journal_is_rewritten_in_place(tmp_path):
    run = tmp_path / "agents" / "s1" / "a1"
    run.mkdir(parents=True)
    (run / "messages.json").write_text(
        json.dumps(
            [
                {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "t",
                            "name": "task_output",
                            "input": {"task_id": "9"},
                        }
                    ],
                }
            ]
        )
    )
    (run / "events.jsonl").write_text(
        json.dumps({"type": "tool", "tool_name": "ws_grep"}) + "\nnot json\n"
    )
    m027._migrate_journals(str(tmp_path))
    block = json.loads((run / "messages.json").read_text())[0]["content"][0]
    assert (block["name"], block["input"]) == ("Job", {"action": "output", "task_id": "9"})
    lines = (run / "events.jsonl").read_text().split("\n")
    assert json.loads(lines[0])["tool_name"] == "Grep" and lines[1] == "not json"


def test_a_hook_matcher_names_the_new_tools(tmp_path):
    assert m027.rename_matcher("ws_write_file|ws_edit_file") == "Write.replace|Edit"
    assert m027.rename_matcher("*") == "*"
    assert m027.rename_matcher("/^(ws_run_command|cron_create)$/") == "/^(Bash|Cron\\.create)$/"
    assert m027.rename_matcher("/^mcp__/") == "/^mcp__/"
    path = tmp_path / "hooks.json"
    path.write_text(
        json.dumps({"hooks": {"PreToolUse": [{"matcher": "ws_run_command", "command": "x"}]}})
    )
    m027._migrate_hooks(str(path))
    assert json.loads(path.read_text())["hooks"]["PreToolUse"][0] == {
        "matcher": "Bash",
        "command": "x",
    }


def test_an_agent_type_file_keeps_its_prompt(tmp_path):
    body = "Use ws_read_file to read, then sleep on it."
    text = (
        "---\nname: reader\ndescription: reads github issues\n"
        "tools:\n  - ws_read_file\n  - cron_list\n  - mcp__x__y\nread_only: true\n---\n" + body
    )
    (tmp_path / "reader.md").write_text(text)
    (tmp_path / "inline.md").write_text("---\ntools: ws_grep, github, sleep\n---\nbody")
    m027._migrate_agent_types(str(tmp_path))
    out = (tmp_path / "reader.md").read_text()
    assert "  - Read\n  - Cron.list\n  - mcp__x__y\n" in out
    assert "description: reads github issues" in out and out.endswith(body)
    assert (tmp_path / "inline.md").read_text() == "---\ntools: Grep, GitHub.run, Sleep\n---\nbody"

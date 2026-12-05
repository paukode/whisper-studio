"""Agent is the one way to start an agent, from a real chat turn.

Each test POSTs /api/chat and runs the app's own route, turn loop, tool gate,
Agent handler, agent runtime and task registry. Only the model is scripted:
the chat and every agent it starts have a script of their own, picked by the
[marker] in their first message, so one Bedrock client serves them all.
"""

from __future__ import annotations

import json
import uuid

import pytest

from server.security import permissions
from server.tasks import registry, shell
from tests.golden_harness import (
    FakeBedrockClient,
    msg_end,
    msg_start,
    run_chat_turn,
    text_block,
    tool_use_block,
)

BUILT_IN = ("general", "explore", "plan", "verify")


class _Models:
    """One Bedrock client for the chat and its agents. A script is a list of
    rounds, or a function of the request that returns the round, for a model
    that reads its tool results before it calls the next tool."""

    def __init__(self, **scripts):
        self.scripts = {k: list(v) if isinstance(v, list) else v for k, v in scripts.items()}
        self.requests: dict[str, list[dict]] = {k: [] for k in scripts}

    def invoke_model_with_response_stream(self, modelId, contentType, accept, body):
        request = json.loads(body)
        first = json.dumps(request["messages"][0])
        for marker, script in self.scripts.items():
            if f"[{marker}]" not in first:
                continue
            self.requests[marker].append(request)
            if callable(script):
                rounds = [script(request, len(self.requests[marker]))]
            else:
                if not script:
                    raise RuntimeError(f"no scripted round left for [{marker}]")
                rounds = [script.pop(0)]
            return FakeBedrockClient(rounds).invoke_model_with_response_stream(
                modelId, contentType, accept, body
            )
        raise RuntimeError(f"a model call no script names: {first[:300]}")

    def invoke_model(self, *a, **kw):  # compaction is not part of these turns
        raise AssertionError("no summary call expected")


def _text(text: str) -> list[dict]:
    return [msg_start(), *text_block(text), *msg_end()]


def _agent_calls(*inputs: dict) -> list[dict]:
    blocks = []
    for i, args in enumerate(inputs):
        blocks += tool_use_block(f"a{i}", "Agent", args, index=i)
    return [msg_start(), *blocks, *msg_end("tool_use")]


def _brief(marker: str, **extra) -> dict:
    return {"task": f"Look at the README [{marker}]", "report": "One line on what it says", **extra}


def _tool_results(request: dict) -> list[str]:
    """The tool_result texts of the last user message, in call order."""
    out = []
    for block in request["messages"][-1]["content"]:
        if isinstance(block, dict) and block.get("type") == "tool_result":
            c = block["content"]
            out.append(c if isinstance(c, str) else "".join(x.get("text", "") for x in c))
    return out


def _system(request: dict) -> str:
    system = request.get("system") or ""
    return system if isinstance(system, str) else json.dumps(system)


def _tools(request: dict) -> set[str]:
    return {t["name"] for t in request.get("tools", []) if not t.get("defer_loading")}


@pytest.fixture
def app_dirs(tmp_path, monkeypatch):
    """A connected project folder, an empty user agents folder, and the task
    registry on disk in tmp."""
    project = tmp_path / "project"
    project.mkdir()
    (project / "README.md").write_text("# Northwind Bank exporter\n")
    user_agents = tmp_path / "user-agents"
    user_agents.mkdir()
    for target in (
        "server.workspace.get_workspace_path",
        "server.workspace.state.get_workspace_path",
        "server.workspace.executors.get_workspace_path",
    ):
        monkeypatch.setattr(target, lambda: str(project))
    monkeypatch.setattr("server.agents.custom_config._user_agents_dir", lambda: str(user_agents))
    monkeypatch.setattr(registry, "STORAGE_DIR", str(tmp_path))
    monkeypatch.setattr(registry, "DB_PATH", str(tmp_path / "tasks.db"))
    monkeypatch.setattr(shell, "OUTPUT_DIR", str(tmp_path / "background_output"))
    monkeypatch.setattr(permissions, "PERMISSIONS_PATH", str(tmp_path / "perm" / "p.json"))
    monkeypatch.setattr("server.costs.budget.check_budget", lambda session_id: None)
    from server.approval.bootstrap import register_defaults

    register_defaults()
    return project


def _turn(monkeypatch, models: _Models) -> str:
    session_id = f"launch-{uuid.uuid4().hex[:8]}"
    run_chat_turn(
        monkeypatch,
        models,
        {"question": "Find out what this project is [chat]", "session_id": session_id},
    )
    return session_id


def test_each_built_in_type_launches_from_one_reply(monkeypatch, app_dirs):
    models = _Models(
        chat=[
            _agent_calls(*(_brief(t, agent_type=t) for t in BUILT_IN)),
            _text("All four agents reported."),
        ],
        **{t: [_text(f"The README names the Northwind Bank exporter ({t}).")] for t in BUILT_IN},
    )

    _turn(monkeypatch, models)

    results = [json.loads(r) for r in _tool_results(models.requests["chat"][-1])]
    assert [r["agent_type"] for r in results] == list(BUILT_IN)
    for kind, result in zip(BUILT_IN, results, strict=True):
        assert result["status"] == "completed", result
        assert f"exporter ({kind})" in result["output"]
        assert len(models.requests[kind]) == 1, kind
    # Each agent ran as its type: its own instructions and its own tools.
    assert "exploration agent" in _system(models.requests["explore"][0])
    assert "planning agent" in _system(models.requests["plan"][0])
    assert "VERDICT: PASS" in _system(models.requests["verify"][0])
    for read_only in ("explore", "plan"):
        assert "Write" not in _tools(models.requests[read_only][0]), read_only
    assert "Write" in _tools(models.requests["general"][0])
    # One model for the whole tree: the agents ran on the chat's model.
    assert "model" not in results[0]


def test_an_unknown_type_is_refused_and_an_agent_file_adds_it(monkeypatch, app_dirs):
    refused = _Models(
        chat=[_agent_calls(_brief("reviewer", agent_type="reviewer")), _text("No such type.")],
        reviewer=[],
    )
    _turn(monkeypatch, refused)

    [result] = _tool_results(refused.requests["chat"][-1])
    assert result.startswith("Error: no agent type is named 'reviewer'"), result
    assert "general, explore, plan, verify" in result
    assert refused.requests["reviewer"] == [], "no agent started"

    agents_dir = app_dirs / ".whisper" / "agents"
    agents_dir.mkdir(parents=True)
    (agents_dir / "reviewer.md").write_text(
        "---\n"
        "description: Reviews a change for Priya Shah's team\n"
        "tools: Read, Grep\n"
        "---\n"
        "You review code. Quote the line you judge.\n"
    )
    added = _Models(
        chat=[_agent_calls(_brief("reviewer", agent_type="reviewer")), _text("Reviewed.")],
        reviewer=[_text("README line 1 names the exporter.")],
    )
    _turn(monkeypatch, added)

    result = json.loads(_tool_results(added.requests["chat"][-1])[0])
    assert result["agent_type"] == "reviewer" and result["status"] == "completed"
    child = added.requests["reviewer"][0]
    assert "Quote the line you judge" in _system(child)
    assert _tools(child) <= {"Read", "Grep"}


def test_two_background_agents_from_one_reply_both_report(monkeypatch, app_dirs):
    def chat(request: dict, n: int) -> list[dict]:
        if n == 1:
            return _agent_calls(
                _brief("scout-a", background=True, name="readme scout"),
                _brief("scout-b", background=True, name="license scout"),
            )
        if n == 2:
            # The model reads the two task ids and waits for both.
            ids = [json.loads(r)["task_id"] for r in _tool_results(request)]
            return [
                msg_start(),
                *tool_use_block("w", "Job", {"action": "wait", "task_ids": ids}),
                *msg_end("tool_use"),
            ]
        return _text("Both scouts reported.")

    models = _Models(
        chat=chat,
        **{"scout-a": [_text("README: Northwind Bank exporter.")]},
        **{"scout-b": [_text("No LICENSE file in the project.")]},
    )

    session_id = _turn(monkeypatch, models)

    started = [json.loads(r) for r in _tool_results(models.requests["chat"][1])]
    assert [s["background"] for s in started] == [True, True]
    assert [s["name"] for s in started] == ["readme scout", "license scout"]
    waited = _tool_results(models.requests["chat"][2])[0]
    assert "README: Northwind Bank exporter." in waited
    assert "No LICENSE file in the project." in waited
    rows = {r["task_id"]: r for r in registry.list_tasks(session_id=session_id, kind="agent")}
    for s in started:
        assert rows[s["task_id"]]["status"] == "completed", rows[s["task_id"]]
        assert rows[s["task_id"]]["meta"]["agent_name"] == s["name"]
    # Both ran at the same time as separate agents, each on its own brief.
    assert len(models.requests["scout-a"]) == 1 and len(models.requests["scout-b"]) == 1

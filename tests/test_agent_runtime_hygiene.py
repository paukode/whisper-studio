"""The in-memory agent registry prunes finished agents: cleanup_completed()
removes completed agents older than its age threshold and keeps recent and
still-running ones. Every run prunes, at any nesting depth, and the report of
a run is read from the task registry, not from the live registry."""

import asyncio
import time

import pytest

from server.agents.registry import AgentRegistry, agent_registry
from server.tasks import registry, shell
from tests.golden_harness import FakeBedrockClient, msg_end, msg_start, text_block


def test_cleanup_completed_prunes_old_keeps_recent_and_active():
    reg = AgentRegistry()

    # Stale completed agent (finished well beyond the default 1h threshold).
    reg.register("old", "general", "old task", session_id="s1")
    reg.update_status("old", "completed")
    reg.get("old").completed_at = time.time() - 7200  # 2 hours ago

    # Still-running agent — never pruned regardless of age.
    reg.register("active", "general", "running task", session_id="s1")

    # Recently completed agent — kept until it ages past the threshold.
    reg.register("recent", "general", "recent task", session_id="s1")
    reg.update_status("recent", "completed")

    removed = reg.cleanup_completed()  # default max_age_seconds=3600

    assert removed == 1
    assert reg.get("old") is None
    assert reg.get("active") is not None
    assert reg.get("recent") is not None


def test_cleanup_completed_respects_custom_threshold():
    reg = AgentRegistry()

    reg.register("done", "general", "task", session_id="s1")
    reg.update_status("done", "completed")
    reg.get("done").completed_at = time.time() - 120  # 2 minutes ago

    # 5-minute threshold: nothing pruned yet.
    assert reg.cleanup_completed(max_age_seconds=300) == 0
    assert reg.get("done") is not None

    # 1-minute threshold: now it is stale.
    assert reg.cleanup_completed(max_age_seconds=60) == 1
    assert reg.get("done") is None


def test_cleanup_completed_never_prunes_running_agents():
    reg = AgentRegistry()

    reg.register("runner", "general", "long task", session_id="s1")
    # Backdate creation far into the past; running agents have no completed_at
    # and must survive any sweep.
    reg.get("runner").created_at = time.time() - 100000

    assert reg.cleanup_completed(max_age_seconds=1) == 0
    assert reg.get("runner") is not None


@pytest.mark.parametrize("depth", [0, 1, 2])
def test_a_run_at_any_depth_prunes_old_entries_and_keeps_its_report_readable(
    monkeypatch, tmp_path, depth
):
    from server.agents.runtime import run_agent
    from server.tasks.tools import execute_background_task_tool

    monkeypatch.setenv("WHISPER_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(registry, "STORAGE_DIR", str(tmp_path))
    monkeypatch.setattr(registry, "DB_PATH", str(tmp_path / "sessions.db"))
    monkeypatch.setattr(shell, "OUTPUT_DIR", str(tmp_path / "background_output"))
    monkeypatch.setattr("server.costs.budget.check_budget", lambda session_id: None)
    monkeypatch.setattr("server.workspace.get_workspace_path", lambda: None)
    reply = [msg_start(), *text_block("FINDINGS: the ledger has 4 rows."), *msg_end()]
    monkeypatch.setattr(
        "server.chat.engine.anthropic._get_bedrock_client", lambda: FakeBedrockClient([reply])
    )
    agent_registry.register("stale-agent", "general", "an old task", session_id="hygiene")
    agent_registry.update_status("stale-agent", "completed")
    agent_registry.get("stale-agent").completed_at = time.time() - 7200

    result = asyncio.run(
        run_agent("count the rows", session_id="hygiene", model_id_override="m", depth=depth)
    )

    assert result.status == "completed"
    assert agent_registry.get("stale-agent") is None, "the old entry stayed"
    # The run that just ended stays: a message to it resumes it.
    assert agent_registry.get(result.agent_id).status == "completed"
    output = execute_background_task_tool("Job.output", {"task_id": result.agent_id}, "hygiene")
    status = execute_background_task_tool("Job.status", {"task_id": result.agent_id}, "hygiene")
    assert "the ledger has 4 rows" in status
    assert result.agent_id in output and "completed" in output


def test_the_live_registry_keeps_no_listing_and_no_copy_of_a_report():
    reg = AgentRegistry()
    info = reg.register("a1", "general", "task", session_id="s1")
    reg.update_status("a1", "completed")

    assert not hasattr(reg, "list_all")
    assert not hasattr(info, "result")

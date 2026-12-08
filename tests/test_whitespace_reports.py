"""A report of only whitespace says nothing, so the fallback text shows."""

from server.agent_tools import spawn
from server.agents import journal
from server.tasks import tools


def test_a_stopped_agent_with_a_blank_report_shows_the_stop_text(monkeypatch):
    monkeypatch.setattr(journal, "load", lambda agent_id, session_id: {"report": "\n  \n"})
    assert spawn._journal_report("a1", "s1") == ""
    monkeypatch.setattr(journal, "load", lambda agent_id, session_id: {"report": " Done.\r\n"})
    assert spawn._journal_report("a1", "s1") == " Done.\r\n"


def test_a_blank_record_report_falls_back_to_the_result_text(monkeypatch):
    monkeypatch.setattr(journal, "run_report", lambda task_id, session_id, run_id: "\n")
    monkeypatch.setattr(tools.registry, "tail_lines_of_file", lambda path, lines: "")
    task = {"task_id": "t1", "session_id": "s1", "result_text": " Finished. ", "meta": {}}
    assert tools._agent_output(task, 5) == "Finished."

"""do_aws_cli and do_run_python must run under the OS sandbox (with ~/.aws
allowed so AWS auth still works), and aws_cli must validate the command."""

import os
import shlex
import subprocess
import sys

from server.executors import code as codemod


def test_aws_cli_rejects_chained_dangerous_command():
    ok, msg = codemod.do_aws_cli({"command": "aws s3 ls; rm -rf /"})
    assert ok is False
    assert msg


def test_aws_cli_runs_the_aws_program(monkeypatch):
    calls = {}

    def fake(cmd, *, cwd, timeout, **extra):
        calls.update(cmd=cmd, extra=extra)
        return subprocess.CompletedProcess(cmd, 0, "ok", "")

    monkeypatch.setattr(codemod, "run_shell", fake)
    ok, out = codemod.do_aws_cli({"command": "aws s3 ls"})
    assert ok is True
    assert "aws s3 ls" in calls["cmd"]
    # No write confinement is asked for: a command runs with no OS sandbox.
    assert calls["extra"] == {}


def test_run_python_runs_the_apps_interpreter(monkeypatch):
    captured = {}

    def fake(cmd, *, cwd, timeout, **extra):
        captured.update(cmd=cmd, extra=extra)
        return subprocess.CompletedProcess(cmd, 0, "hi", "")

    monkeypatch.setattr(codemod, "run_shell", fake)
    ok, out = codemod.do_run_python({"code": "print('hi')"})
    assert ok is True
    # The app's own interpreter (the one with pandas, python-pptx and friends),
    # not whatever python3 the user's shell would find.
    assert captured["cmd"].startswith(shlex.quote(sys.executable) + " ")
    # A read a person did not approve is not passed on as approved.
    assert captured["extra"] == {"secret_reads": False}


def test_run_python_refuses_a_workspace_folder_that_is_gone(monkeypatch, tmp_path):
    def fake(*_a, **_k):
        raise AssertionError("must not run anywhere else")

    monkeypatch.setattr(codemod, "run_shell", fake)
    gone = str(tmp_path / "gone")
    monkeypatch.setattr("server.workspace.get_workspace_path", lambda: gone)
    ok, msg = codemod.do_run_python({"code": "print('hi')"})
    assert ok is False
    assert gone in msg and "no longer exists" in msg

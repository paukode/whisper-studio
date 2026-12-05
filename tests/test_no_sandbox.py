"""Commands run with no OS sandbox, except in a read-only scope.

The user's rule (2026-12-02, server/sandbox.py): every permission mode and
every kind of run starts a command as plain ``/bin/sh -c``. Only a read-only
scope (plan mode, a read-only agent) keeps a sandbox-exec profile, and that
scope fails closed when sandbox-exec cannot be used.
"""

import platform
import shutil
import subprocess

import pytest

from server import sandbox
from server.agents.tool_access import read_only_scope

needs_sandbox_exec = pytest.mark.skipif(
    platform.system() != "Darwin" or shutil.which("sandbox-exec") is None,
    reason="needs macOS sandbox-exec",
)


@pytest.fixture
def read_only():
    token = read_only_scope.set(True)
    yield
    read_only_scope.reset(token)


@pytest.fixture
def no_sandbox_exec(monkeypatch):
    monkeypatch.setattr(sandbox, "_is_sandbox_exec_available", lambda: False)


def test_a_normal_run_needs_no_sandbox_exec_and_writes_where_it_is_told(no_sandbox_exec, tmp_path):
    target = tmp_path / "out.txt"
    result = sandbox.run_shell(f"echo hi > {target}", cwd=str(tmp_path))
    assert result.returncode == 0
    assert result.args[0] == "/bin/sh"
    assert target.read_text() == "hi\n"


def test_a_normal_background_shell_and_pty_have_no_profile(no_sandbox_exec, tmp_path):
    with open(tmp_path / "log", "w") as out:
        proc, profile = sandbox.popen_shell("true", cwd=str(tmp_path), stdout_file=out)
        proc.wait()
    assert profile is None
    argv, profile = sandbox.wrap_pty_shell(["/bin/bash", "--norc"])
    assert argv == ["/bin/bash", "--norc"] and profile is None


def test_a_read_only_scope_fails_closed_without_sandbox_exec(read_only, no_sandbox_exec, tmp_path):
    with pytest.raises(sandbox.SandboxUnavailableError):
        sandbox.run_shell("true", cwd=str(tmp_path))
    with open(tmp_path / "log", "w") as out, pytest.raises(sandbox.SandboxUnavailableError):
        sandbox.popen_shell("true", cwd=str(tmp_path), stdout_file=out)
    with pytest.raises(sandbox.SandboxUnavailableError):
        sandbox.wrap_pty_shell(["/bin/bash"])


@needs_sandbox_exec
def test_a_read_only_scope_refuses_a_write_for_real(read_only, tmp_path):
    target = tmp_path / "out.txt"
    result = sandbox.run_shell(f"echo hi > {target}", cwd=str(tmp_path))
    assert result.returncode != 0
    assert not target.exists()
    assert sandbox.classify_denial(result.stderr) == sandbox.READ_ONLY_DENIAL_HINT


@needs_sandbox_exec
def test_a_read_only_scope_still_reads(read_only, tmp_path):
    (tmp_path / "in.txt").write_text("content")
    result = sandbox.run_shell("cat in.txt", cwd=str(tmp_path))
    assert result.stdout == "content"


def test_the_read_only_profile_hides_the_credential_stores_unless_approved():
    hidden = sandbox._read_only_profile()
    approved = sandbox._read_only_profile(secret_reads=True)
    assert "(deny file-write*)" in hidden and "(deny file-write*)" in approved
    assert "file-read*" not in approved
    # The deny rules exist only for stores present on this machine.
    assert hidden.count("file-read*") >= approved.count("file-read*")


def test_a_failure_outside_a_read_only_scope_gets_no_hint():
    assert sandbox.classify_denial("sh: x: Operation not permitted") is None


def test_no_command_gets_the_apps_github_tokens(monkeypatch, tmp_path):
    monkeypatch.setenv("GH_TOKEN", "t")
    monkeypatch.setenv("KEEP_ME", "1")
    result = sandbox.run_shell('echo "[$GH_TOKEN][$KEEP_ME]"', cwd=str(tmp_path))
    assert result.stdout.strip() == "[][1]"


def test_a_timeout_kills_the_command(tmp_path):
    with pytest.raises(subprocess.TimeoutExpired):
        sandbox.run_shell("sleep 5", cwd=str(tmp_path), timeout=1)

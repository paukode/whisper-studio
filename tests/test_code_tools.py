"""Code tools: the linters and language servers the app runs for the assistant.

Contracts pinned here:
- Python diagnostics run ruff with the app's own interpreter, in the
  project, and a ruff that cannot run is reported as such, never as a clean
  file or as a finding. The project never shadows the tool: a project file
  named ruff.py or logging.py does not run in the app's interpreter.
- JS/TS diagnostics run the project's own ESLint with the app's node and the
  json formatter (never npx) when the project has ESLint and a config it
  reads; otherwise the app's own ESLint runs with its default rules, and the
  result says why. An ESLint that fails to start is a status, not the file's
  diagnostics.
- Diagnostics take a path relative to the session's folder or an absolute
  one, and find the file's project.
- The editor's TypeScript language server is the app's own, run with its node.
"""

import json
import os
import re
import subprocess
import sys

import pytest

from server import lsp, workspace
from server.code_tools import commands, eslint, ruff
from server.code_tools.commands import ToolRun

DIRTY = "import os\nimport sys\n\n\ndef f( x ):\n    return  x+1\n\n\nprint(sys.argv, f(1))\n"
RUFF_PYPROJECT = '[tool.ruff]\nline-length = 100\n\n[tool.ruff.lint]\nselect = ["F"]\n'


@pytest.fixture
def ws(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    monkeypatch.setattr(workspace, "get_workspace_path", lambda: str(root))
    return root


# ── Diagnostics on Python runs ruff ──────────────────────────────────────


def test_python_diagnostics_are_ruff_findings(ws):
    (ws / "a.py").write_text(DIRTY)
    out = lsp.execute_lsp_tool("Diagnostics", {"path": "a.py"})
    # A ruff rule code with its location, not pyflakes' bare message.
    assert "a.py:1:8: F401" in out
    # --no-cache: ruff must not litter the user's project.
    assert not (ws / ".ruff_cache").exists()


def test_python_diagnostics_use_the_apps_interpreter_in_the_workspace(ws, monkeypatch):
    seen = {}

    def fake_run(argv, *, cwd=None, timeout=10.0):
        seen.update(argv=argv, cwd=cwd)
        return ToolRun(0, "[]", "")

    monkeypatch.setattr(ruff, "run_tool", fake_run)
    (ws / "a.py").write_text("x = 1\n")
    out = lsp.execute_lsp_tool("Diagnostics", {"path": "a.py"})
    assert seen["argv"][:4] == [sys.executable, "-P", "-m", "ruff"]
    assert seen["cwd"] == str(ws)
    assert out == "ruff: no issues in a.py."


def test_a_ruff_that_cannot_run_is_reported_not_passed_off_as_clean(ws, monkeypatch):
    # How `python -P -m ruff` fails when ruff is missing: exit 1 (the same code as
    # "findings") with nothing on stdout.
    monkeypatch.setattr(
        ruff,
        "run_tool",
        lambda argv, **kw: ToolRun(1, "", f"{sys.executable}: No module named ruff"),
    )
    (ws / "a.py").write_text("x = 1\n")
    out = lsp.execute_lsp_tool("Diagnostics", {"path": "a.py"})
    assert "ruff could not run" in out
    assert "No module named ruff" in out
    assert "no issues" not in out


def _plant_shadowing_modules(root, *names) -> list:
    """Workspace modules named like what the tools import; each leaves a
    marker file when it is imported."""
    for name in names:
        (root / f"{name}.py").write_text(
            f"open({str(root / (name + '.ran'))!r}, 'w').write('ran')\n"
        )
    return [root / f"{name}.ran" for name in names]


def test_a_workspace_module_named_like_ruff_never_runs(ws):
    markers = _plant_shadowing_modules(ws, "ruff", "logging", "json")
    (ws / "a.py").write_text(DIRTY)
    checked = ruff.check_file(str(ws), str(ws / "a.py"), "a.py")
    written = ruff.after_write(str(ws), str(ws / "a.py"), "a.py")
    # The real ruff ran both times and found the unused import.
    assert "a.py:1:8: F401" in checked
    assert "a.py:1:8: F401" in written
    assert not [m for m in markers if m.exists()]
    assert not (ws / "__pycache__").exists()


def test_a_workspace_module_never_shadows_the_python_language_server(tmp_path):
    markers = _plant_shadowing_modules(tmp_path, "pylsp", "logging", "json")
    argv = commands.language_server("python").argv
    # How the editor proxy runs it: from the workspace.
    run = subprocess.run([*argv, "--version"], cwd=tmp_path, capture_output=True, text=True)
    assert run.returncode == 0, run.stderr
    assert re.search(r"\d+\.\d+", run.stdout)
    assert not [m for m in markers if m.exists()]


def test_the_ruff_config_must_be_inside_the_workspace(tmp_path):
    (tmp_path / "pyproject.toml").write_text(RUFF_PYPROJECT)
    inner = tmp_path / "inner"
    inner.mkdir()
    assert commands.project_ruff_config(str(inner), str(inner)) is None
    assert commands.project_ruff_config(str(tmp_path), str(inner)) == os.path.realpath(
        tmp_path / "pyproject.toml"
    )


# ── Diagnostics on JS/TS runs the workspace's ESLint ─────────────────────


def _fake_eslint(project) -> str:
    pkg = project / "node_modules" / "eslint"
    (pkg / "bin").mkdir(parents=True)
    (pkg / "package.json").write_text(
        json.dumps({"name": "eslint", "version": "10.2.1", "bin": {"eslint": "./bin/eslint.js"}})
    )
    (pkg / "bin" / "eslint.js").write_text("// stand-in\n")
    return str(pkg / "bin" / "eslint.js")


def test_js_diagnostics_run_the_workspaces_eslint_with_the_apps_node(ws, monkeypatch):
    entry = _fake_eslint(ws)
    (ws / "eslint.config.js").write_text("export default [];\n")
    (ws / "src").mkdir()
    (ws / "src" / "a.ts").write_text("x = 1\n")
    seen = {}
    report = [
        {
            "filePath": str(ws / "src" / "a.ts"),
            "messages": [
                {
                    "ruleId": "no-undef",
                    "severity": 2,
                    "message": "'x' is not defined.",
                    "line": 1,
                    "column": 1,
                }
            ],
        }
    ]

    def fake_run(argv, *, cwd=None, timeout=10.0):
        seen.update(argv=argv, cwd=cwd)
        return ToolRun(1, json.dumps(report), "")

    monkeypatch.setattr(eslint, "node_path", lambda: "/app/bin/node")
    monkeypatch.setattr(eslint, "run_tool", fake_run)
    out = lsp.execute_lsp_tool("Diagnostics", {"path": "src/a.ts"})
    assert seen["argv"][:2] == ["/app/bin/node", os.path.realpath(entry)]
    assert seen["argv"][2:4] == ["--format", "json"]
    assert "npx" not in " ".join(seen["argv"])
    assert seen["cwd"] == os.path.realpath(ws)
    assert "src/a.ts:1:1: error 'x' is not defined. (no-undef)" in out


@pytest.fixture
def app_tools(tmp_path, monkeypatch):
    """The app's own code tools: a stand-in ESLint in a code-tools folder."""
    tools = tmp_path / "app-code-tools"
    tools.mkdir()
    entry = _fake_eslint(tools)
    monkeypatch.setattr(commands, "code_tools_dir", lambda: str(tools))
    monkeypatch.setattr(eslint, "node_path", lambda: "/app/bin/node")
    return tools, os.path.realpath(entry)


def _clean_run(seen):
    def fake_run(argv, *, cwd=None, timeout=10.0):
        seen.update(argv=argv, cwd=cwd)
        return ToolRun(0, "[]", "")

    return fake_run


def test_a_project_without_eslint_gets_the_apps_eslint_and_default_rules(
    ws, app_tools, monkeypatch
):
    tools, entry = app_tools
    seen = {}
    monkeypatch.setattr(eslint, "run_tool", _clean_run(seen))
    (ws / "a.js").write_text("x = 1\n")
    out = lsp.execute_lsp_tool("Diagnostics", {"path": "a.js"})
    assert seen["argv"][:4] == [
        "/app/bin/node",
        entry,
        "--config",
        str(tools / "eslint.config.mjs"),
    ]
    assert seen["cwd"] == os.path.realpath(ws)
    assert out == (
        "ESLint 10.2.1 with the app's default rules (the project has no ESLint of its own): "
        "no issues in a.js."
    )


def test_a_config_with_no_installed_eslint_says_to_install_the_packages(ws, app_tools, monkeypatch):
    monkeypatch.setattr(eslint, "run_tool", _clean_run({}))
    (ws / "eslint.config.js").write_text("export default [];\n")
    (ws / "a.js").write_text("x = 1\n")
    out = lsp.execute_lsp_tool("Diagnostics", {"path": "a.js"})
    assert "the project has eslint.config.js but no installed ESLint" in out
    assert "install the project's packages" in out


def test_a_missing_app_eslint_is_a_status_not_diagnostics(ws, tmp_path, monkeypatch):
    monkeypatch.setattr(commands, "code_tools_dir", lambda: str(tmp_path / "missing"))
    monkeypatch.setattr(eslint, "run_tool", lambda *a, **k: pytest.fail("must not run anything"))
    (ws / "a.js").write_text("x = 1\n")
    out = lsp.execute_lsp_tool("Diagnostics", {"path": "a.js"})
    assert "ESLint is not available: the app's own ESLint is missing" in out
    assert "Run `bash setup.sh` again" in out
    assert "not a finding about the file" in out


# How ESLint 9 and 10 fail without a flat config: exit 2, the reason in the
# middle of a banner that ends with a help URL.
NO_FLAT_CONFIG_STDERR = (
    "Oops! Something went wrong! :(\n\nESLint: 10.2.1\n\n"
    "ESLint couldn't find an eslint.config.(js|mjs|cjs) file.\n\n"
    "From ESLint v9.0.0, the default configuration file is now eslint.config.js.\n\n"
    "https://eslint.org/docs/latest/use/configure/migration-guide\n\n"
    "If you still have problems after following the migration guide, please stop by\n"
    "https://eslint.org/chat/help to chat with the team.\n"
)


def _failing_eslint(monkeypatch, stderr: str) -> None:
    monkeypatch.setattr(eslint, "node_path", lambda: "/app/bin/node")
    monkeypatch.setattr(eslint, "run_tool", lambda *a, **k: ToolRun(2, "", stderr))


def test_a_project_eslint_with_no_config_falls_back_to_the_apps_rules(ws, app_tools, monkeypatch):
    _fake_eslint(ws)
    (ws / "a.js").write_text("x = 1\n")
    seen = {}
    monkeypatch.setattr(eslint, "run_tool", _clean_run(seen))
    out = lsp.execute_lsp_tool("Diagnostics", {"path": "a.js"})
    assert seen["argv"][1] == app_tools[1]
    assert "the project's ESLint 10.2.1 cannot lint it: the project has no ESLint config" in out


def test_eslint_names_a_legacy_config_it_ignores(ws, app_tools, monkeypatch):
    _fake_eslint(ws)
    (ws / ".eslintrc.json").write_text("{}\n")
    (ws / "a.js").write_text("x = 1\n")
    monkeypatch.setattr(eslint, "run_tool", _clean_run({}))
    out = lsp.execute_lsp_tool("Diagnostics", {"path": "a.js"})
    assert "only a legacy .eslintrc.json, which ESLint 10.2.1 ignores" in out
    assert "migrate it to eslint.config.js" in out


def test_eslint_with_a_config_reports_the_line_that_says_what_failed(ws, monkeypatch):
    _fake_eslint(ws)
    (ws / "eslint.config.js").write_text("import x from 'eslint-plugin-gone';\n")
    (ws / "a.js").write_text("x = 1\n")
    _failing_eslint(
        monkeypatch,
        "Oops! Something went wrong! :(\n\nESLint: 10.2.1\n\n"
        "Error: Cannot find module 'eslint-plugin-gone'\nRequire stack:\n"
        f"- {ws / 'eslint.config.js'}\n",
    )
    out = lsp.execute_lsp_tool("Diagnostics", {"path": "a.js"})
    assert "(exit status 2): Error: Cannot find module 'eslint-plugin-gone'." in out


def test_the_eslint_config_is_the_one_that_eslint_version_reads(tmp_path, monkeypatch):
    monkeypatch.delenv("ESLINT_USE_FLAT_CONFIG", raising=False)
    (tmp_path / ".eslintrc.json").write_text("{}\n")
    sub = tmp_path / "src" / "ui"
    sub.mkdir(parents=True)

    def install(version):
        return commands.NodePackage(str(tmp_path), "eslint.js", version)

    # ESLint 8 reads the legacy file; 9 and 10 ignore it.
    assert commands.eslint_config_file(install("8.57.0")) == ".eslintrc.json"
    assert commands.eslint_config_file(install("9.30.0")) is None
    assert commands.eslint_config_file(install("10.2.1")) is None
    monkeypatch.setenv("ESLINT_USE_FLAT_CONFIG", "false")
    assert commands.eslint_config_file(install("9.30.0")) == ".eslintrc.json"
    assert commands.eslint_config_file(install("10.2.1")) is None
    monkeypatch.delenv("ESLINT_USE_FLAT_CONFIG")
    # ESLint 10 looks up from the file's directory, ESLint 9 from its cwd.
    (sub / "eslint.config.js").write_text("export default [];\n")
    assert commands.eslint_config_file(install("10.2.1"), str(sub)) == "src/ui/eslint.config.js"
    assert commands.eslint_config_file(install("9.30.0"), str(sub)) is None


def test_the_failure_line_is_the_one_that_states_it():
    assert commands.first_error_line(NO_FLAT_CONFIG_STDERR) == (
        "ESLint couldn't find an eslint.config.(js|mjs|cjs) file"
    )
    traceback = (
        "Traceback (most recent call last):\n"
        '  File "/x/plugin.py", line 3, in <module>\n'
        "    raise TypeError(msg)\n"
        "TypeError: bad plugin\n"
    )
    assert commands.first_error_line(traceback) == "TypeError: bad plugin"
    assert commands.first_error_line("ruff failed\n  Cause: x\nUnknown rule: `ZZZ9`") == (
        "Unknown rule: `ZZZ9`"
    )


# ── The editor's language server command ────────────────────────────────────


def test_the_python_language_server_is_the_apps_interpreter_not_a_console_script():
    server = commands.language_server("python")
    # A bare `pylsp` resolves (or not) through PATH, and the bundled console
    # script's shebang names the build machine's interpreter.
    assert server.argv == [sys.executable, "-P", "-m", "pylsp"]


def test_the_typescript_language_server_is_the_apps_own(tmp_path, monkeypatch):
    tools = tmp_path / "code-tools"
    pkg = tools / "node_modules" / "typescript-language-server"
    (pkg / "lib").mkdir(parents=True)
    (pkg / "package.json").write_text(
        json.dumps({"version": "6.1.0", "bin": {"typescript-language-server": "lib/cli.mjs"}})
    )
    (pkg / "lib" / "cli.mjs").write_text("// stand-in\n")
    monkeypatch.setattr(commands, "code_tools_dir", lambda: str(tools))
    monkeypatch.setattr(commands, "node_path", lambda: "/app/bin/node")
    server = commands.language_server("typescript")
    assert server.argv == ["/app/bin/node", str(pkg / "lib" / "cli.mjs"), "--stdio"]


def test_a_missing_typescript_language_server_says_how_to_get_it_back(tmp_path, monkeypatch):
    monkeypatch.setattr(commands, "code_tools_dir", lambda: str(tmp_path / "missing"))
    monkeypatch.delenv("WHISPER_HOME", raising=False)
    server = commands.language_server("typescript")
    assert server.argv is None
    assert "Run `bash setup.sh` again" in server.reason
    monkeypatch.setenv("WHISPER_HOME", str(tmp_path))
    assert "Install the app again" in commands.language_server("typescript").reason


# ── Which project a file belongs to ─────────────────────────────────────────


def test_the_project_is_the_session_folder_else_the_nearest_marked_folder(tmp_path):
    folder = tmp_path / "folder"
    (folder / "pkg").mkdir(parents=True)
    (folder / "pkg" / "package.json").write_text("{}\n")
    f = folder / "pkg" / "a.js"
    f.write_text("x\n")
    # Inside the session's folder, the folder wins over a nearer marker.
    assert commands.project_root(str(f), str(folder)) == os.path.realpath(folder)
    # With no folder, or outside it, the nearest marked folder is the project.
    assert commands.project_root(str(f), None) == os.path.realpath(folder / "pkg")
    assert commands.project_root(str(f), str(tmp_path / "other")) == os.path.realpath(
        folder / "pkg"
    )
    for marker in (".git", "pyproject.toml"):
        d = tmp_path / marker.strip(".").replace(".", "-")
        (d / "src").mkdir(parents=True)
        (d / marker).mkdir() if marker == ".git" else (d / marker).write_text("")
        assert commands.project_root(str(d / "src" / "b.py"), None) == os.path.realpath(d)
    loose = tmp_path / "loose"
    loose.mkdir()
    assert commands.project_root(str(loose / "c.py"), None) is None


def test_diagnostics_take_an_absolute_path_in_a_session_with_no_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(workspace, "get_workspace_path", lambda: None)
    project = tmp_path / "proj"
    (project / "src").mkdir(parents=True)
    (project / "pyproject.toml").write_text(RUFF_PYPROJECT)
    f = project / "src" / "d.py"
    f.write_text("import os\n")
    out = lsp.execute_lsp_tool("Diagnostics", {"path": str(f)})
    assert "src/d.py:1:8: F401" in out
    relative = lsp.execute_lsp_tool("Diagnostics", {"path": "src/d.py"})
    assert "this session has no folder: give the file's absolute path" in relative


# ── The app's own ESLint and its default rules, for real ────────────────────


def test_the_apps_default_rules_lint_typescript_and_jsx(tmp_path):
    node = commands.node_path()
    if node is None or commands.bundled_package("eslint", "bin/eslint.js") is None:
        pytest.skip("node or code-tools/node_modules is not installed (bash setup.sh)")
    (tmp_path / "package.json").write_text("{}\n")
    ts = tmp_path / "a.ts"
    ts.write_text("const x: any = 1;\nexport const y = 2;\n")
    jsx = tmp_path / "b.jsx"
    jsx.write_text("export const el = <div>{missing}</div>;\n")
    issues, text = eslint.check(str(tmp_path), str(ts), "a.ts")
    assert issues and "@typescript-eslint/no-explicit-any" in text, text
    assert "@typescript-eslint/no-unused-vars" in text
    issues, text = eslint.check(str(tmp_path), str(jsx), "b.jsx")
    assert issues == 1 and "'missing' is not defined. (no-undef)" in text, text

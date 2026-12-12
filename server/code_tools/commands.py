"""How the app launches each code tool, and which project a file belongs to.

- Python tools (ruff, pylsp) run as ``<the app's python> -P -m <module>``:
  the bundled interpreter in the Mac app, the venv's in a source install.
  Never a PATH lookup or a console script: the scripts in the bundle carry the
  build machine's interpreter in their shebang, so they fail on every other
  Mac. ``-P`` matters because every caller runs in the project: plain
  ``-m`` puts the working directory first on sys.path, so a project
  ``ruff.py`` or ``logging.py`` would run in the app's interpreter instead of
  the tool. Not ``-I``, which would also drop PYTHONPYCACHEPREFIX and let the
  bundled runtime write .pyc files into the signed bundle.
- The JS/TS tools run with the app's node (``WHISPER_NODE_PATH`` in the Mac
  app, the venv's node in a source install). A project's own ESLint and
  Prettier in its node_modules come first, so its versions, configs and
  plugins apply. The app's own copies in ``code-tools/`` (installed by
  setup.sh, bundled by macapp/build_app.sh) cover a project that has none, and
  the TypeScript language server is always the app's own. Never npx, which can
  download packages from the internet.
"""

import importlib.util
import json
import os
import re
import subprocess
import sys
import tomllib
from collections.abc import Iterator
from dataclasses import dataclass

from server.infrastructure.binaries import resolve
from server.infrastructure.paths import repo_root

PYTHON_EXTENSIONS = (".py", ".pyi")
JS_EXTENSIONS = (".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts")

# The files that make ruff "configured by the project", in ruff's own order of
# precedence within one directory. A pyproject.toml only counts with a
# [tool.ruff] table, exactly as ruff treats it.
RUFF_CONFIG_FILES = (".ruff.toml", "ruff.toml", "pyproject.toml")

# ESLint's flat config, the only kind ESLint 9 and 10 read by default, in
# ESLint's own order of precedence within one directory.
FLAT_ESLINT_CONFIG_FILES = (
    "eslint.config.js",
    "eslint.config.mjs",
    "eslint.config.cjs",
    "eslint.config.ts",
    "eslint.config.mts",
    "eslint.config.cts",
)
# The legacy eslintrc files (plus package.json eslintConfig): ESLint 8 reads
# them, ESLint 9 only with ESLINT_USE_FLAT_CONFIG=false, ESLint 10 never.
LEGACY_ESLINT_CONFIG_FILES = (
    ".eslintrc.js",
    ".eslintrc.cjs",
    ".eslintrc.yaml",
    ".eslintrc.yml",
    ".eslintrc.json",
    ".eslintrc",
)

# The marks of a project: the nearest folder above a file that holds one of
# these is the project the file belongs to (when it is not inside the
# session's own folder).
PROJECT_MARKERS = (".git", "pyproject.toml", "package.json")


class ToolUnavailable(Exception):
    """A tool could not be started or did not finish. The message says why, in
    words fit to show the user or the model."""


@dataclass
class ToolRun:
    returncode: int
    stdout: str
    stderr: str


def python_tool_argv(module: str, *args: str) -> list[str]:
    """``<the app's python> -P -m <module> ...``: safe-path mode, so the
    working directory (the project) never shadows the tool's imports."""
    return [sys.executable, "-P", "-m", module, *args]


def node_path() -> str | None:
    """The node the app runs the JS/TS tools with: the bundled one in the Mac
    app (WHISPER_NODE_PATH), otherwise the first node on PATH (the venv's in a
    source install, where setup.sh puts it)."""
    return resolve("node", "WHISPER_NODE_PATH")


def project_root(full_path: str, folder: str | None) -> str | None:
    """The project a file belongs to: the session's folder when the file is
    inside it, else the nearest folder above the file that holds a .git,
    pyproject.toml or package.json. None for a file in no project, and for
    one in the app's own data (a session's scratch folder, saved tool
    results), which is never a project."""
    from server.infrastructure.paths import data_root

    real = os.path.realpath(full_path)
    if _inside(real, os.path.realpath(data_root())):
        return None
    if folder and _inside(real, os.path.realpath(folder)):
        return os.path.realpath(folder)
    d = os.path.dirname(real)
    while True:
        if any(os.path.exists(os.path.join(d, m)) for m in PROJECT_MARKERS):
            return d
        parent = os.path.dirname(d)
        if parent == d:
            return None
        d = parent


def _inside(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def run_tool(
    argv: list[str], *, cwd: str | None = None, timeout: float = 10.0, stdin: str | None = None
) -> ToolRun:
    """Run a tool to completion, with ``stdin`` as its input when given.
    Raises ToolUnavailable when it cannot start or runs past ``timeout``; a
    non-zero exit is returned for the caller to read."""
    try:
        proc = subprocess.run(
            argv,
            cwd=cwd,
            input=stdin,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except FileNotFoundError:
        raise ToolUnavailable(f"{argv[0]} was not found") from None
    except subprocess.TimeoutExpired:
        raise ToolUnavailable(f"it did not finish within {timeout:g} s") from None
    except OSError as e:
        raise ToolUnavailable(str(e)) from None
    return ToolRun(proc.returncode, proc.stdout or "", proc.stderr or "")


# A line that states a failure: it starts with "error"/"fatal" or an exception
# name ("TypeError: ...", "Error: Cannot find module ..."), or it says anywhere
# that something is missing ("ESLint couldn't find an eslint.config.(js|mjs|cjs)
# file.", "...: No module named ruff").
_FAILURE_START = re.compile(r"(?i:error|fatal)\b|\w*(Error|Exception)\b")
_MISSING = re.compile(
    r"No module named|couldn't find|could not find|cannot find|No such file", re.IGNORECASE
)


def first_error_line(text: str) -> str:
    """The line of a tool's output that says why it failed, for a one-line
    reason: the first line that states a failure, else the last line. Returned
    without a trailing period, since callers put it inside a sentence."""
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    stated = (ln for ln in lines if _FAILURE_START.match(ln) or _MISSING.search(ln))
    line = next(stated, lines[-1] if lines else "")
    return line.rstrip(".").rstrip()


def _dirs_up_to(start_dir: str, root: str) -> Iterator[str]:
    """``start_dir`` and each parent up to and including ``root``. Nothing when
    ``start_dir`` is not inside ``root``."""
    root_real = os.path.realpath(root)
    d = os.path.realpath(start_dir)
    if d != root_real and not d.startswith(root_real + os.sep):
        return
    while True:
        yield d
        if d == root_real:
            return
        d = os.path.dirname(d)


def _configures_ruff(path: str) -> bool:
    if os.path.basename(path) != "pyproject.toml":
        return True
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError):
        return False
    tool = data.get("tool")
    return isinstance(tool, dict) and "ruff" in tool


def project_ruff_config(root: str, start_dir: str) -> str | None:
    """The config file through which the project configures ruff for files in
    ``start_dir``: the nearest .ruff.toml, ruff.toml, or pyproject.toml with a
    [tool.ruff] table, looking from ``start_dir`` up to the project root. A
    config above the project does not count."""
    for d in _dirs_up_to(start_dir, root):
        for name in RUFF_CONFIG_FILES:
            candidate = os.path.join(d, name)
            if os.path.isfile(candidate) and _configures_ruff(candidate):
                return candidate
    return None


@dataclass
class NodePackage:
    project_dir: str  # the directory that holds node_modules/<package>
    entry: str  # the package's CLI script, run with the app's node
    version: str


def code_tools_dir() -> str:
    """The app's own JS/TS tools: ``code-tools/`` in the code tree, whose
    node_modules setup.sh installs and macapp/build_app.sh bundles."""
    return os.path.join(repo_root(), "code-tools")


# The ESLint config the app's own ESLint lints with: the recommended rules of
# ESLint and typescript-eslint.
BUNDLED_ESLINT_CONFIG_NAME = "eslint.config.mjs"


def bundled_eslint_config() -> str:
    return os.path.join(code_tools_dir(), BUNDLED_ESLINT_CONFIG_NAME)


def bundled_package(name: str, default_bin: str) -> NodePackage | None:
    """The app's own copy of the package ``name``, None when it is missing."""
    return _node_package_in(code_tools_dir(), name, default_bin)


def bundled_missing_reason(name: str) -> str:
    """Why the app's own ``name`` is missing, with the fix for this install."""
    fix = (
        "Install the app again"
        if os.environ.get("WHISPER_HOME", "").strip()
        else "Run `bash setup.sh` again"
    )
    return f"the app's own {name} is missing from {code_tools_dir()}/node_modules. {fix}"


def _node_package_in(d: str, name: str, default_bin: str) -> NodePackage | None:
    """The package ``name`` installed in ``d``/node_modules, if any, with the
    CLI script its package.json names."""
    pkg_dir = os.path.join(d, "node_modules", name)
    try:
        with open(os.path.join(pkg_dir, "package.json"), encoding="utf-8") as f:
            meta = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(meta, dict):
        return None
    bin_field = meta.get("bin")
    if isinstance(bin_field, dict):
        rel = bin_field.get(name) or ""
    elif isinstance(bin_field, str):
        rel = bin_field
    else:
        rel = ""
    entry = os.path.normpath(os.path.join(pkg_dir, rel or default_bin))
    if not os.path.isfile(entry):
        return None
    return NodePackage(project_dir=d, entry=entry, version=str(meta.get("version", "")))


def eslint_install_in(d: str) -> NodePackage | None:
    """The ESLint installed in ``d``/node_modules, if any."""
    return _node_package_in(d, "eslint", "bin/eslint.js")


# The files that make Prettier "configured by the project" (Prettier's own
# names), plus a package.json with a "prettier" key.
PRETTIER_CONFIG_FILES = (
    ".prettierrc",
    ".prettierrc.json",
    ".prettierrc.yaml",
    ".prettierrc.yml",
    ".prettierrc.json5",
    ".prettierrc.js",
    ".prettierrc.cjs",
    ".prettierrc.mjs",
    ".prettierrc.ts",
    ".prettierrc.cts",
    ".prettierrc.mts",
    ".prettierrc.toml",
    "prettier.config.js",
    "prettier.config.cjs",
    "prettier.config.mjs",
    "prettier.config.ts",
    "prettier.config.cts",
    "prettier.config.mts",
)


def find_project_prettier(root: str, start_dir: str) -> NodePackage | None:
    """The project's own Prettier nearest to ``start_dir``, looking up to the
    project root, the way find_project_eslint looks."""
    for d in _dirs_up_to(start_dir, root):
        if install := _node_package_in(d, "prettier", "bin/prettier.cjs"):
            return install
    return None


def project_prettier_config(root: str, start_dir: str) -> str | None:
    """The nearest Prettier config from ``start_dir`` up to the project root.
    Prettier formats without one too, but only a project that sets Prettier up
    gets its files formatted, as only a ruff config opts in to ruff fixes."""
    for d in _dirs_up_to(start_dir, root):
        for name in PRETTIER_CONFIG_FILES:
            if os.path.isfile(os.path.join(d, name)):
                return os.path.join(d, name)
        try:
            with open(os.path.join(d, "package.json"), encoding="utf-8") as f:
                meta = json.load(f)
        except (OSError, ValueError):
            continue
        if isinstance(meta, dict) and "prettier" in meta:
            return os.path.join(d, "package.json")
    return None


def find_project_eslint(root: str, start_dir: str) -> NodePackage | None:
    """The project's own ESLint nearest to ``start_dir`` (a monorepo package
    may carry its own), looking up to the project root."""
    for d in _dirs_up_to(start_dir, root):
        if install := eslint_install_in(d):
            return install
    return None


def _dirs_to_fs_root(start_dir: str) -> Iterator[str]:
    d = os.path.realpath(start_dir)
    while True:
        yield d
        parent = os.path.dirname(d)
        if parent == d:
            return
        d = parent


def _flat_eslint_config_in(d: str) -> str | None:
    for name in FLAT_ESLINT_CONFIG_FILES:
        if os.path.isfile(os.path.join(d, name)):
            return os.path.join(d, name)
    return None


def _legacy_eslint_config_in(d: str) -> str | None:
    for name in LEGACY_ESLINT_CONFIG_FILES:
        if os.path.isfile(os.path.join(d, name)):
            return os.path.join(d, name)
    try:
        with open(os.path.join(d, "package.json"), encoding="utf-8") as f:
            meta = json.load(f)
    except (OSError, ValueError):
        return None
    if isinstance(meta, dict) and "eslintConfig" in meta:
        return os.path.join(d, "package.json")
    return None


def _nearest(find_in, start_dir: str) -> str | None:
    return next((p for d in _dirs_to_fs_root(start_dir) if (p := find_in(d))), None)


def _config_label(path: str, project_dir: str) -> str:
    label = os.path.relpath(path, os.path.realpath(project_dir))
    if label.startswith(os.pardir):
        label = path
    if os.path.basename(path) == "package.json":
        label += " (eslintConfig)"
    return label


def _eslint_major(install: NodePackage) -> int | None:
    m = re.match(r"\d+", install.version or "")
    return int(m.group(0)) if m else None


def eslint_config_file(install: NodePackage, file_dir: str | None = None) -> str | None:
    """The config this ESLint reads for a file in ``file_dir`` (its project
    directory when None), found the way that ESLint version looks, up to the
    filesystem root: ESLint 10 reads only a flat eslint.config.* and looks up
    from the file's directory; ESLint 9 reads only a flat config (a legacy one
    with ESLINT_USE_FLAT_CONFIG=false) and looks up from its cwd, the project
    directory; ESLint 8 prefers a flat config there and falls back to a legacy
    .eslintrc or package.json eslintConfig. An unknown version counts as
    current. Relative to the project directory when inside it; None when
    ESLint would find no config."""
    major = _eslint_major(install)
    current = major is None or major >= 10
    flag = os.environ.get("ESLINT_USE_FLAT_CONFIG")
    if not current and flag == "false":
        found = _nearest(_legacy_eslint_config_in, install.project_dir)
    else:
        start = file_dir if current and file_dir else install.project_dir
        found = _nearest(_flat_eslint_config_in, start)
        if found is None and major is not None and major <= 8 and flag != "true":
            found = _nearest(_legacy_eslint_config_in, install.project_dir)
    return _config_label(found, install.project_dir) if found else None


def missing_eslint_config_reason(install: NodePackage, file_dir: str | None = None) -> str:
    """Why ESLint has no config to lint with, as a sentence fragment: there is
    none, or only a legacy one this ESLint ignores."""
    legacy = _nearest(_legacy_eslint_config_in, file_dir or install.project_dir)
    if legacy:
        return (
            f"the project has only a legacy {_config_label(legacy, install.project_dir)}, "
            f"which ESLint {install.version} ignores (ESLint 9 and later read "
            "eslint.config.js); migrate it to eslint.config.js"
        )
    return "the project has no ESLint config (eslint.config.js)"


@dataclass
class EslintChoice:
    """The ESLint that lints one file, and how."""

    package: NodePackage
    cwd: str
    # The app's default config, passed with --config, when the app's own
    # ESLint runs; None when the project's ESLint reads its own config.
    config: str | None
    # Why the app's default rules apply, as a sentence fragment; empty when
    # the project's own ESLint runs.
    fallback: str

    @property
    def own(self) -> bool:
        return self.config is None


def choose_eslint(root: str, file_dir: str) -> EslintChoice | str:
    """The ESLint for a file in ``file_dir`` of the project at ``root``: the
    project's own, with its own config, when it has both; else the app's own
    ESLint with the app's default rules. A string says why there is none."""
    own = find_project_eslint(root, file_dir)
    if own and eslint_config_file(own, file_dir):
        return EslintChoice(own, own.project_dir, None, "")
    bundled = bundled_package("eslint", "bin/eslint.js")
    if bundled is None:
        return bundled_missing_reason("ESLint")
    if own:
        fallback = (
            f"the project's ESLint {own.version} cannot lint it: "
            f"{missing_eslint_config_reason(own, file_dir)}"
        )
    elif config := next(
        (c for d in _dirs_up_to(file_dir, root) if (c := _flat_eslint_config_in(d))), None
    ):
        fallback = (
            f"the project has {_config_label(config, root)} but no installed ESLint "
            "(node_modules/eslint); install the project's packages to lint it with the "
            "project's own rules"
        )
    else:
        fallback = "the project has no ESLint of its own"
    return EslintChoice(bundled, os.path.realpath(root), bundled_eslint_config(), fallback)


def eslint_argv(node: str, choice: EslintChoice, *args: str) -> list[str]:
    config = ["--config", choice.config] if choice.config else []
    return [node, choice.package.entry, *config, *args]


def choose_prettier(root: str, file_dir: str) -> NodePackage | str | None:
    """The Prettier that formats a file in ``file_dir``: None when the project
    does not set Prettier up (no config), else the project's own Prettier, or
    the app's own when the project has none installed. A string says why the
    app's own is missing."""
    if not project_prettier_config(root, file_dir):
        return None
    own = find_project_prettier(root, file_dir)
    if own:
        return own
    return bundled_package("prettier", "bin/prettier.cjs") or bundled_missing_reason("Prettier")


@dataclass
class LanguageServer:
    argv: list[str] | None
    reason: str  # why it cannot start, when argv is None


def language_server(language: str) -> LanguageServer:
    """The command the editor's language-server proxy spawns for ``language``."""
    if language == "python":
        if importlib.util.find_spec("pylsp") is None:
            return LanguageServer(
                None,
                "The Python language server (python-lsp-server) is not installed in the "
                f"app's Python ({sys.executable}).",
            )
        return LanguageServer(python_tool_argv("pylsp"), "")
    if language in ("javascript", "typescript"):
        tsls = bundled_package("typescript-language-server", "lib/cli.mjs")
        if tsls is None:
            reason = bundled_missing_reason("TypeScript language server")
            return LanguageServer(None, reason[0].upper() + reason[1:] + ".")
        node = node_path()
        if node is None:
            return LanguageServer(
                None, "Node.js was not found, and the TypeScript language server runs on it."
            )
        return LanguageServer([node, tsls.entry, "--stdio"], "")
    return LanguageServer(None, f"There is no language server for {language}.")

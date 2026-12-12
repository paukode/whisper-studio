"""Both installs ship what the code tools run (setup.sh and macapp/build_app.sh
parity is two-sided).

- ruff and python-lsp-server are runtime requirements, so the bundled Python
  and the venv both carry them (build_app.sh installs requirements.txt whole,
  setup.sh too); they must not sit under the dev-only section.
- node: build_app.sh bundles bin/node, setup.sh installs node into the venv.
- The JS/TS code tools in code-tools/ (ESLint and its default config,
  Prettier, the TypeScript language server): both installs run npm ci on
  code-tools/package-lock.json, and build_app.sh ships them where the server
  looks (<backend>/code-tools). Every version is pinned exactly.
- ruff on the shell PATH: the venv's bin/ruff in a source install, bin/ruff in
  the bundle.
- No code tool reaches for npx, which can download packages from the internet.
"""

import json
import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(rel: str) -> str:
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


def test_ruff_and_pylsp_are_runtime_requirements():
    runtime = _read("requirements.txt").split("# Dev / test", 1)[0]
    assert re.search(r"^ruff==", runtime, re.M)
    assert re.search(r"^python-lsp-server==", runtime, re.M)


def test_both_installs_provide_node_and_ruff_on_path():
    build = _read("macapp/build_app.sh")
    setup = _read("setup.sh")
    assert '"$NODE_DIR/node" "$RES_DIR/bin/"' in build
    assert "for tool in ruff rg; do" in build
    assert 'ln -s "../python/bin/$tool" "$RES_DIR/bin/$tool"' in build
    assert "nodeenv --python-virtualenv" in setup


def test_no_code_tool_uses_npx():
    sources = [os.path.join("server", "lsp.py"), os.path.join("server", "lsp_proxy.py")]
    pkg = os.path.join(ROOT, "server", "code_tools")
    sources += [
        os.path.join("server", "code_tools", n) for n in os.listdir(pkg) if n.endswith(".py")
    ]
    for rel in sources:
        code = _read(rel)
        assert '"npx"' not in code and "'npx'" not in code, rel


def test_both_installs_ship_the_code_tools_from_one_lock_file():
    build = _read("macapp/build_app.sh")
    setup = _read("setup.sh")
    assert "npm ci --prefix code-tools" in setup
    assert "code-tools/package-lock.json" in setup
    assert '"$REPO_ROOT/code-tools/package-lock.json"' in build
    assert '"$RES_DIR/backend/code-tools/"' in build
    assert "eslint.config.mjs" in build


def test_the_code_tools_are_pinned_and_cover_what_the_server_runs():
    pkg = json.loads(_read(os.path.join("code-tools", "package.json")))
    deps = pkg["dependencies"]
    for name in ("eslint", "prettier", "typescript", "typescript-language-server"):
        assert name in deps, name
    # The default config's imports.
    config = _read(os.path.join("code-tools", "eslint.config.mjs"))
    for name in re.findall(r"from '([^']+)'", config):
        root = name.split("/")[0] if not name.startswith("@") else "/".join(name.split("/")[:2])
        assert root in deps, name
    for name, version in deps.items():
        assert re.fullmatch(r"\d+\.\d+\.\d+", version), (name, version)
    lock = json.loads(_read(os.path.join("code-tools", "package-lock.json")))
    assert lock["packages"][""]["dependencies"] == deps


def test_both_installs_prune_what_requirements_txt_dropped():
    build = _read("macapp/build_app.sh")
    setup = _read("setup.sh")
    assert '"$PY_BIN" "$MACAPP_DIR/prune_packages.py" "$REPO_ROOT/requirements.txt"' in build
    assert "python macapp/prune_packages.py requirements.txt" in setup


def test_a_source_install_puts_the_pinned_binaries_first_on_path():
    # The Mac app prepends Resources/bin (llama-server, ffmpeg, ffprobe, node,
    # ruff, rg); setup.sh prepends the same pinned copies.
    setup = _read("setup.sh")
    assert 'export PATH="$PWD/$FFMPEG_HOME:$PWD/$LLAMA_HOME/bin:$PATH"' in setup
    assert setup.index('export PATH="$PWD/$FFMPEG_HOME') < setup.index("python -m server.main &")

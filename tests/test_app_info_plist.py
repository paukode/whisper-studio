"""The app's Info.plist as build_app.sh writes it. The About window reads the
version, the commit and the commit date from it (macapp/shell/AboutWindow.swift)."""

import plistlib
import re
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
MACAPP = REPO / "macapp"


def _plist_step() -> str:
    """The build step that fills the Info.plist template, as build_app.sh has it."""
    script = (MACAPP / "build_app.sh").read_text()
    start = script.index("# f.1:")
    end = script.index("# f.2:")
    return script[start:end]


def _write_plist(tmp_path: Path, repo_root: Path) -> dict:
    contents = tmp_path / "Contents"
    contents.mkdir()
    step = _plist_step().replace("plutil -lint -s", "true")
    subprocess.run(
        ["/bin/bash", "-c", "set -euo pipefail\n" + step],
        check=True,
        env={
            "PATH": "/usr/bin:/bin",
            "REPO_ROOT": str(repo_root),
            "MACAPP_DIR": str(MACAPP),
            "CONTENTS_DIR": str(contents),
            "BUNDLE_ID": "com.example.test",
            "VERSION": "2.18.0-32-g656f5025",
        },
    )
    text = (contents / "Info.plist").read_text()
    assert "@@" not in text, "a template placeholder was left in Info.plist"
    return plistlib.loads(text.encode())


def test_every_placeholder_in_the_template_is_filled():
    template = (MACAPP / "Info.plist").read_text()
    step = _plist_step()
    for name in set(re.findall(r"@@([A-Z_]+)@@", template)):
        assert f"s|@@{name}@@|" in step, f"build_app.sh does not fill @@{name}@@"


def test_a_checkout_build_carries_its_commit_and_date(tmp_path):
    info = _write_plist(tmp_path, REPO)
    head = subprocess.run(
        ["git", "-C", str(REPO), "rev-parse", "--short=8", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert info["WSCommit"] == head
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", info["WSCommitDate"])
    assert info["CFBundleShortVersionString"] == "2.18.0-32-g656f5025"


def test_a_build_outside_git_leaves_commit_and_date_empty(tmp_path):
    not_git = tmp_path / "src"
    not_git.mkdir()
    info = _write_plist(tmp_path, not_git)
    assert info["WSCommit"] == ""
    assert info["WSCommitDate"] == ""

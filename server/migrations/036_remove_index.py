"""Remove what the folder index left on disk.

The folder index (semantic search, the knowledge graph, "Answer sources",
@docs and the background refresh agent) is gone. This migration removes, once,
what it stored:

- the ``grounding`` table of sessions.db (the passages behind each grounded
  answer; migration 018 that made it is deleted too);
- the cost sources of the index: rows from the folder index (``index``) and
  its query rewrite (``query_rewrite``) become ``unattributed``, as migration
  026 did for voice, so no row names a source the app no longer has;
- ``<storage>/index/`` (one index database per folder),
  ``<storage>/index_pending_settings.json``, ``<storage>/.server.pid`` (the
  file that told the refresh agent the app was running) and the agent's log,
  ``index_agent.log``, in ``<storage>/`` or ``<logs>/``;
- ``<data>/docs-index/`` (the @docs index of the manual);
- the weights of the index models under ``<models>/``: ``qwen3-embedding-0.6b``,
  ``qwen3-reranker-0.6b``, ``gliner-large-v2.5`` and ``gliner2-large-v1``;
- the refresh agent's LaunchAgent, ``com.whisperstudio.indexrefresh``: it is
  unloaded with launchctl, then its plist is deleted. A plist that another
  install still runs (its code folder still holds ``server/index`` and is not
  this install's) is left alone: that install removes it when it updates.

Every path comes from the app's path helpers, so a test that pins
``WHISPER_HOME``, ``WHISPER_USER_DIR`` and ``WHISPER_DATA_DIR`` never reaches
the real ones. The LaunchAgents folder is the module's ``LAUNCH_AGENTS_DIR``
and launchctl runs through ``_launchctl``; the test suite replaces both.

A file that cannot be removed is logged and left as it is, so it never stops
the app from starting. The settings the index read from ``config.user.json``
(``backends.embed``, ``backends.rerank``, ``backends.ner`` and the
``rag_*`` feature flags) stay in that file: nothing reads them, and nothing at
startup writes that file. A second run changes nothing.
"""

import logging
import os
import plistlib
import shutil
import sqlite3
import subprocess

from server.infrastructure.paths import (
    data_root,
    logs_root,
    models_root,
    repo_root,
    storage_root,
)

log = logging.getLogger("whisper-studio")

VERSION = 36
DESCRIPTION = "Remove the folder index data, its models and its refresh agent"

# The literals of the removed code: nothing else knows them now.
_AGENT_LABEL = "com.whisperstudio.indexrefresh"
_MODEL_DIRS = (
    "qwen3-embedding-0.6b",
    "qwen3-reranker-0.6b",
    "gliner-large-v2.5",
    "gliner2-large-v1",
)

LAUNCH_AGENTS_DIR = os.path.expanduser("~/Library/LaunchAgents")


def _launchctl(*args: str) -> None:
    """Run launchctl. A failure is logged, never raised."""
    try:
        out = subprocess.run(
            ["launchctl", *args], check=False, capture_output=True, text=True, timeout=15
        )
    except (OSError, subprocess.SubprocessError) as e:
        log.warning("Migration 036: launchctl %s failed: %s", " ".join(args), e)
        return
    if out.returncode != 0:
        log.warning(
            "Migration 036: launchctl %s exited %d: %s",
            " ".join(args),
            out.returncode,
            (out.stderr or out.stdout or "").strip(),
        )


def _remove(path: str) -> bool:
    """Delete a file or a folder. True when something was deleted."""
    try:
        if os.path.isdir(path) and not os.path.islink(path):
            shutil.rmtree(path)
        else:
            os.remove(path)
    except FileNotFoundError:
        return False
    except OSError as e:
        log.warning("Migration 036: could not remove %s: %s", path, e)
        return False
    return True


def _used_by_another_install(plist_path: str) -> bool:
    """Whether the plist starts the refresh agent of another install that
    still has the index. An unreadable plist belongs to no one."""
    try:
        with open(plist_path, "rb") as f:
            workdir = str(plistlib.load(f).get("WorkingDirectory") or "")
    except (OSError, plistlib.InvalidFileException, ValueError):
        return False
    if not workdir or os.path.realpath(workdir) == os.path.realpath(repo_root()):
        return False
    return os.path.isdir(os.path.join(workdir, "server", "index"))


def _remove_launch_agent() -> None:
    plist_path = os.path.join(LAUNCH_AGENTS_DIR, f"{_AGENT_LABEL}.plist")
    if not os.path.exists(plist_path):
        return
    if _used_by_another_install(plist_path):
        log.info("Migration 036: %s belongs to another install; left as it is", plist_path)
        return
    _launchctl("unload", plist_path)
    if _remove(plist_path):
        log.info("Migration 036: removed the index refresh agent (%s)", plist_path)


def migrate(conn: sqlite3.Connection) -> None:
    conn.execute("DROP TABLE IF EXISTS grounding")
    tables = {
        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    if "session_costs" in tables:
        columns = [r[1] for r in conn.execute("PRAGMA table_info(session_costs)").fetchall()]
        if "source" in columns:
            conn.execute(
                "UPDATE session_costs SET source = 'unattributed'"
                " WHERE source IN ('index', 'query_rewrite')"
            )

    storage = storage_root()
    paths = [
        os.path.join(storage, "index"),
        os.path.join(storage, "index_pending_settings.json"),
        os.path.join(storage, ".server.pid"),
        os.path.join(storage, "index_agent.log"),
        os.path.join(logs_root(), "index_agent.log"),
        os.path.join(data_root(), "docs-index"),
    ]
    paths += [os.path.join(models_root(), name) for name in _MODEL_DIRS]
    removed = [p for p in paths if _remove(p)]
    if removed:
        log.info("Migration 036: removed %s", ", ".join(removed))

    _remove_launch_agent()

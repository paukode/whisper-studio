"""The deletion pass of an index build trusts only a walk that could read.

A walk that fails lists fewer files than the folder holds. The build used to
read that as "those files are gone" and drop their passages and relations
from the index. Three cases are kept apart here: the folder itself is not
there (an unmounted volume), one subfolder cannot be listed, and a folder
that really is empty.
"""

from __future__ import annotations

import os

import numpy as np
import pytest

from server.index import build_state, embedder, extractor, paths, pipeline, store, walk
from server.index.config import EMBED_DIM


@pytest.fixture(autouse=True)
def _index_on_device(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "INDEX_DATA_DIR", str(tmp_path / "index"))
    from server.infrastructure import model_mode

    local = {"embed": "qwen3", "rerank": "qwen3", "ner": "gliner", "index_llm": "local"}
    monkeypatch.setattr(model_mode, "resolve_backend", lambda cap, config=None: local[cap])
    unit = np.ones(EMBED_DIM, np.float32) / np.sqrt(EMBED_DIM)
    monkeypatch.setattr(embedder, "embed_documents", lambda texts: np.stack([unit for _ in texts]))
    monkeypatch.setattr(extractor, "extract_entities", lambda text, *a, **k: [])
    monkeypatch.setattr(embedder, "unload", lambda: None)
    monkeypatch.setattr(extractor, "unload", lambda: None)


def _folder(tmp_path) -> str:
    ws = tmp_path / "library"
    (ws / "open").mkdir(parents=True)
    (ws / "shelf").mkdir()
    (ws / "open" / "plan.md").write_text("# Plan\nThe launch is in March.\n")
    (ws / "shelf" / "notes.md").write_text("# Notes\nThe budget is approved.\n")
    return str(ws)


def _indexed(ws: str) -> set[str]:
    return set(store.get_manifest(ws))


def test_a_folder_that_is_not_there_fails_the_build_and_keeps_the_index(tmp_path):
    ws = _folder(tmp_path)
    first = pipeline.build(ws)
    assert first["files"] == 2
    stamp = first["last_indexed_at"]

    # The volume is gone: the path no longer exists.
    away = str(tmp_path / "unmounted")
    os.rename(ws, away)
    with pytest.raises(pipeline.SourceUnreadable):
        pipeline.build(ws)

    assert _indexed(ws) == {"open/plan.md", "shelf/notes.md"}
    after = store.stats(ws)
    assert after["chunks"] == first["chunks"]
    assert after["last_indexed_at"] == stamp  # no refresh was recorded
    state = build_state.status(ws)
    assert state["building"] is False and state["error"]

    # The volume is back: the same index refreshes with nothing to redo.
    os.rename(away, ws)
    again = pipeline.build(ws)
    assert again["changed_files"] == 0 and again["removed_files"] == 0 and again["files"] == 2


def test_a_folder_that_was_never_indexed_and_is_not_there_makes_no_index(tmp_path):
    ws = str(tmp_path / "nowhere")
    with pytest.raises(pipeline.SourceUnreadable):
        pipeline.build(ws)
    assert not paths.is_indexed(ws)


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads every directory")
def test_a_subfolder_that_cannot_be_listed_keeps_its_indexed_files(tmp_path):
    ws = _folder(tmp_path)
    assert pipeline.build(ws)["files"] == 2

    # One subfolder stops being readable, and a file elsewhere is deleted.
    shelf = os.path.join(ws, "shelf")
    os.remove(os.path.join(ws, "open", "plan.md"))
    os.chmod(shelf, 0)
    try:
        stats = pipeline.build(ws)
    finally:
        os.chmod(shelf, 0o755)

    # The readable part is reconciled; the unreadable part is left as it was.
    assert _indexed(ws) == {"shelf/notes.md"}
    assert stats["removed_files"] == 1
    assert stats["unreadable_dirs"] == ["shelf"]

    # Readable again: nothing was lost, so nothing is indexed again.
    healed = pipeline.build(ws)
    assert healed["changed_files"] == 0 and healed["unreadable_dirs"] == []
    assert _indexed(ws) == {"shelf/notes.md"}


def test_a_folder_that_is_really_empty_drops_its_indexed_files(tmp_path):
    ws = _folder(tmp_path)
    assert pipeline.build(ws)["files"] == 2

    os.remove(os.path.join(ws, "open", "plan.md"))
    os.remove(os.path.join(ws, "shelf", "notes.md"))
    stats = pipeline.build(ws)

    assert stats["removed_files"] == 2 and stats["files"] == 0 and stats["chunks"] == 0
    assert stats["unreadable_dirs"] == []
    assert stats["last_indexed_at"]  # a complete refresh


def test_a_walk_error_with_no_location_fails_the_build(tmp_path, monkeypatch):
    """An error that names no directory can hide any part of the folder."""
    ws = _folder(tmp_path)
    assert pipeline.build(ws)["files"] == 2

    def broken_scandir(_path):
        raise OSError("the listing stopped")

    monkeypatch.setattr(walk.os, "scandir", broken_scandir)
    with pytest.raises(pipeline.SourceUnreadable):
        pipeline.build(ws)
    assert _indexed(ws) == {"open/plan.md", "shelf/notes.md"}


class _TypeUnknownEntry:
    """A scandir entry whose type check fails, as on a network mount that
    gives no entry type when the stat of a stale child folder fails."""

    def __init__(self, entry):
        self._entry = entry
        self.name = entry.name
        self.path = entry.path

    def is_dir(self, *, follow_symlinks=True):
        raise OSError(5, "Input/output error", self.path)

    def is_symlink(self):
        raise OSError(5, "Input/output error", self.path)


def test_a_subfolder_whose_type_cannot_be_read_keeps_its_indexed_files(tmp_path, monkeypatch):
    """os.walk read such an entry as a file and reported no error, so the
    deletion pass dropped every indexed file under it."""
    ws = _folder(tmp_path)
    assert pipeline.build(ws)["files"] == 2
    os.remove(os.path.join(ws, "open", "plan.md"))

    real_scandir = os.scandir
    shelf = os.path.join(ws, "shelf")

    class _Listing:
        def __init__(self, path):
            self._it = real_scandir(path)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self._it.close()

        def __iter__(self):
            return self

        def __next__(self):
            entry = next(self._it)
            return _TypeUnknownEntry(entry) if entry.path == shelf else entry

    monkeypatch.setattr(walk.os, "scandir", _Listing)
    stats = pipeline.build(ws)

    assert _indexed(ws) == {"shelf/notes.md"}
    assert stats["removed_files"] == 1
    assert stats["unreadable_dirs"] == ["shelf"]

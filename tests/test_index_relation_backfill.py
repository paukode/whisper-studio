"""Relationship mapping reaches the files an index already holds.

Each indexed file records the relationship engine that mapped it. A file
indexed while mapping was off (or while Local mode skipped the Haiku pass)
has no record, so the first build that can run the pass maps it from the
text the index stores: no read of the file, no new embedding. A file that
has its record is not mapped again.
"""

from __future__ import annotations

import hashlib
import sqlite3

import numpy as np
import pytest

from server.index import (
    embedder,
    extractor,
    paths,
    pipeline,
    relations,
    relstore,
    store,
    wssettings,
)
from server.index.config import EMBED_DIM


@pytest.fixture(autouse=True)
def _tmp_index(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "INDEX_DATA_DIR", str(tmp_path / "index"))
    monkeypatch.setattr(wssettings, "_PENDING_PATH", str(tmp_path / "pending.json"))
    from server.infrastructure import model_mode

    local = {"embed": "qwen3", "rerank": "qwen3", "ner": "gliner", "index_llm": "local"}
    monkeypatch.setattr(model_mode, "resolve_backend", lambda cap, config=None: local[cap])


@pytest.fixture
def work(monkeypatch):
    """Record the costly steps of a build: file reads, hashes, embedded texts
    and relationship passes. The relationship engine states one fact per file
    that names both people."""
    counts = {"read": [], "hash": [], "embed": [], "map": []}

    def embed(texts):
        # One direction per text, so two different names are never near.
        counts["embed"].extend(texts)
        rows = []
        for t in texts:
            seed = int.from_bytes(hashlib.sha1(t.encode()).digest()[:4], "big")
            v = np.random.default_rng(seed).standard_normal(EMBED_DIM).astype(np.float32)
            rows.append(v / np.linalg.norm(v))
        return np.stack(rows)

    def entities(text, *a, **k):
        return [
            {"name": n, "label": "Person", "score": 0.9} for n in ("Imre", "Oksana") if n in text
        ]

    def gliner2_relations(text, names, labels):
        counts["map"].append(sorted(names))
        if "Imre" in names and "Oksana" in names:
            return [("Imre", "Oksana", "reports_to", 4.0)]
        return []

    real_extract, real_hash = pipeline._extract_text, pipeline._file_hash

    def read(path, ext, rel):
        counts["read"].append(rel)
        return real_extract(path, ext, rel)

    def hashed(path):
        counts["hash"].append(path)
        return real_hash(path)

    monkeypatch.setattr(embedder, "embed_documents", embed)
    monkeypatch.setattr(extractor, "extract_entities", entities)
    monkeypatch.setattr(extractor, "extract_relations_gliner2", gliner2_relations)
    monkeypatch.setattr(pipeline, "_extract_text", read)
    monkeypatch.setattr(pipeline, "_file_hash", hashed)
    monkeypatch.setattr(embedder, "unload", lambda: None)
    monkeypatch.setattr(extractor, "unload", lambda: None)
    return counts


def _folder(tmp_path) -> str:
    ws = tmp_path / "team"
    ws.mkdir()
    (ws / "org.md").write_text("# Team\n\nNotes from the review.\n\nImre reports to Oksana.\n")
    (ws / "misc.md").write_text("# Misc\n\nImre likes tea.\n")
    return str(ws)


def _cost(work) -> tuple[int, int, int]:
    """Chunks embedded, files read and files hashed so far. The entity
    deduplication of each build embeds the bare names: that is not a chunk."""
    chunks = [t for t in work["embed"] if t not in ("Imre", "Oksana")]
    return len(chunks), len(work["read"]), len(work["hash"])


def _map_with(ws: str, engine: str) -> None:
    wssettings.update_settings(ws, {"typed_relations": {"enabled": True, "engine": engine}})


def test_enabling_mapping_backfills_unchanged_files_once(tmp_path, work):
    ws = _folder(tmp_path)
    pipeline.build(ws)  # relationship mapping is off
    assert relstore.facts_for_entity(ws, "Imre") == []
    assert work["map"] == []
    cost = _cost(work)
    assert cost == (2, 2, 2)  # each file read, hashed and embedded once

    _map_with(ws, "gliner2")
    second = pipeline.build(ws)

    facts = relstore.facts_for_entity(ws, "Imre")
    assert [(f["predicate"], f["other"], f["direction"]) for f in facts] == [
        ("reports_to", "Oksana", "out")
    ]
    # The fact cites the line of the file that states it.
    cite = facts[0]["cite"]
    assert (cite["path"], cite["start_line"]) == ("org.md", 5)
    assert cite["evidence"] == "Imre reports to Oksana."
    # Mapped from the stored text: nothing embedded again, no file opened.
    assert _cost(work) == cost
    assert second["changed_files"] == 0
    assert second["relations_backfilled"] == 2
    assert len(work["map"]) == 2  # one pass for each file

    third = pipeline.build(ws)
    assert len(work["map"]) == 2  # no file is mapped twice
    assert _cost(work) == cost
    assert third["relations_backfilled"] == 0
    assert relstore.facts_for_entity(ws, "Imre") == facts


def test_a_file_mapped_when_it_was_indexed_is_not_mapped_again(tmp_path, work):
    ws = _folder(tmp_path)
    _map_with(ws, "gliner2")
    first = pipeline.build(ws)
    assert first["relations_backfilled"] == 0 and len(work["map"]) == 2
    assert relstore.facts_for_entity(ws, "Oksana")

    assert pipeline.build(ws)["relations_backfilled"] == 0
    assert len(work["map"]) == 2


def test_a_changed_file_indexed_with_mapping_off_owes_the_pass_again(tmp_path, work):
    ws = _folder(tmp_path)
    _map_with(ws, "gliner2")
    pipeline.build(ws)
    assert relstore.facts_for_entity(ws, "Imre")

    # Mapping goes off, and the file that stated the fact changes.
    wssettings.update_settings(ws, {"typed_relations": {"enabled": False}})
    with open(f"{ws}/org.md", "a") as f:
        f.write("\nImre also works with Oksana on the audit.\n")
    pipeline.build(ws)
    assert relstore.facts_for_entity(ws, "Imre") == []  # its old facts went with its old text
    passes = len(work["map"])

    # Back on: only the file whose current text was never mapped is mapped.
    wssettings.update_settings(ws, {"typed_relations": {"enabled": True}})
    again = pipeline.build(ws)
    assert again["relations_backfilled"] == 1
    assert len(work["map"]) == passes + 1
    assert relstore.facts_for_entity(ws, "Imre")


def test_a_pass_local_mode_skipped_is_backfilled_without_a_new_embedding(
    tmp_path, work, monkeypatch
):
    from server.infrastructure import config as cfg_mod

    real = cfg_mod.load_config()
    mode = {"model_mode": "local"}
    monkeypatch.setattr(cfg_mod, "load_config", lambda *a, **k: {**real, **mode})
    asked: list[list[str]] = []

    def haiku(text, names, engine):
        asked.append([engine, *sorted(names)])
        return [("Imre", "Oksana", "reports_to", 5.0)] if "Oksana" in names else []

    monkeypatch.setattr(relations, "extract_relations", haiku)

    ws = _folder(tmp_path)
    _map_with(ws, "haiku")
    pipeline.build(ws)  # Local mode: the Haiku pass does not run
    assert asked == [] and relstore.facts_for_entity(ws, "Imre") == []
    cost = _cost(work)

    mode["model_mode"] = "hybrid"
    second = pipeline.build(ws)
    assert second["relations_backfilled"] == 2 and second["changed_files"] == 0
    assert _cost(work) == cost
    assert sorted(a[0] for a in asked) == ["haiku", "haiku"]
    assert relstore.facts_for_entity(ws, "Imre")

    pipeline.build(ws)
    assert len(asked) == 2


def test_an_index_from_before_the_record_keeps_its_mapped_files(tmp_path, work):
    """The record is a new column. In an index made before it, a file that
    has facts was mapped; a file with none gets the pass once."""
    ws = _folder(tmp_path)
    _map_with(ws, "gliner2")
    pipeline.build(ws)
    assert len(work["map"]) == 2

    # Put the index back to the earlier schema: no record on any file.
    conn = sqlite3.connect(store.db_path(ws))
    conn.execute("ALTER TABLE files DROP COLUMN relations")
    conn.commit()
    conn.close()

    manifest = store.get_manifest(ws)
    assert manifest["org.md"]["relations"]  # it has facts: recorded as mapped
    assert manifest["misc.md"]["relations"] == ""

    stats = pipeline.build(ws)
    assert stats["relations_backfilled"] == 1
    assert work["map"][2:] == [["Imre"]]  # only the file with no facts
    assert pipeline.build(ws)["relations_backfilled"] == 0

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

# The real pass, saved before the `work` fixture replaces it.
_real_gliner2_relations = extractor.extract_relations_gliner2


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


def _haiku_engine(monkeypatch) -> dict:
    """A Haiku relation engine that the test can make fail. Cloud is allowed."""
    from server.chat import infra
    from server.costs import calls
    from server.infrastructure import cloud_guard

    monkeypatch.setattr(cloud_guard, "cloud_refusal", lambda *a, **k: None)
    monkeypatch.setattr(cloud_guard, "cloud_allowed", lambda *a, **k: True)
    monkeypatch.setattr(infra, "_get_bedrock_client", lambda *a, **k: object())
    monkeypatch.setattr(infra, "_get_chat_models", lambda *a, **k: {"haiku": "m"})
    state = {"fail": True, "calls": 0}

    def invoke(client, *, model_id, body, source):
        state["calls"] += 1
        if state["fail"]:
            raise RuntimeError("ExpiredTokenException: the security token is expired")
        fact = '[{"source":"Imre","target":"Oksana","type":"reports_to","strength":4}]'
        return {"content": [{"type": "text", "text": fact}]}

    monkeypatch.setattr(calls, "invoke_claude", invoke)
    return state


def test_a_failed_pass_is_not_recorded_and_the_next_build_maps_the_file(
    tmp_path, work, monkeypatch
):
    ws = _folder(tmp_path)
    pipeline.build(ws)  # relationship mapping is off
    _map_with(ws, "haiku")
    engine = _haiku_engine(monkeypatch)

    # misc.md names one person: the pass has nothing to ask and is done.
    second = pipeline.build(ws)  # the engine cannot answer for org.md
    assert engine["calls"] == 1
    assert second["relations_backfilled"] == 1
    manifest = store.get_manifest(ws)
    assert manifest["org.md"]["relations"] == "" and manifest["misc.md"]["relations"] == "haiku"
    assert relstore.facts_for_entity(ws, "Imre") == []

    engine["fail"] = False  # the user signs in again
    third = pipeline.build(ws)
    assert third["relations_backfilled"] == 1 and third["changed_files"] == 0
    assert store.get_manifest(ws)["org.md"]["relations"] == "haiku"
    assert relstore.facts_for_entity(ws, "Imre")

    pipeline.build(ws)  # the file has its record: no more calls
    assert engine["calls"] == 2


def test_a_failed_pass_keeps_the_facts_a_file_has(tmp_path, monkeypatch):
    from server.index import relpass

    ws = _folder(tmp_path)
    store.replace_file(ws, "org.md", {"hash": "h", "size": 1, "mtime": 1.0}, [])
    monkeypatch.setattr(relations, "extract_relations", lambda *a, **k: None)
    marks: list[str] = []
    monkeypatch.setattr(store, "mark_relations", lambda ws, rel, e: marks.append(rel))
    monkeypatch.setattr(
        relstore, "set_file_relations_v2", lambda *a, **k: marks.append("facts replaced")
    )

    assert (
        relpass.map_file(ws, "org.md", "Imre reports to Oksana.", ["Imre", "Oksana"], "x") is False
    )
    assert marks == []


def test_a_missing_local_model_and_a_failed_call_are_not_an_empty_result(monkeypatch):
    import server.local.registry as reg
    import server.local.runtime as rt

    monkeypatch.setattr(reg, "local_models", lambda: {"local_gemma": {"label": "Gemma"}})
    monkeypatch.setattr(rt, "is_downloaded", lambda key: False)
    text, names = "Imre reports to Oksana.", ["Imre", "Oksana"]
    assert relations.extract_relations(text, names, "local") is None

    monkeypatch.setattr(rt, "is_downloaded", lambda key: True)

    def broken(*a, **k):
        raise RuntimeError("the model process stopped")

    monkeypatch.setattr(rt, "complete", broken)
    assert relations.extract_relations(text, names, "local") is None

    monkeypatch.setattr(rt, "complete", lambda *a, **k: "[]")
    assert relations.extract_relations(text, names, "local") == []


def test_gliner2_relations_tell_a_failure_from_no_relations(monkeypatch):
    class Broken:
        def create_schema(self):
            raise RuntimeError("no schema")

    class NoAnswer:
        def create_schema(self):
            return self

        def entities(self, labels):
            return self

        def relations(self, labels):
            return self

        def extract(self, window, schema, include_confidence):
            raise RuntimeError("out of memory")

    class Quiet(NoAnswer):
        def extract(self, window, schema, include_confidence):
            return {"relation_extraction": {}}

    monkeypatch.setattr(extractor, "_load_gliner2", lambda: None)
    args = ("Imre reports to Oksana.", ["Imre", "Oksana"], ["person"])
    monkeypatch.setattr(extractor, "_gliner2_model", Broken())
    assert extractor.extract_relations_gliner2(*args) is None
    monkeypatch.setattr(extractor, "_gliner2_model", NoAnswer())
    assert extractor.extract_relations_gliner2(*args) is None
    monkeypatch.setattr(extractor, "_gliner2_model", Quiet())
    assert extractor.extract_relations_gliner2(*args) == []


class _Schema:
    def create_schema(self):
        return self

    def entities(self, labels):
        return self

    def relations(self, labels):
        return self


def test_gliner2_relations_fail_when_any_window_fails(monkeypatch):
    """A partial set would replace the file's facts and mark it mapped."""

    class FirstWindowFails(_Schema):
        def __init__(self):
            self.calls = 0

        def extract(self, window, schema, include_confidence):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("out of memory")
            return {"relation_extraction": {}}

    model = FirstWindowFails()
    monkeypatch.setattr(extractor, "_load_gliner2", lambda: None)
    monkeypatch.setattr(extractor, "_gliner2_model", model)
    text = "Imre reports to Oksana. " * 120  # several windows
    assert extractor.extract_relations_gliner2(text, ["Imre", "Oksana"], ["person"]) is None
    assert model.calls > 1  # one window failed, the others answered


def test_gliner2_that_cannot_load_does_not_stop_the_build(tmp_path, work, monkeypatch):
    ws = _folder(tmp_path)
    pipeline.build(ws)  # relationship mapping is off
    _map_with(ws, "gliner2")

    def no_model():
        raise OSError("the model download failed")

    monkeypatch.setattr(extractor, "_load_gliner2", no_model)
    monkeypatch.setattr(extractor, "extract_relations_gliner2", _real_gliner2_relations)
    assert _real_gliner2_relations("Imre reports to Oksana.", ["Imre", "Oksana"], []) is None

    stats = pipeline.build(ws)  # does not raise
    assert stats["files"] == 2
    # org.md stays unmapped for the next build; misc.md names one person and is done.
    manifest = store.get_manifest(ws)
    assert manifest["org.md"]["relations"] == "" and manifest["misc.md"]["relations"] == "gliner2"


def test_a_fact_in_a_merged_spelling_reaches_the_surviving_entity(tmp_path, work, monkeypatch):
    """Dedupe merged "Acme Corp." into "Acme Corp" and deleted the variant. The
    backfill reads the survivor name only, and the model returns the text
    spelling: the fact still lands on the survivor."""
    ws = tmp_path / "firm"
    ws.mkdir()
    (ws / "org.md").write_text("# Org\n\nImre works at Acme Corp.\n")
    (ws / "a.md").write_text("# A\n\nAcme Corp is hiring.\n")
    (ws / "b.md").write_text("# B\n\nAcme Corp ships on Friday.\n")
    ws = str(ws)

    def entities(text, *a, **k):
        found = [{"name": "Imre", "label": "Person", "score": 0.9}] if "Imre" in text else []
        for spelling in ("Acme Corp.", "Acme Corp"):
            if spelling in text:
                found.append({"name": spelling, "label": "Organization", "score": 0.9})
                break
        return found

    monkeypatch.setattr(extractor, "extract_entities", entities)
    pipeline.build(ws)  # relationship mapping is off; dedupe merges the variants
    assert set(store.indexed_document(ws, "org.md")[1]) == {"Imre", "Acme Corp"}

    class TextSpelling(_Schema):
        def extract(self, window, schema, include_confidence):
            fact = {
                "head": {"text": "Imre", "confidence": 0.9},
                "tail": {"text": "Acme Corp.", "confidence": 0.9},
            }
            return {"relation_extraction": {"works at": [fact]}}

    monkeypatch.setattr(extractor, "_load_gliner2", lambda: None)
    monkeypatch.setattr(extractor, "_gliner2_model", TextSpelling())
    monkeypatch.setattr(extractor, "extract_relations_gliner2", _real_gliner2_relations)
    _map_with(ws, "gliner2")
    pipeline.build(ws)

    facts = relstore.facts_for_entity(ws, "Imre")
    assert [(f["predicate"], f["other"]) for f in facts] == [("works_at", "Acme Corp")]


def test_an_llm_endpoint_in_a_variant_spelling_matches_the_known_name():
    out = '[{"source":"Imre","target":"Acme Corp.","type":"works_at","strength":4}]'
    assert relations.parse_relations(out, ["Imre", "Acme Corp"]) == [
        ("Imre", "Acme Corp", "works_at", 4.0)
    ]

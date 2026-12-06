"""Connection, caches, schema, and low-level vector primitives shared by every
store submodule.

The SQLite connection factory (``_connect``), the derived-view cache
(``_DERIVED_CACHE``) and the sqlite-vec KNN search (``_vec_search``) all live
here so the topical modules (files, entities, meta, search, graph) share one
cache and one write-gen protocol. Everything else imports these from here rather than duplicating state.
"""

from __future__ import annotations

import logging
import math
import os
import sqlite3
import threading

import numpy as np

from ..config import (
    dim_for_backend,
)
from ..paths import db_path, workspace_index_dir


def _active_dim() -> int:
    """Embedding width for the active embed backend. Each per-backend index DB
    holds vectors of exactly one width, and db_path routes to that backend's DB,
    so the dim used for the matrix / sqlite-vec table must match it."""
    from server.infrastructure.model_mode import resolve_backend

    return dim_for_backend(resolve_backend("embed"))


log = logging.getLogger("whisper-studio")

# Recomputable derived views (search hits + graph/projection/community layouts)
# memoized per (db_path, key). Purged on any index write
# (see _invalidate), so a stale view is never returned; capped to bound memory.
_DERIVED_CACHE: dict[tuple, object] = {}
_DERIVED_CACHE_MAX = 256
_cache_lock = threading.Lock()

# Entities appearing in more chunks than this are treated as boilerplate and
# excluded from file_graph edges (they'd blow up the self-join and aren't a
# meaningful relationship signal).
_MAX_NODE_FANOUT = 60

# How many of an edge's shared entity names to surface for display (the "why
# are these two files linked" detail). The full count is still the edge weight.
_EDGE_ENTITY_SAMPLE = 8

# Salience filter: generic category words ("function", "service", "concept", …)
# that GLiNER faithfully tags as entities but that carry no relationship signal.
# Excluded from co-occurrence edges so they don't clutter the graph or inflate
# edge weights. Lower-cased; matched against the entity name.
_GENERIC_ENTITY_NAMES = {
    "person",
    "people",
    "organization",
    "organisation",
    "org",
    "product",
    "technology",
    "programming language",
    "language",
    "library",
    "framework",
    "module",
    "function",
    "method",
    "class",
    "api",
    "apis",
    "service",
    "services",
    "database",
    "concept",
    "concepts",
    "file",
    "files",
    "protocol",
    "event",
    "events",
    "location",
    "object",
    "type",
    "string",
    "variable",
    "parameter",
    "value",
    # Document-template metadata keys. Spec and report templates repeat these as
    # field labels ("AUTHOR:", "STATUS:"), and the zero-shot extractor tags the
    # label itself as an entity — often as a person. They connect every file in a
    # folder that shares a template, which is noise, not a relationship.
    "author",
    "authors",
    "editor",
    "editors",
    "contributor",
    "contributors",
    "owner",
    "reviewer",
    "reviewers",
    "approver",
    "approvers",
    "status",
    "version",
    "revision",
    "template",
    "draft",
    "subject",
    "title",
    "date",
    "page",
    "section",
    "figure",
}

# Per-label cap on the semantic-merge cosine (which is O(n²) within a label):
# labels with more distinct entities than this skip the semantic pass. The
# lexical pass still applies to them.
_SEMANTIC_MERGE_MAX = 4000

_SCHEMA = """
-- files.relations is the relationship engine that mapped the file's current
-- text, '' when none did (mapping was off, or the pass was skipped). A build
-- with mapping on maps the files that have '' and leaves the others alone.
CREATE TABLE IF NOT EXISTS files (
    path TEXT PRIMARY KEY, hash TEXT, size INTEGER, mtime REAL, n_chunks INTEGER,
    relations TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS chunks (
    id INTEGER PRIMARY KEY AUTOINCREMENT, path TEXT, start_line INTEGER,
    end_line INTEGER, text TEXT, vec BLOB
);
CREATE INDEX IF NOT EXISTS idx_chunks_path ON chunks(path);
-- salience NULL means "not computed yet" (a cancelled build skips the pass);
-- readers COALESCE it to a neutral 0.5. node_chunks.score is the extractor's
-- span confidence per mention, averaged into salience.
CREATE TABLE IF NOT EXISTS nodes (
    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, label TEXT, description TEXT,
    salience REAL, df INTEGER, UNIQUE(name, label)
);
CREATE TABLE IF NOT EXISTS node_chunks (
    node_id INTEGER, chunk_id INTEGER, score REAL, PRIMARY KEY(node_id, chunk_id)
);
CREATE INDEX IF NOT EXISTS idx_nc_chunk ON node_chunks(chunk_id);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
-- Typed entity↔entity relations: keyed by NODE ID (survives entity merges via repointing),
-- carrying verbatim evidence + line provenance so a fact is citable. evidence_hash
-- keys on the source path, so each file keeps its own row for a fact and reads
-- aggregate them.
CREATE TABLE IF NOT EXISTS relations2 (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    src_node_id INTEGER NOT NULL, tgt_node_id INTEGER NOT NULL,
    predicate TEXT NOT NULL, strength REAL NOT NULL DEFAULT 3.0,
    path TEXT NOT NULL, start_line INTEGER, end_line INTEGER, evidence TEXT,
    evidence_hash TEXT NOT NULL,
    UNIQUE(src_node_id, predicate, tgt_node_id, evidence_hash)
);
CREATE INDEX IF NOT EXISTS idx_rel2_src ON relations2(src_node_id);
CREATE INDEX IF NOT EXISTS idx_rel2_tgt ON relations2(tgt_node_id);
CREATE INDEX IF NOT EXISTS idx_rel2_path ON relations2(path);
"""


def _connect(ws_path: str) -> sqlite3.Connection:
    os.makedirs(workspace_index_dir(ws_path), exist_ok=True)
    conn = sqlite3.connect(db_path(ws_path))
    # A background index build writes in its own thread; without a busy timeout a
    # concurrent reader (vector/keyword search) fails instantly with "database is
    # locked" and silently degrades. Retry briefly instead.
    conn.execute("PRAGMA busy_timeout=3000")
    # SQLite's built-in LOWER() folds ASCII only, but the read-time views match
    # names against Python str.lower() keys — an entity like "Łukasz" would never
    # resolve. ulower() is the Unicode-aware fold both sides use.
    conn.create_function(
        "ulower", 1, lambda s: s.lower() if isinstance(s, str) else s, deterministic=True
    )
    conn.executescript(_SCHEMA)
    _ensure_file_relations_column(conn)
    return conn


# What an index made before ``files.relations`` records for a file that has
# facts: an engine mapped it, and no build wrote down which one.
UNRECORDED_RELATION_ENGINE = "unrecorded"


def _ensure_file_relations_column(conn: sqlite3.Connection) -> None:
    """Add ``files.relations`` to an index made before the column existed.

    A file of that index that has facts was mapped, so it is recorded as
    mapped. A file with no facts keeps '': nothing tells a file the pass found
    nothing in from a file the pass never saw, and the next build with mapping
    on maps it once."""

    def _has_column() -> bool:
        return any(r[1] == "relations" for r in conn.execute("PRAGMA table_info(files)"))

    if _has_column():
        return
    # Under the write lock, so two connections never both add the column.
    conn.execute("BEGIN IMMEDIATE")
    try:
        if not _has_column():
            conn.execute("ALTER TABLE files ADD COLUMN relations TEXT NOT NULL DEFAULT ''")
            conn.execute(
                "UPDATE files SET relations=? WHERE path IN (SELECT path FROM relations2)",
                (UNRECORDED_RELATION_ENGINE,),
            )
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def _invalidate(ws_path: str) -> None:
    with _cache_lock:
        dp = db_path(ws_path)
        for k in [k for k in _DERIVED_CACHE if k[0] == dp]:
            _DERIVED_CACHE.pop(k, None)


def _cached_derived(ws_path: str, key: tuple, compute):
    """Memoize a recomputable derived view (search / graph / projection) keyed by
    (db_path, key). Every index write calls _invalidate(), which purges these, so
    a stale view is never returned. Callers must treat the result as READ-ONLY
    (it is shared); all current callers serialize it to JSON without mutating."""
    ck = (db_path(ws_path), key)
    with _cache_lock:
        if ck in _DERIVED_CACHE:
            return _DERIVED_CACHE[ck]
    val = compute()
    with _cache_lock:
        if len(_DERIVED_CACHE) >= _DERIVED_CACHE_MAX:
            _DERIVED_CACHE.pop(next(iter(_DERIVED_CACHE)), None)
        _DERIVED_CACHE[ck] = val
    return val


def _delete_file_rows(cur: sqlite3.Cursor, path: str) -> None:
    ids = [r[0] for r in cur.execute("SELECT id FROM chunks WHERE path=?", (path,)).fetchall()]
    if ids:
        qmarks = ",".join("?" * len(ids))
        cur.execute(f"DELETE FROM node_chunks WHERE chunk_id IN ({qmarks})", ids)
        cur.execute("DELETE FROM chunks WHERE path=?", (path,))
    # Typed relations are scoped to their source file, so drop them too.
    cur.execute("DELETE FROM relations2 WHERE path=?", (path,))


def _clean_orphan_nodes(cur: sqlite3.Cursor) -> None:
    cur.execute("DELETE FROM nodes WHERE id NOT IN (SELECT DISTINCT node_id FROM node_chunks)")


def _bump_write_gen(cur: sqlite3.Cursor) -> None:
    """Increment a monotonic write counter so the sqlite-vec index knows when it
    is stale (chunk_ids are reassigned on replace, so a row count alone can miss
    changes). Cheap; written inside the same transaction as the data change."""
    cur.execute(
        "INSERT INTO meta(key, value) VALUES('write_gen', '1') "
        "ON CONFLICT(key) DO UPDATE SET value = CAST(value AS INTEGER) + 1"
    )


def _vec_search(ws_path: str, query_vec: np.ndarray, k: int) -> list[tuple[int, float]]:
    """Indexed KNN via sqlite-vec. The ``vchunks`` vec0 table is (re)built from
    the chunk BLOBs whenever the write generation advanced, so it self-heals
    after any index change without threading sync through every write path."""
    import sqlite_vec

    conn = sqlite3.connect(db_path(ws_path))
    try:
        conn.enable_load_extension(True)
        conn.load_extension(sqlite_vec.loadable_path())
        conn.execute(
            f"CREATE VIRTUAL TABLE IF NOT EXISTS vchunks USING vec0("
            f"chunk_id INTEGER PRIMARY KEY, emb float[{_active_dim()}] distance_metric=cosine)"
        )
        gen_row = conn.execute("SELECT value FROM meta WHERE key='write_gen'").fetchone()
        write_gen = gen_row[0] if gen_row else "0"
        built_row = conn.execute("SELECT value FROM meta WHERE key='vec_built_gen'").fetchone()
        if (built_row[0] if built_row else None) != write_gen:
            conn.execute("BEGIN")
            conn.execute("DELETE FROM vchunks")
            for cid, blob in conn.execute("SELECT id, vec FROM chunks").fetchall():
                conn.execute("INSERT INTO vchunks(chunk_id, emb) VALUES (?,?)", (cid, blob))
            conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES('vec_built_gen', ?)", (write_gen,)
            )
            conn.commit()
        n = conn.execute("SELECT COUNT(*) FROM vchunks").fetchone()[0]
        if n == 0:
            return []
        q = np.asarray(query_vec, dtype=np.float32).ravel().tobytes()
        rows = conn.execute(
            "SELECT chunk_id, distance FROM vchunks WHERE emb MATCH ? AND k=? ORDER BY distance",
            (q, min(k, n)),
        ).fetchall()
        bad = [c for c, d in rows if d is None or not math.isfinite(d)]
        if bad:
            # A zero or NaN vector stored by an older build has no cosine
            # distance (sqlite-vec returns NULL). Only a rebuild re-embeds it.
            raise RuntimeError(
                f"The search index for {ws_path} holds {len(bad)} unusable vector(s) "
                f"(chunk {bad[0]}) from an older build. Re-index this folder to fix it."
            )
        return [(int(c), float(d)) for c, d in rows]
    finally:
        conn.close()


def _fetch_chunks(ws_path: str, chunk_ids: list[int]) -> list[dict]:
    if not chunk_ids:
        return []
    conn = _connect(ws_path)
    try:
        qmarks = ",".join("?" * len(chunk_ids))
        rows = conn.execute(
            f"SELECT id, path, start_line, end_line, text FROM chunks WHERE id IN ({qmarks})",
            chunk_ids,
        ).fetchall()
    finally:
        conn.close()
    return [
        {"chunk_id": r[0], "path": r[1], "start_line": r[2], "end_line": r[3], "text": r[4]}
        for r in rows
    ]

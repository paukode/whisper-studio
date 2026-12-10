"""Per-file index rows: manifest, replace, touch, delete, the relationship
engine record, and a file's text as the index holds it."""

from __future__ import annotations

import numpy as np

from .base import (
    _bump_write_gen,
    _clean_orphan_nodes,
    _connect,
    _delete_file_rows,
    _invalidate,
)


def get_manifest(ws_path: str) -> dict[str, dict]:
    """``{path: {hash, size, mtime, relations}}`` for change detection.
    ``relations`` is the relationship engine that mapped the file, '' when
    none did."""
    conn = _connect(ws_path)
    try:
        rows = conn.execute("SELECT path, hash, size, mtime, relations FROM files").fetchall()
    finally:
        conn.close()
    return {r[0]: {"hash": r[1], "size": r[2], "mtime": r[3], "relations": r[4]} for r in rows}


def replace_file(ws_path: str, path: str, file_meta: dict, chunk_records: list[dict]) -> None:
    """Atomically replace all index data for one file.

    ``chunk_records`` = ``[{start_line, end_line, text, vec(np.ndarray), entities:[{name,label}]}]``.
    Deletes the file's old chunks/links first, then inserts the new ones, upserts
    entity nodes, and links node↔chunk. Orphan nodes are cleaned up. The file's
    facts go with its old text, so its relationship engine record is cleared.
    """
    conn = _connect(ws_path)
    try:
        cur = conn.cursor()
        cur.execute("BEGIN")
        _delete_file_rows(cur, path)
        cur.execute(
            "INSERT OR REPLACE INTO files(path, hash, size, mtime, n_chunks) VALUES (?,?,?,?,?)",
            (path, file_meta["hash"], file_meta["size"], file_meta["mtime"], len(chunk_records)),
        )
        for rec in chunk_records:
            vec = np.asarray(rec["vec"], dtype=np.float32).ravel()
            cur.execute(
                "INSERT INTO chunks(path, start_line, end_line, text, vec) VALUES (?,?,?,?,?)",
                (path, rec["start_line"], rec["end_line"], rec["text"], vec.tobytes()),
            )
            chunk_id = cur.lastrowid
            for ent in rec.get("entities", []):
                cur.execute(
                    "INSERT OR IGNORE INTO nodes(name, label) VALUES (?,?)",
                    (ent["name"], ent["label"]),
                )
                node_id = cur.execute(
                    "SELECT id FROM nodes WHERE name=? AND label=?", (ent["name"], ent["label"])
                ).fetchone()[0]
                cur.execute(
                    "INSERT OR IGNORE INTO node_chunks(node_id, chunk_id, score) VALUES (?,?,?)",
                    (node_id, chunk_id, ent.get("score")),
                )
        _clean_orphan_nodes(cur)
        _bump_write_gen(cur)
        conn.commit()
    finally:
        conn.close()
    _invalidate(ws_path)


def touch_file(ws_path: str, path: str, size: int, mtime: float) -> None:
    """Refresh a file's size/mtime gate when its content hash is unchanged, so the
    next run skips it without re-hashing. No chunk/vector changes."""
    conn = _connect(ws_path)
    try:
        conn.execute("UPDATE files SET size=?, mtime=? WHERE path=?", (size, mtime, path))
        conn.commit()
    finally:
        conn.close()


def mark_relations(ws_path: str, path: str, engine: str) -> None:
    """Record the relationship engine that mapped this file's current text."""
    conn = _connect(ws_path)
    try:
        conn.execute("UPDATE files SET relations=? WHERE path=?", (engine, path))
        conn.commit()
    finally:
        conn.close()


def indexed_document(ws_path: str, path: str) -> tuple[str, list[str]]:
    """One file as the index holds it: ``(text, entity names)``.

    Chunks are whole lines of the extracted text and keep their line numbers,
    and a line that no chunk holds was blank. So the text is rebuilt with
    every line on its own number, and a citation into it lands on the same
    line as one made when the file was indexed. The names are in chunk order.
    Nothing is read from the file."""
    conn = _connect(ws_path)
    try:
        chunks = conn.execute(
            "SELECT start_line, text FROM chunks WHERE path=? ORDER BY start_line", (path,)
        ).fetchall()
        names = [
            r[0]
            for r in conn.execute(
                "SELECT n.name FROM chunks c "
                "JOIN node_chunks nc ON nc.chunk_id = c.id "
                "JOIN nodes n ON n.id = nc.node_id "
                "WHERE c.path=? ORDER BY c.start_line, n.id",
                (path,),
            ).fetchall()
        ]
    finally:
        conn.close()
    lines: list[str] = []
    for start, text in chunks:
        body = text.split("\n")
        first = start - 1
        lines.extend([""] * (first + len(body) - len(lines)))
        lines[first : first + len(body)] = body
    return "\n".join(lines), names


def delete_file(ws_path: str, path: str) -> None:
    conn = _connect(ws_path)
    try:
        cur = conn.cursor()
        cur.execute("BEGIN")
        _delete_file_rows(cur, path)
        cur.execute("DELETE FROM files WHERE path=?", (path,))
        _clean_orphan_nodes(cur)
        _bump_write_gen(cur)
        conn.commit()
    finally:
        conn.close()
    _invalidate(ws_path)

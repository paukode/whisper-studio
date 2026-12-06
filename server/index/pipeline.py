"""Indexing orchestration + retrieval.

``build()`` walks a workspace, decides what changed (size/mtime gate → content
hash), and only re-embeds new/changed files; deletes drop missing files. The
embedder and GLiNER are unloaded afterward so an index run doesn't keep ~1 GB
resident. ``query()`` is the retrieval side: embed the question, vector-search,
then take one GraphRAG hop along shared entities.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import threading
import time
from datetime import UTC, datetime

from . import (
    build_state,
    contextualize,
    descriptions,
    embedder,
    extractor,
    paths,
    relations,
    relstore,
    salience,
    store,
    wssettings,
)
from .chunker import chunk_text, section_path
from .citations import citation_link
from .config import (
    COHERE_EMBED_MODEL_ID,
    DATA_EXTENSIONS,
    EMBED_MODEL,
    GROUND_ON_TOPIC_FLOORS,
    GROUND_REL_FLOOR,
    GROUND_SCORE_FLOORS,
    IMAGE_EXTENSIONS,
    MAX_FILE_BYTES,
    MEDIA_EXTENSIONS,
    MEDIA_MAX_FILE_BYTES,
    RERANK_CANDIDATES,
    RICH_DOC_EXTENSIONS,
    RICH_MAX_FILE_BYTES,
    SHEET_EXTENSIONS,
    SHEET_MAX_FILE_BYTES,
    TEXT_EXTENSIONS,
    labels_for_profile,
    profile_for_ext,
)
from .query_gate import has_content_word

log = logging.getLogger("whisper-studio")

# Directories never worth indexing — VCS, deps, build output, caches.
# Dot directories are skipped separately (see _iter_files), so none are listed here.
_IGNORE_DIRS = {
    "node_modules",
    "venv",
    "__pycache__",
    "dist",
    "build",
    "target",
    "models",
}

# Everything we know how to turn into text: plain text/code, spreadsheets
# (schema+sample), rich docs (MarkItDown + PDF OCR), images (OCR), and
# audio/video (local transcription).
_INDEXABLE = (
    TEXT_EXTENSIONS | SHEET_EXTENSIONS | RICH_DOC_EXTENSIONS | IMAGE_EXTENSIONS | MEDIA_EXTENSIONS
)

# Heading-structured docs (markdown + rich docs MarkItDown renders with # headings):
# a chunk's section breadcrumb is folded into its embedding input. Excludes code
# (a Python "# comment" is not a heading) and data files.
_HEADING_DOC_EXTS = {".md", ".mdx", ".rst"} | RICH_DOC_EXTENSIONS

# Base64 image blobs MarkItDown inlines for DOCX/HTML are huge embedding noise.
_DATA_URI_RE = re.compile(r"data:[\w.+-]+/[\w.+-]+;base64,[A-Za-z0-9+/=]+")


class SourceUnreadable(RuntimeError):
    """The folder of an index cannot be listed (a volume that is not mounted,
    a folder that was removed, no permission). The build stops before it
    changes the index: a walk that cannot read proves nothing is gone."""


def _iter_files(ws_root: str, unreadable: list[str]):
    """Yield (abs_path, rel_path) for every indexable file under ws_root.

    A subfolder that cannot be listed goes into ``unreadable`` (its relative
    path) and the walk goes on. When the folder itself cannot be listed, or
    an error does not say where it happened, the walk raises
    :class:`SourceUnreadable`."""
    if not os.path.isdir(ws_root):
        raise SourceUnreadable(f"The folder is not there: {ws_root}. Its index is unchanged.")

    def _failed(err: OSError) -> None:
        where = os.path.abspath(err.filename) if isinstance(err.filename, str) else ""
        if not where or where == ws_root:
            raise SourceUnreadable(
                f"The folder cannot be read: {ws_root} ({err.strerror or err}). "
                "Its index is unchanged."
            ) from err
        log.warning("Index: cannot list %s (%s); its indexed files are kept", where, err.strerror)
        unreadable.append(os.path.relpath(where, ws_root))

    for dirpath, dirnames, filenames in os.walk(ws_root, onerror=_failed):
        dirnames[:] = [d for d in dirnames if d not in _IGNORE_DIRS and not d.startswith(".")]
        for name in filenames:
            ext = os.path.splitext(name)[1].lower()
            if ext not in _INDEXABLE:
                continue
            ap = os.path.join(dirpath, name)
            yield ap, os.path.relpath(ap, ws_root)


def _file_hash(path: str) -> str:
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(65536), b""):
            h.update(block)
    return h.hexdigest()


def _read_text(path: str) -> str | None:
    try:
        with open(path, "rb") as f:
            raw = f.read(MAX_FILE_BYTES + 1)
    except OSError:
        return None
    if len(raw) > MAX_FILE_BYTES or b"\x00" in raw:
        return None  # too big, or binary
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("utf-8", errors="ignore")


_SHEET_SAMPLE_ROWS = 20  # rows kept when sampling a large spreadsheet


def _finish(text: str | None) -> str | None:
    """Normalize extractor output: strip + drop empty / 'nothing here' sentinels
    (server/extract emits '[No content extracted]' / '[No text recognized]').
    An '[Error extracting ...]' marker raises, so the error text is never
    indexed as the file's content."""
    text = (text or "").strip()
    if text.startswith("[Error extracting "):
        raise RuntimeError(text)
    if not text or text in {"[No content extracted]", "[No text recognized]"}:
        return None
    return text


def _read_bytes(path: str) -> bytes | None:
    try:
        with open(path, "rb") as f:
            return f.read()
    except OSError:
        return None


def _rows_to_md(header, rows) -> str:
    head = "| " + " | ".join(str(h) for h in header) + " |"
    sep = "| " + " | ".join("---" for _ in header) + " |"
    body = "\n".join("| " + " | ".join(str(c) for c in r) + " |" for r in rows)
    return "\n".join([head, sep, body])


def _sample_large_sheet(path: str, ext: str) -> str | None:
    """Bounded schema + sample for a big spreadsheet — streamed, never loading
    the whole grid into memory and never invoking MarkItDown."""
    try:
        if ext == ".csv":
            import csv

            sample_rows: list = []
            extra = 0
            with open(path, encoding="utf-8", errors="ignore", newline="") as f:
                reader = csv.reader(f)
                for row in reader:
                    if len(sample_rows) < _SHEET_SAMPLE_ROWS + 1:
                        sample_rows.append(row)
                    else:
                        extra += 1
            if not sample_rows:
                return None
            header, sample = sample_rows[0], sample_rows[1:]
            total = len(sample) + extra
            note = (
                f"[Large CSV: {total} data rows x {len(header)} columns; "
                f"showing the first {len(sample)}.]"
            )
            return note + "\n\n" + _rows_to_md(header, sample)
        # xlsx/xls — openpyxl read-only streams rows without loading the workbook.
        import openpyxl

        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
        parts: list[str] = []
        try:
            for ws in wb.worksheets:
                collected: list = []
                for r in ws.iter_rows(values_only=True):
                    collected.append(r)
                    if len(collected) >= _SHEET_SAMPLE_ROWS + 1:
                        break
                if not collected:
                    continue
                header = ["" if c is None else str(c) for c in collected[0]]
                sample = [["" if c is None else str(c) for c in r] for r in collected[1:]]
                parts.append(
                    f"## {ws.title}\n[~{ws.max_row or '?'} rows x "
                    f"{ws.max_column or len(header)} cols; first {len(sample)}]\n\n"
                    + _rows_to_md(header, sample)
                )
        finally:
            wb.close()
        return "\n\n".join(parts) or None
    except Exception as e:  # noqa: BLE001
        log.warning("Large-sheet sampling failed for %s: %s", path, e)
        return None


def _convert_doc(path: str, ext: str, base: str) -> str | None:
    raw = _read_bytes(path)
    if raw is None:
        return None
    try:
        from server.extract import convert_document

        return _finish(_DATA_URI_RE.sub("[image]", convert_document(raw, ext, base) or ""))
    except Exception as e:  # noqa: BLE001 — one bad file must not abort the build
        log.warning("Index extraction failed for %s: %s", base, e)
        return None


def _ocr_doc(path: str, base: str) -> str | None:
    raw = _read_bytes(path)
    if raw is None:
        return None
    try:
        from server.extract import ocr_image_bytes

        return _finish(ocr_image_bytes(raw))
    except Exception as e:  # noqa: BLE001
        log.warning("Index OCR failed for %s: %s", base, e)
        return None


def _media_doc(path: str, ext: str, base: str) -> str | None:
    raw = _read_bytes(path)
    if raw is None:
        return None
    try:
        from server.extract.media import extract_media

        text, _frames = extract_media(raw, ext, base)  # index wants text only
        return _finish(text)
    except Exception as e:  # noqa: BLE001
        log.warning("Index media extraction failed for %s: %s", base, e)
        return None


def _extract_text(path: str, ext: str, rel: str) -> str | None:
    """Turn any indexable file into text, by type.

    - text/code → decode directly.
    - spreadsheets → small ones via convert_document; large ones via a bounded,
      streamed schema+sample (no full load, no MarkItDown).
    - rich docs (pdf/docx/pptx/html/epub…) → convert_document (MarkItDown + PDF OCR).
    - images → OCR (Apple Vision → Haiku).
    - audio/video → read into memory then transcribed locally.
    Returns None when nothing usable comes out (binary, empty, oversized, failed).
    """
    if ext in TEXT_EXTENSIONS:
        return _read_text(path)
    try:
        size = os.path.getsize(path)
    except OSError:
        return None
    base = os.path.basename(rel)

    if ext in SHEET_EXTENSIONS:
        if size > SHEET_MAX_FILE_BYTES:
            log.info("Index: skipping oversized sheet (%d bytes): %s", size, rel)
            return None
        if size > MAX_FILE_BYTES:  # large → streamed sample
            return _finish(_sample_large_sheet(path, ext))
        if ext == ".csv":  # small CSV → fast direct read
            return _read_text(path)
        return _convert_doc(path, ext, base)  # small xlsx/xls
    if ext in MEDIA_EXTENSIONS:
        if size > MEDIA_MAX_FILE_BYTES:
            log.info("Index: skipping oversized media (%d bytes): %s", size, rel)
            return None
        return _media_doc(path, ext, base)
    if ext in IMAGE_EXTENSIONS:
        if size > RICH_MAX_FILE_BYTES:
            log.info("Index: skipping oversized image (%d bytes): %s", size, rel)
            return None
        return _ocr_doc(path, base)
    # Other rich docs (pdf/docx/pptx/html/epub).
    if size > RICH_MAX_FILE_BYTES:
        log.info("Index: skipping oversized file (%d bytes): %s", size, rel)
        return None
    return _convert_doc(path, ext, base)


def build(ws_path: str, progress=None) -> dict:
    """Incrementally (re)index ``ws_path``. Returns final stats, or
    ``{"skipped": "already building"}`` when a build of it already runs.

    ``progress(done, total, current_path)`` is called as files are processed.
    """
    ws_root = build_state.ws_root(ws_path)
    if not build_state.claim(ws_root):
        return {"skipped": "already building"}
    return _run_claimed_build(ws_path, ws_root, progress)


def start_build(ws_path: str) -> bool:
    """Claim the workspace and build it in a daemon thread (a full index can
    take minutes). False when a build of it already runs."""
    ws_root = build_state.ws_root(ws_path)
    if not build_state.claim(ws_root):
        return False

    def _run() -> None:
        try:
            _run_claimed_build(ws_path, ws_root, None)
        except Exception as e:  # noqa: BLE001 - recorded in build_state for the UI
            log.error("Index build failed for %s: %s", ws_path, e)

    threading.Thread(target=_run, daemon=True, name="index-build").start()
    return True


def _run_claimed_build(ws_path: str, ws_root: str, progress) -> dict:
    """Run a build its caller claimed, recording progress and the outcome."""

    def _progress(done: int, total: int, current: str) -> None:
        build_state.note(ws_root, done=done, total=total, current=current)
        if progress is not None:
            progress(done, total, current)

    try:
        stats = _build_claimed(ws_path, ws_root, _progress)
    except BaseException as e:
        build_state.note(ws_root, building=False, error=str(e) or type(e).__name__)
        raise
    build_state.note(ws_root, building=False, error=None)
    return stats


def _build_claimed(ws_path: str, ws_root: str, progress) -> dict:
    # Walk first: a folder that cannot be read fails the build here, before
    # any write to its index (and before an index is made for it).
    unreadable: list[str] = []
    candidates = list(_iter_files(ws_root, unreadable))
    manifest = store.get_manifest(ws_path)
    # Record the workspace path up front so even an interrupted build is
    # discoverable by list_indexed_workspaces / the scheduler / migration.
    # last_indexed_at is only written on completion (below) — an index with no
    # last_indexed_at is one that never finished.
    store.set_meta(ws_path, workspace=ws_root)
    # Cleared when the build was claimed (build_state.claim), not here: a
    # cancel that landed since then must stop this build.
    cancel = build_state.cancel_event(ws_root)
    total = len(candidates)
    seen: set[str] = set()
    removed: list[str] = []
    changed = 0
    cancelled = False
    # Read this workspace's typed-relations setting once per build (enabled +
    # which engine: cloud Haiku or an on-device model). Local mode skips the Haiku
    # passes here, once, for every pass below.
    _ws_settings = wssettings.settings_for_build(ws_path)
    _tr = _ws_settings["typed_relations"]
    typed_rel = _tr["enabled"]
    typed_engine = _tr["engine"]
    _desc = _ws_settings["entity_descriptions"]
    # Contextual chunk headers prepended before embedding (point: metadata in the
    # embedding). A change to the mode (e.g. off -> filename) must re-embed even
    # unchanged files, so detect it against the mode used at the last build.
    _cc = _ws_settings["chunk_context"]
    cc_mode = _cc["mode"]
    cc_engine = _cc["engine"]
    # Which on-device NER model runs (gliner default / gliner2). The entity label
    # set (business docs vs source code) is picked per file from its extension
    # inside the loop below, so mixed folders tag each file with the right labels.
    ner_model = _ws_settings.get("ner_model", "gliner")
    # No context_mode stamp counts as "off": those chunks were embedded
    # header-less, so choosing filename/llm must re-embed them.
    _prev_meta = store.get_meta(ws_path)
    _prev_cc = _prev_meta.get("context_mode") or "off"
    force_ctx_reembed = _prev_cc != cc_mode
    # Files a Local-mode build indexed with a per-file LLM pass skipped (no
    # AI-written chunk header, no typed relations): the index stamps record
    # the folder's choice, so the cheap gate alone would never redo them.
    # They are redone by the first build that runs the pass again.
    _stored = wssettings.get_settings(ws_path)
    _skipped = {
        p for p in wssettings.LLM_PASSES if _stored[p]["engine"] != _ws_settings[p]["engine"]
    }
    ctx_pass_skipped = cc_mode == "llm" and "chunk_context" in _skipped
    rel_pass_skipped = typed_rel and "typed_relations" in _skipped
    owed = {p: set(v) for p, v in (_prev_meta.get("local_skipped") or {}).items()}
    redo: set[str] = set()
    if cc_mode == "llm" and cc_engine != wssettings.SKIP_ENGINE:
        redo |= owed.get("chunk_context", set())
    if typed_rel and typed_engine != wssettings.SKIP_ENGINE:
        redo |= owed.get("typed_relations", set())

    def _note_passes(rel: str, *, indexed: bool) -> None:
        """Record which skipped passes ``rel`` still owes after this build."""
        for p, skipped in (
            ("chunk_context", ctx_pass_skipped),
            ("typed_relations", rel_pass_skipped),
        ):
            if indexed and skipped:
                owed.setdefault(p, set()).add(rel)
            else:
                owed.get(p, set()).discard(rel)

    try:
        for i, (ap, rel) in enumerate(candidates):
            if cancel.is_set():
                cancelled = True
                break
            seen.add(rel)
            if progress:
                progress(i, total, rel)
            try:
                st = os.stat(ap)
            except OSError:
                continue
            prev = manifest.get(rel)
            # Cheap gate: unchanged size + mtime → skip without hashing. Bypassed
            # when the contextual-header mode changed (every file must re-embed)
            # and for a file that still owes a pass Local mode skipped.
            reindex = force_ctx_reembed or rel in redo
            if not reindex and prev and prev["size"] == st.st_size and prev["mtime"] == st.st_mtime:
                continue
            h = _file_hash(ap)
            if not reindex and prev and prev["hash"] == h:
                store.touch_file(ws_path, rel, st.st_size, st.st_mtime)
                continue
            ext = os.path.splitext(rel)[1].lower()
            # Auto-pick the entity label set from the file type: source code gets
            # the code labels, everything else the business set (no user choice).
            entity_labels = labels_for_profile(profile_for_ext(ext))
            fmeta = {"hash": h, "size": st.st_size, "mtime": st.st_mtime}
            text = _extract_text(ap, ext, rel)
            chunks = chunk_text(text) if text is not None else []
            if not chunks:
                # Record an empty manifest entry (0 chunks) so the cheap gate
                # skips this file next run instead of re-extracting/re-OCR'ing
                # it on every daily refresh forever.
                store.replace_file(ws_path, rel, fmeta, [])
                _note_passes(rel, indexed=False)
                continue
            ctxs = _chunk_contexts(ws_root, rel, text, chunks, cc_mode, cc_engine)
            # For heading-structured docs, fold each chunk's section breadcrumb into
            # its embedding input (embedding-only — stored text and line anchors are
            # untouched), so a section carries its document context ("Overview >
            # Q3 results") into the vector.
            heading_doc = ext in _HEADING_DOC_EXTS
            embed_inputs = []
            for cx, c in zip(ctxs, chunks, strict=False):
                bc = section_path(text, c["start_line"]) if heading_doc else ""
                header = "\n".join(part for part in (cx, f"Section: {bc}" if bc else "") if part)
                embed_inputs.append(f"{header}\n\n{c['text']}" if header else c["text"])
            vecs = embedder.embed_documents(embed_inputs)
            # Structured-data files stay searchable but are not entity-mined:
            # their keys are schema, not graph entities, and are the top junk
            # source. (Content is still embedded + BM25-indexed below.)
            skip_ner = ext in DATA_EXTENSIONS
            records = []
            for c, v in zip(chunks, vecs, strict=False):
                records.append(
                    {
                        "start_line": c["start_line"],
                        "end_line": c["end_line"],
                        "text": c["text"],
                        "vec": v,
                        "entities": (
                            []
                            if skip_ner
                            else extractor.extract_entities(
                                c["text"], labels=entity_labels, ner_model=ner_model
                            )
                        ),
                    }
                )
            store.replace_file(ws_path, rel, fmeta, records)
            if typed_rel:
                names = [e["name"] for rec in records for e in rec.get("entities", [])]
                # The relation engine is chosen independently of the entity model:
                # "gliner2" extracts relations natively (one local model pass, no
                # LLM); "haiku"/"local" use the LLM engine. So a workspace can pair
                # GLiNER2 entities with an LLM's richer relations, or go fully local.
                if typed_engine == "gliner2":
                    rels = extractor.extract_relations_gliner2(text, names, labels=entity_labels)
                else:
                    rels = relations.extract_relations(text, names, typed_engine)
                # Node-id-keyed store (survives entity merges, assistant-queryable
                # via GraphQuery). Attach a verbatim evidence line so
                # each fact cites the exact lines via the #wsfile &L anchor.
                facts = []
                for s, t, ty, sc in rels:
                    sl, el, ev = relstore.evidence_line(text, s, t)
                    facts.append(
                        {
                            "source": s,
                            "target": t,
                            "predicate": ty,
                            "strength": sc,
                            "evidence": ev,
                            "start_line": sl,
                            "end_line": el,
                        }
                    )
                relstore.set_file_relations_v2(ws_path, rel, facts)
            _note_passes(rel, indexed=True)
            changed += 1

        # On cancel we stopped mid-walk, so `seen` is incomplete — skip the
        # deletion pass (it would wrongly drop unvisited files) and the
        # completion stamp (the index is partial). Whatever was indexed stays.
        if not cancelled:
            # A file under a subfolder the walk could not list was not seen
            # because it was not looked at: it stays in the index.
            kept = tuple(d + os.sep for d in unreadable)
            removed = [p for p in set(manifest) - seen if not p.startswith(kept)]
            for gone in removed:
                store.delete_file(ws_path, gone)
                _note_passes(gone, indexed=False)
            # Collapse case/spacing/punctuation variants of the same entity into
            # one node so the graph shows one bubble per person/topic.
            store.dedupe_entities(ws_path)
            # Score every entity for salience (name shape x GLiNER confidence x
            # IDF, with a boilerplate-hub cap) so junk is downweighted in the
            # graph hop and graph views instead of hard-deleted.
            salience.recompute(ws_path)
            # Optional: one LLM description per canonical entity (off by default).
            # Runs after dedup so each canonical node is described exactly once.
            if _desc["enabled"]:
                _items = store.entities_for_description(ws_path)
                store.set_node_descriptions(
                    ws_path, descriptions.describe_entities(_items, _desc["engine"])
                )
            from server.infrastructure.model_mode import resolve_backend

            _embed_backend = resolve_backend("embed")
            # Stamp the ACTUAL embed model for the backend that built this index,
            # not a hardcoded Qwen3 id: a Cohere-built index must record the Cohere
            # model, else meta and the stats "embed_model" misreport how the stored
            # vectors were produced.
            embed_model = COHERE_EMBED_MODEL_ID if _embed_backend == "cohere" else EMBED_MODEL
            store.set_meta(
                ws_path,
                last_indexed_at=datetime.now(UTC).isoformat(),
                embed_model=embed_model,
                workspace=ws_root,
                context_mode=cc_mode,
            )
        # Kept on a cancel too: the files it did index are what they owe.
        store.set_meta(ws_path, local_skipped={p: sorted(v) for p, v in owed.items() if v})
    finally:
        # Free the heavy models — an index run shouldn't hold RAM afterward.
        embedder.unload()
        extractor.unload()
        from . import reranker

        reranker.unload()  # no-op if a chat turn never warmed it

    s = store.stats(ws_path)
    s["changed_files"] = changed
    s["removed_files"] = len(removed)
    s["unreadable_dirs"] = sorted(unreadable)
    s["cancelled"] = cancelled
    log.info(
        "Index build for %s: %d files, %d chunks (%d changed)%s",
        ws_root,
        s["files"],
        s["chunks"],
        changed,
        " [cancelled]" if cancelled else "",
    )
    return s


def _chunk_contexts(
    ws_root: str, rel: str, doc_text: str, chunks: list[dict], mode: str, engine: str
) -> list[str]:
    """One context header per chunk, per the folder's chunk_context mode:
    - "off"      → no header (embed bare content)
    - "filename" → the file path (free, offline): puts "buddy" from buddy.json
                   into the embedding even when the content never says it
    - "llm"      → an LLM situating line per chunk (contextualize module)
    """
    header = f"File: {os.path.basename(ws_root)}/{rel}"
    if mode == "filename":
        return [header] * len(chunks)
    if mode == "llm":
        # Fall back to the filename header for any chunk the LLM couldn't
        # contextualize (offline, model not downloaded, parse failure) — so "llm"
        # is never WORSE than "filename", just richer when it works.
        llm = contextualize.contextualize_chunks(
            f"{os.path.basename(ws_root)}/{rel}", doc_text, [c["text"] for c in chunks], engine
        )
        return [c or header for c in llm]
    return [""] * len(chunks)


def query(ws_path: str, text: str, k: int = 8, graph_hop: bool = True) -> dict:
    """Retrieve for a question: dense vector top-k, the BM25 keyword top-k, and
    one GraphRAG hop — returned SEPARATELY so the caller fuses them.

    Returns ``{matches, keyword, related, dense_error}``: ``matches`` are dense (cosine-
    ranked) chunks, ``keyword`` are BM25 chunks (each with ``_bm25``; gated by
    the ``rag_hybrid_search`` flag) catching exact terms — filenames, ids, codes
    — that dense embeddings miss, and ``related`` are the entity-graph hop off
    the dense matches. They're kept apart so a multi-index caller can fuse the
    dense lists globally (cosine is comparable) rather than per-index by rank.
    ``dense_error`` is the reason the dense leg could not run, or "".
    """
    from server.infrastructure.feature_flags import is_enabled

    t0 = time.time()
    qv = embedder.embed_query(text)
    dense_error = ""
    try:
        matches = store.search(ws_path, qv, k=k)
    except RuntimeError as e:
        # An index from an older build can hold unusable vectors (see
        # store.base). The keyword and entity legs still work, so the folder
        # keeps grounding on them; the caller reports the dense failure.
        matches = []
        dense_error = str(e)
        log.warning("Dense search failed for %s: %s", ws_path, e)
    keyword: list[dict] = []
    if is_enabled("rag_hybrid_search"):
        try:
            keyword = store.fts_search(ws_path, text, k=k)
        except Exception as e:  # noqa: BLE001 — keyword leg is best-effort
            log.warning("Keyword (BM25) search failed for %s: %s", ws_path, e)
    related = []
    if graph_hop and matches:
        related = store.expand(ws_path, [m["chunk_id"] for m in matches], limit=max(2, k // 2))
    log.info(
        "Index query %r → %d dense, %d keyword, %d related in %.2fs",
        text[:60],
        len(matches),
        len(keyword),
        len(related),
        time.time() - t0,
    )
    return {"matches": matches, "keyword": keyword, "related": related, "dense_error": dense_error}


# Grounding excerpt budget. Matches get a near-full chunk (chunks are bounded
# at ~CHUNK_MAX_TOKENS, ≈1.5K chars) so the model can answer straight from the
# index instead of re-opening files; the graph-hop "related" passages are
# supporting context, so they get a shorter excerpt.
_GROUND_MATCH_CHARS = 1500
_GROUND_RELATED_CHARS = 600
# Max chunks any single file may contribute to the grounding block (matches AND
# graph-hop related combined), so one large document (e.g. a 300-chunk book)
# can't monopolise the slots and crowd out the small-but-relevant file (e.g. a
# 7-chunk CV). The cross-index candidate pool backfills the freed slots.
_GROUND_PER_DOC_CAP = 3
# Auto-merge (parent-document retrieval): once a document has a chunk in the top
# matches, pull in its OTHER chunks so a small, focused file grounds in full
# (e.g. a CV's complete employment history, not just its header). Gated so a
# large document (a 300-chunk book) is NEVER whole-merged, and bounded by a
# global budget so a few small docs can't blow up the context either.
_AUTOMERGE_MAX_DOC_CHUNKS = 12  # only whole-merge docs with <= this many chunks
_AUTOMERGE_BUDGET = 10  # max sibling chunks added across all docs


def message_text(m: dict) -> str:
    """Plain text of a chat message whose ``content`` may be a string OR a list
    of content blocks (tool_use / tool_result / image, as the backend stores
    multi-turn tool history). Returns only the text-block text; non-text content
    contributes nothing rather than crashing a naive ``.strip()``."""
    c = m.get("content")
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        return " ".join(
            b.get("text", "") for b in c if isinstance(b, dict) and b.get("type") == "text"
        )
    return ""


def build_context_query(question: str, history: list[dict] | None, max_chars: int = 600) -> str:
    """Tier 1 contextualization: fold the most recent turn(s) into the retrieval
    query so a follow-up like "what about Ada?" still carries the prior intent
    ("jobs and durations"). Pure string work — no LLM, no added latency. Returns
    ``question`` unchanged when there's no usable history."""
    if not history:
        return question
    recent: list[str] = []
    for m in reversed(history):
        if m.get("role") in ("user", "assistant"):
            content = message_text(m).strip()
            if content:
                recent.append(content[:300])
        if len(recent) >= 2:
            break
    if not recent:
        return question
    recent.reverse()
    # Prior turns as supporting context, current question last (the dominant
    # signal), the whole thing capped so context can't drown the question.
    return f"{' '.join(recent)[:max_chars]} {question}".strip()


def _rrf_fuse(ranked_lists: list[list[dict]], rrf_k: int = 60) -> list[dict]:
    """Reciprocal-rank fusion of several cosine-ranked match lists into one
    ranking. Rank-based, so it's robust to the different score scales of two
    queries (raw vs contextualized); each chunk keeps its best cosine as the
    displayed score and is ordered by summed reciprocal rank."""
    fused: dict[tuple, dict] = {}
    for lst in ranked_lists:
        for rank, m in enumerate(lst, start=1):
            key = (m.get("_abs"), m.get("start_line"), m.get("end_line"))
            entry = fused.get(key)
            contrib = 1.0 / (rrf_k + rank)
            if entry is None:
                fused[key] = {"m": m, "rrf": contrib, "cos": float(m.get("score", 0.0))}
            else:
                entry["rrf"] += contrib
                entry["cos"] = max(entry["cos"], float(m.get("score", 0.0)))
    out: list[dict] = []
    for entry in sorted(fused.values(), key=lambda e: e["rrf"], reverse=True):
        m = dict(entry["m"])
        m["score"] = entry["cos"]
        out.append(m)
    return out


def retrieve_grounding(
    index_paths: list[str],
    question: str,
    k: int = 12,
    *,
    extra_queries: list[str] | None = None,
    forced: bool = False,
) -> tuple[str, dict]:
    """Search the given indexed workspaces and return a cited Markdown context
    block (or '' if nothing) and its meta. Used to ground a chat answer when the user has
    selected indexes to search.

    Retrieves for ``question`` plus any ``extra_queries`` (e.g. a
    conversation-contextualized variant) and fuses the rankings with reciprocal
    rank fusion, so a follow-up recalls the right passages without one noisy
    query dominating. Includes the top vector matches AND the GraphRAG hop
    (chunks linked through shared entities), with near-full-chunk excerpts, and
    instructs the model to answer from these passages rather than re-reading the
    files. Source links use absolute paths so they reveal in Finder regardless
    of which workspace is connected.

    The second value is ``{folders, passages, sources,
    best_score, dense_muted, dense_errors}``, where ``sources`` lists every injected passage
    with its retrieval provenance (``kind``: keyword / semantic / entity /
    related, plus entity-name chips) — the payload behind the chat's "Answer
    sources" surface.

    ``forced`` marks an explicit @index turn. UNforced (automatic) grounding is
    self-muting: when the best dense cosine stays under the per-backend
    on-topic floor, the dense leg and its graph-hop expansion are dropped
    entirely — only exact keyword and entity-name hits may still ground, and
    with none of those the turn injects nothing. Forced turns keep the loose
    noise floor."""
    queries = [question]
    for q in extra_queries or []:
        if q and q.strip() and q not in queries:
            queries.append(q)

    # Resolve the distinct, indexed roots once (shared by every query).
    seen_roots: set[str] = set()
    valid_roots: list[tuple[str, str]] = []
    for p in index_paths:
        if not p:
            continue
        root = os.path.normpath(os.path.abspath(os.path.expanduser(p)))
        if root in seen_roots or not paths.is_indexed(p):
            continue
        seen_roots.add(root)
        valid_roots.append((p, root))

    # Per-backend cosine floor: score distributions differ across embedders.
    from server.infrastructure.model_mode import resolve_backend

    _embed_backend = resolve_backend("embed")
    ground_floor = GROUND_SCORE_FLOORS[_embed_backend]

    # Dedup on the FULL normalized text (not a prefix): a duplicate file is
    # byte-identical so it collapses, while two distinct invoices that merely
    # share a letterhead/header differ later in the body and are both kept.
    def _text_key(m: dict) -> str:
        return " ".join((m.get("text") or "").split()).lower()

    def _key(m: dict) -> tuple:
        return (m.get("_abs"), m.get("start_line"), m.get("end_line"))

    related: list[dict] = []
    searched_roots: set[str] = set()
    # Folders whose dense leg could not run (unusable vectors from an older
    # build): they still ground on keywords and entities.
    dense_errors: dict[str, str] = {}
    # Which retrieval legs surfaced each chunk (by file+line key), and the
    # query-named entities that anchored it. Feeds the per-passage "sources"
    # meta so the UI can say HOW each passage got here — matched words
    # (keyword), similar meaning (dense), or an entity link — not just that it did.
    legs_by_key: dict[tuple, set] = {}
    ent_names_by_key: dict[tuple, list] = {}

    on_topic_floor = GROUND_ON_TOPIC_FLOORS[_embed_backend]
    best_dense = 0.0  # best raw cosine seen across queries/indexes (pre-floor)

    # Per query, build THREE global lists (across all indexes): the dense list,
    # cosine-sorted (cosine is comparable across indexes, so this is a true
    # global ranking — no per-index rank democracy), the keyword/BM25 list, and
    # the entity leg. They fuse by reciprocal rank below — AFTER the auto-mute
    # decision, which needs the best dense score across every query first.
    def _legs_for_query(q: str) -> tuple[list[dict], list[dict], list[dict]]:
        nonlocal best_dense
        dense: list[dict] = []
        kw: list[dict] = []
        ent: list[dict] = []
        # The keyword/BM25 leg is exempt from the cosine floor by design, so a
        # stopword-ish query ("hey") that literally appears in some old document
        # would always ride it into grounding. Only let the leg contribute when
        # the query carries at least one content-bearing word.
        kw_ok = has_content_word(q)
        for p, root in valid_roots:
            try:
                # graph_hop=False: expansion happens below, from seeds that
                # actually cleared the floors — never from raw top-k noise.
                res = query(p, q, k=k, graph_hop=False)
            except Exception as e:  # noqa: BLE001 — one bad index shouldn't break the turn
                log.warning("Grounding query failed for %s: %s", p, e)
                continue
            searched_roots.add(root)
            if res["dense_error"]:
                dense_errors[root] = res["dense_error"]
            for m in res.get("matches", []):
                m = dict(m)
                m["_abs"] = os.path.join(root, m["path"])
                m["_ws"] = p
                dense.append(m)
            if kw_ok:
                for m in res.get("keyword", []):
                    m = dict(m)
                    m["_abs"] = os.path.join(root, m["path"])
                    m["_ws"] = p
                    kw.append(m)
            try:  # entity-linking leg: chunks anchored to salient entities named in q
                for m in salience.entity_leg(p, q, k=k):
                    m = dict(m)
                    m["_abs"] = os.path.join(root, m["path"])
                    m["_ws"] = p
                    ent.append(m)
            except Exception as e:  # noqa: BLE001 — best-effort, never break the turn
                log.warning("Entity-link leg failed for %s: %s", p, e)
        # Global dense ranking: cosine-sorted, sub-floor noise dropped. The floor
        # is the max of the absolute per-backend floor and a relative guard
        # (GROUND_REL_FLOOR x the top score), which adapts to per-query spread so
        # a weak tail below half the best match's relevance can't dilute grounding.
        dense.sort(key=lambda m: m.get("score", 0.0), reverse=True)
        top = dense[0].get("score", 0.0) if dense else 0.0
        best_dense = max(best_dense, top)
        floor = max(ground_floor, GROUND_REL_FLOOR * top) if top > 0 else ground_floor
        dense = [m for m in dense if m.get("score", 0.0) >= floor]
        # Keyword (BM25, more-negative = better) and entity legs are exempt from the
        # cosine floor — surfacing exact-term and entity-anchored hits is their job.
        kw.sort(key=lambda m: m.get("_bm25", 0.0))
        ent.sort(key=lambda m: m.get("_ent", 0.0), reverse=True)
        return dense, kw, ent

    leg_sets = [_legs_for_query(q) for q in queries]
    folders_searched = len(searched_roots)

    # ── Auto-grounding self-mute ──────────────────────────────────────────────
    # Dense cosine is the topicality judge: top-k nearest ALWAYS returns
    # something, so on an unforced turn whose best match stays under the
    # on-topic floor the corpus simply doesn't cover the question — drop the
    # dense leg instead of injecting the least-off-topic chunks. The literal
    # legs stay: an identifier (keyword/BM25) or an entity name the corpus
    # genuinely contains still grounds. @index keeps the aggressive behavior;
    # the user explicitly asked for a search.
    dense_muted = not forced and best_dense < on_topic_floor
    if dense_muted:
        leg_sets = [([], kw, ent) for (_dense, kw, ent) in leg_sets]
        log.info(
            "Auto-grounding muted the dense leg: best cosine %.3f under the %.2f on-topic floor",
            best_dense,
            on_topic_floor,
        )

    # Graph hop, from the primary query's surviving dense seeds only. On auto
    # turns seeds must additionally clear the on-topic floor — a weak seed's
    # entity neighborhood is noise squared. Expanding from the raw pre-floor
    # top-k would drag off-topic "related" passages into the prompt.
    seed_floor = ground_floor if forced else on_topic_floor
    if leg_sets:
        seeds_by_ws: dict[str, list[int]] = {}
        for m in leg_sets[0][0]:
            if m.get("score", 0.0) >= seed_floor and m.get("chunk_id") is not None:
                seeds_by_ws.setdefault(m["_ws"], []).append(m["chunk_id"])
        for ws, ids in seeds_by_ws.items():
            root = os.path.normpath(os.path.abspath(os.path.expanduser(ws)))
            try:
                for r in store.expand(ws, ids, limit=max(2, k // 2)):
                    r = dict(r)
                    r["_abs"] = os.path.join(root, r["path"])
                    r["_ws"] = ws
                    related.append(r)
            except Exception as e:  # noqa: BLE001 — the hop is best-effort
                log.warning("Graph hop failed for %s: %s", ws, e)

    # Leg attribution and fusion — after the mute decision, so a dropped leg
    # never claims a chunk it no longer carries.
    per_query: list[list[dict]] = []
    for dense, kw, ent in leg_sets:
        for lst, leg in ((dense, "semantic"), (kw, "keyword"), (ent, "entity")):
            for m in lst:
                legs_by_key.setdefault(_key(m), set()).add(leg)
        for m in ent:
            hits = ent_names_by_key.setdefault(_key(m), [])
            hits.extend(n for n in (m.get("_ent_names") or []) if n not in hits)
        legs = [lst for lst in (dense, kw, ent) if lst]
        if len(legs) > 1:
            per_query.append(_rrf_fuse(legs))
        elif legs:
            per_query.append(legs[0])
    if not per_query:
        matches: list[dict] = []
    elif len(per_query) == 1:
        matches = per_query[0]
    else:
        matches = _rrf_fuse(per_query)

    # Optional cross-encoder rerank (behind the rag_reranker flag): reorder the
    # top fused candidates by judging each (question, passage) pair directly,
    # BEFORE the per-doc cap + top-k cut. The passage carries the filename so a
    # keyword/filename hit isn't demoted by content the reranker can't tie to the
    # query. Best-effort: keeps the fused order if the model is absent or fails.
    if matches:
        from server.infrastructure.feature_flags import is_enabled

        if is_enabled("rag_reranker"):
            from server.index import reranker

            head = matches[:RERANK_CANDIDATES]
            passages = [
                f"File: {os.path.basename(m.get('path', ''))}\n{m.get('text', '')}" for m in head
            ]
            scores = reranker.rerank(question, passages)
            if scores and len(scores) == len(head):
                head = [
                    m
                    for m, _ in sorted(
                        zip(head, scores, strict=False), key=lambda x: x[1], reverse=True
                    )
                ]
                matches = head + matches[RERANK_CANDIDATES:]

    # Collapse duplicate passages (byte-identical text) and cap per-document so
    # one large file can't monopolise the slots; preserves the (fused) rank order.
    deduped: list[dict] = []
    seen_text: set[str] = set()
    per_doc: dict[str, int] = {}
    for m in matches:
        tk = _text_key(m)
        if tk in seen_text:
            continue
        doc = m.get("_abs") or m.get("path")
        if per_doc.get(doc, 0) >= _GROUND_PER_DOC_CAP:
            continue
        seen_text.add(tk)
        per_doc[doc] = per_doc.get(doc, 0) + 1
        deduped.append(m)
        if len(deduped) >= k:
            break
    matches = deduped

    if not matches:
        return "", {
            "folders": folders_searched,
            "passages": 0,
            "sources": [],
            "best_score": round(best_dense, 3),
            "dense_muted": dense_muted,
            "dense_errors": dense_errors,
        }

    # Auto-merge (parent-document retrieval): when a SMALL, focused document has
    # a chunk among the top matches, splice in its remaining chunks right after
    # that chunk — so a CV's full employment history (not just its header) or a
    # contract's full terms ground the answer instead of forcing a file read.
    # Large documents (books) are gated out, and a global budget bounds growth.
    present = {_key(m) for m in matches}
    expanded_docs: set[str] = set()
    budget = _AUTOMERGE_BUDGET
    merged: list[dict] = []
    for m in matches:
        merged.append(m)
        doc_abs, ws = m.get("_abs"), m.get("_ws")
        if not doc_abs or not ws or doc_abs in expanded_docs or budget <= 0:
            continue
        expanded_docs.add(doc_abs)
        try:
            siblings = store.chunks_for_file(ws, m["path"])
        except Exception as e:  # noqa: BLE001 — auto-merge is best-effort
            log.warning("Auto-merge failed for %s: %s", m.get("path"), e)
            continue
        if len(siblings) > _AUTOMERGE_MAX_DOC_CHUNKS:
            continue  # large document (e.g. a book) — never whole-merge
        root = os.path.normpath(os.path.abspath(os.path.expanduser(ws)))
        for s in sorted(siblings, key=lambda x: x.get("start_line", 0)):
            if budget <= 0:
                break
            s = dict(s)
            s["_abs"] = os.path.join(root, s["path"])
            s["_ws"] = ws
            if _key(s) in present:
                continue
            present.add(_key(s))
            seen_text.add(_text_key(s))  # preserve byte-identical-text dedup vs the related section
            # An auto-merged sibling wasn't retrieved itself; it rode in on the
            # seed chunk's match, so it inherits the seed's leg attribution.
            legs_by_key.setdefault(_key(s), legs_by_key.get(_key(m), {"semantic"}))
            merged.append(s)
            per_doc[doc_abs] = per_doc.get(doc_abs, 0) + 1  # keep related from re-adding this doc
            budget -= 1
    matches = merged

    # Dedup the graph-hop passages against the matches (and each other) by
    # file+line range AND by normalized text, so neither the same chunk nor a
    # byte-identical copy from a duplicate file (e.g. "invoice.pdf" and
    # "invoice (1).pdf") reappears as supporting context.
    chosen = {_key(m) for m in matches}
    related_uniq: list[dict] = []
    # Rank by the salience/IDF-weighted graph score (the shared-entity count only
    # breaks ties) so a link through a rare, discriminative entity outranks one
    # through a common word.
    for r in sorted(
        related,
        key=lambda r: (r.get("graph_score", 0.0), r.get("shared_entities", 0)),
        reverse=True,
    ):
        rk = _key(r)
        tk = _text_key(r)
        if rk in chosen or tk in seen_text:
            continue
        # Share the per-document budget with matches: a large book whose chunks
        # are entity-linked to each other must not flood the related section.
        doc = r.get("_abs") or r.get("path")
        if per_doc.get(doc, 0) >= _GROUND_PER_DOC_CAP:
            continue
        chosen.add(rk)
        seen_text.add(tk)
        per_doc[doc] = per_doc.get(doc, 0) + 1
        related_uniq.append(r)
    related_uniq = related_uniq[: max(2, k // 2)]

    def _fmt(m: dict, max_chars: int) -> str:
        link = citation_link(m["path"], m["start_line"], m["end_line"], m["_abs"])
        snippet = " ".join((m.get("text") or "").split())[:max_chars]
        return f"{link}\n   {snippet}"

    out = [
        "[Workspace index context for this question. These passages were "
        "retrieved automatically from a semantic index of the user's files and "
        "may be irrelevant. If they do not relate to the user's message, ignore "
        "them entirely, respond to the message normally, and do not cite them "
        "or add a Sources section. When they are relevant, treat them as the "
        "source of truth and answer directly from them, citing the source links "
        "you rely on by copying them exactly as given (including the "
        "#wsfile=...&L=start-end fragment, which opens the file at the cited "
        "lines), and end your answer with a 'Sources' section: a short list "
        "with one such link per line for every file you drew on. Only fall back "
        "to other tools if these passages are genuinely insufficient to answer; "
        "do not re-read files the index already covers.]",
        "",
    ]
    for i, m in enumerate(matches, 1):
        out.append(f"{i}. {_fmt(m, _GROUND_MATCH_CHARS)}")
    if related_uniq:
        out.append("")
        out.append("Related passages (linked through shared entities):")
        for m in related_uniq:
            out.append(f"- {_fmt(m, _GROUND_RELATED_CHARS)}")
    text = "\n".join(out)

    # Structured per-passage provenance, mirroring the grounding block: one
    # entry per injected passage with HOW it was retrieved. Persisted per
    # answer so the chat's grounding chip can show the passages behind it.
    def _kind(m: dict) -> str:
        lg = legs_by_key.get(_key(m)) or set()
        if "keyword" in lg:
            return "keyword"
        if "semantic" in lg:
            return "semantic"
        return "entity" if "entity" in lg else "semantic"

    def _source(m: dict, kind: str, entities: list | None) -> dict:
        return {
            "path": m.get("path"),
            "abs": m.get("_abs"),
            "ws": m.get("_ws"),
            "start_line": m.get("start_line"),
            "end_line": m.get("end_line"),
            "kind": kind,
            "entities": entities or [],
            "snippet": " ".join((m.get("text") or "").split())[:240],
        }

    sources = [_source(m, _kind(m), ent_names_by_key.get(_key(m))) for m in matches]
    sources += [_source(r, "related", r.get("shared_entity_names")) for r in related_uniq]
    return text, {
        "folders": folders_searched,
        "passages": len(matches),
        "sources": sources,
        "best_score": round(best_dense, 3),
        "dense_muted": dense_muted,
        "dense_errors": dense_errors,
    }

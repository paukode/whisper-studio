"""The relationship pass of an index build: the typed facts of one file.

A build with relationship mapping on runs the pass for every file it indexes,
and for every unchanged file that no engine has mapped yet (mapping was off
when the file was indexed, or Local mode skipped the Haiku pass). The second
case reads the text the index holds, so an unchanged file is not read again
and not embedded again. The pass records its engine on the file
(``files.relations``), which is how the next build knows the file is done.
A pass whose engine could not answer (a failed call, a model that is not
downloaded) records nothing, so the next build does the pass again.
"""

from __future__ import annotations

import os

from . import extractor, relations, relstore, store
from .config import labels_for_profile, profile_for_ext


def map_file(ws_path: str, rel: str, text: str, names: list[str], engine: str) -> bool:
    """Extract the typed facts of one file with ``engine``, store them in place
    of the file's earlier facts, and record the engine on the file. False when
    the engine could not answer: the facts and the record stay as they are.

    ``names`` are the file's entity names. The relation engine is chosen
    independently of the entity model: "gliner2" extracts relations natively
    (one local model pass, no LLM), every other engine is an LLM
    (``relations.extract_relations``). So a workspace can pair GLiNER2 entities
    with an LLM's richer relations, or go fully local."""
    if engine == "gliner2":
        ext = os.path.splitext(rel)[1].lower()
        labels = labels_for_profile(profile_for_ext(ext))
        rels = extractor.extract_relations_gliner2(text, names, labels=labels)
    else:
        rels = relations.extract_relations(text, names, engine)
    if rels is None:
        return False
    # Node-id-keyed store (survives entity merges, assistant-queryable via
    # GraphQuery). Attach a verbatim evidence line so each fact cites the
    # exact lines via the #wsfile &L anchor.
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
    store.mark_relations(ws_path, rel, engine)
    return True


def backfill(ws_path: str, rel: str, engine: str) -> bool:
    """Run the pass for a file the index already holds, from its stored text
    and entities. False when the engine could not answer."""
    text, names = store.indexed_document(ws_path, rel)
    return map_file(ws_path, rel, text, names, engine)

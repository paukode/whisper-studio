"""Typed relationship extraction (optional, per-workspace setting).

For each changed file, ask an LLM to extract typed entity-to-entity relations
(works_at, depends_on, ...) from the file text given its already-extracted
entities. The engine is chosen per workspace in that folder's menu and passed to
``extract_relations(..., engine=...)``:
  - "haiku": Bedrock Claude Haiku (cloud; needs AWS creds; never in Local mode,
    where the pass does not run and the file stays unmapped).
  - "local" (follow the installed on-device model, engines.resolve_local_model)
    or a specific on-device model key.
Endpoints are validated against the known entity list so the LLM can't invent
nodes. A pass that fails does not break indexing: it returns None, which is not
the empty list of a pass that ran and found nothing, so the build does not
record the file as mapped and the next build does the pass again.
"""

import json
import logging
import re

from .config import TYPED_RELATIONS_MAX_CHARS, TYPED_RELATIONS_MAX_ENTITIES
from .relations_vocab import canonicalize_predicate, prompt_block
from .store.entities import _norm_entity

log = logging.getLogger("whisper-studio")

_SYSTEM = (
    "From the TEXT, extract typed relationships between the listed ENTITIES. "
    'Return ONLY a JSON array of objects {"source": str, "target": str, '
    '"type": str, "strength": int}. source and target must be EXACTLY two of the '
    "listed entities. type MUST be one of these predicates (source -> target "
    "direction as described); choose the closest one and always use the canonical "
    "direction:\n" + prompt_block() + "\n"
    "If A employs B, output works_at with source B and target A. If A manages B, "
    "output reports_to with source B and target A. Use related_to ONLY when a "
    "clearly stated connection fits none of the others. strength is your confidence "
    "from 1 (weak/implied) to 5 (explicitly stated). The TEXT may be in Polish; keep "
    "entity spellings as listed but always use the English predicates above. "
    "Include only relationships clearly stated in the text. No prose, no markdown fence."
)


def extract_relations(
    text: str, entity_names: list[str], engine: str = "haiku"
) -> list[tuple[str, str, str, float]] | None:
    """Return ``[(source, target, type, score)]`` with endpoints drawn from
    ``entity_names`` (canonical spelling) and ``score`` the 1–5 strength. Empty
    when there are fewer than two entities or the text states no relation.
    None when the engine could not answer (a failed call, a local model that
    is not downloaded, Haiku refused in Local mode): the pass did not run. ``engine`` is the
    per-workspace choice: "haiku" (cloud) or an on-device model key (see
    ``engines.resolve_local_model``); anything else extracts nothing."""
    from . import engines as _engines

    names = [n for n in dict.fromkeys(entity_names) if n][:TYPED_RELATIONS_MAX_ENTITIES]
    if len(names) < 2 or not (text or "").strip():
        return []
    user = f"ENTITIES:\n{', '.join(names)}\n\nTEXT:\n{text[:TYPED_RELATIONS_MAX_CHARS]}"
    local_key = _engines.resolve_local_model(engine)
    if local_key:
        return _extract_via_local(user, names, local_key)
    if engine == "haiku":
        from server.infrastructure.cloud_guard import cloud_allowed

        if not cloud_allowed():
            # Local mode never calls Bedrock; the build already skips this pass
            # (wssettings.settings_for_build), and a direct caller does too.
            # None, not []: the pass did not run, so the file stays unmapped
            # and a later build in cloud mode maps it.
            log.debug("typed relations: Local mode, Haiku engine skipped")
            return None
        return _extract_via_haiku(user, names)
    return []  # "none" / unknown — nothing to extract


def _extract_via_haiku(user: str, names: list[str]) -> list[tuple[str, str, str, float]] | None:
    """Cloud path: Bedrock Claude Haiku. None when the call cannot be made or fails."""
    try:
        from server.chat.infra import _get_bedrock_client, _get_chat_models

        model_id = _get_chat_models().get("haiku")
        if not model_id:
            log.warning("typed-relation extraction (haiku): no Haiku model configured")
            return None
        client = _get_bedrock_client()
        body = json.dumps(
            {
                "anthropic_version": "bedrock-2023-05-31",
                "max_tokens": 1500,
                "system": _SYSTEM,
                "messages": [{"role": "user", "content": user}],
            }
        )
        from server.costs.calls import invoke_claude

        payload = invoke_claude(client, model_id=model_id, body=body, source="index")
        out = "".join(
            b.get("text", "") for b in payload.get("content", []) if b.get("type") == "text"
        )
        return parse_relations(out, names)
    except Exception as e:
        log.warning("typed-relation extraction (haiku) failed: %s", e)
        return None


def _extract_via_local(
    user: str, names: list[str], model_key: str
) -> list[tuple[str, str, str, float]] | None:
    """On-device path: the chosen local model via llama.cpp. Generation is
    serialised on the single model executor (shared with chat), so this also
    makes indexing noticeably slower than the cloud path — the trade for
    keeping file contents on the device. None when the model is not
    downloaded or the call fails."""
    try:
        from server.local import runtime as local_rt

        if not local_rt.is_downloaded(model_key):
            log.warning(
                "typed-relation local engine: %s not downloaded; skipping relations",
                model_key,
            )
            return None
        out = local_rt.complete(model_key, _SYSTEM, user, max_tokens=1500)
        return parse_relations(out, names)
    except Exception as e:
        log.warning("typed-relation extraction (local) failed: %s", e)
        return None


def parse_relations(out_text: str, entity_names: list[str]) -> list[tuple[str, str, str, float]]:
    """Parse the LLM's JSON array into ``(source, target, type, score)`` tuples.

    Keeps only relations whose endpoints match a known entity (through the
    dedupe normaliser ``store.entities._norm_entity``, so case, spacing,
    possessive and punctuation variants match; mapped back to canonical spelling) AND whose predicate maps onto the closed
    vocabulary — an exact predicate is kept, a known synonym is remapped (swapping
    source/target when it inverts the relation), and anything else is dropped
    rather than kept as noise. ``score`` is the 1–5 strength (default 3.0)."""
    m = re.search(r"\[.*\]", out_text or "", re.DOTALL)
    if not m:
        return []
    try:
        arr = json.loads(m.group())
    except Exception:
        return []
    by_norm = {_norm_entity(n): n for n in entity_names}
    by_norm.pop("", None)  # an empty span never matches a name
    rels: list[tuple[str, str, str, float]] = []
    seen = set()
    for item in arr if isinstance(arr, list) else []:
        if not isinstance(item, dict):
            continue
        s = by_norm.get(_norm_entity(str(item.get("source", ""))))
        t = by_norm.get(_norm_entity(str(item.get("target", ""))))
        mapped = canonicalize_predicate(str(item.get("type", "")))
        try:
            score = max(1.0, min(float(item.get("strength", 3)), 5.0))
        except (TypeError, ValueError):
            score = 3.0
        if not (s and t and mapped) or s == t:
            continue
        ty, swap = mapped
        if swap:
            s, t = t, s
        if (s, t, ty) not in seen:
            seen.add((s, t, ty))
            rels.append((s, t, ty, score))
    return rels

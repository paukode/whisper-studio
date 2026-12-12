"""Per-model effort-level catalogue and label↔API mapping.

Single source of truth for which effort levels each model exposes and how
each friendly label maps to the Bedrock ``output_config.effort`` value.

Effort is the adaptive-reasoning depth knob. On Bedrock the request carries
``thinking: {"type": "adaptive"}`` plus ``output_config: {"effort": <api>}``.
Models without effort support (Haiku up to 4.5) send neither — ``thinking`` is omitted.

The thinking level and workflow orchestration are two separate settings.
The ladder holds real reasoning rungs only. Ultracode is an on/off switch
(the config key ``ultracode``, the chat body field ``ultracode``,
``TurnContext.ultracode``): when it is on, the turn gets the Workflow tools
and the directive (``build_system_prompt(ultracode=...)``) at whatever
thinking level the turn runs at. It is never an effort label.

Two independent properties decide what a model offers:

* the **reasoning ladder** (``effort_tier``): which raw ``output_config.effort``
  values the provider accepts for this model;
* **orchestration support** (``supports_ultracode``, read through
  :func:`can_orchestrate`): whether the model can write and drive a workflow
  script, so whether the Ultracode switch has an effect for it.
"""

from __future__ import annotations

import re

# Friendly labels in intensity order (low → highest).
EFFORT_ORDER = ["none", "low", "medium", "high", "extra", "max"]

# The raw reasoning ladder each tier exposes.
EFFORT_TIERS = {
    "full": ["low", "medium", "high", "extra", "max"],
    "standard": ["low", "medium", "high", "max"],
    # OpenAI-on-Bedrock (GPT-6). GPT-6.2 Astra and Sol have no "none" rung:
    # bedrock-mantle rejects reasoning.effort "none" for them with
    # unsupported_value (verified live 2026-11-24; accepted values are
    # low/medium/high/xhigh/max). Every GPT id gets this ladder; "none" was
    # never probed on GPT-6.3 Astra, GPT-6.1 Terra or GPT-6 Luna.
    "openai6": ["low", "medium", "high", "max"],
    "none": [],
}

# Tiers whose models can orchestrate a workflow unless config says otherwise.
# A model outside these can still opt in with an explicit ``supports_ultracode``
# in its config entry.
_ULTRACODE_TIERS = {"full", "openai6"}

# Friendly label → Bedrock output_config.effort value.
_LABEL_TO_API = {
    "none": "none",
    "low": "low",
    "medium": "medium",
    "high": "high",
    "extra": "xhigh",
    "max": "max",
}

# Aliases accepted from places that speak the raw wire vocabulary rather than
# the app's labels — notably workflow scripts, whose documented `effort` option
# used the Claude Code names. Mapped onto app labels so one vocabulary reaches
# the providers.
_LABEL_ALIASES = {"xhigh": "extra", "minimal": "low", "none": "none"}

# What a fresh install starts at; after that the composer saves the user's pick
# into effort_level (src/stores/settingsStore.ts setEffortLevel).
DEFAULT_EFFORT = "medium"

_OPUS_RE = re.compile(r"opus(\d+)\.(\d+)$", re.IGNORECASE)
_SONNET_RE = re.compile(r"sonnet(\d+)\.(\d+)$", re.IGNORECASE)
# The Bedrock id's own version, for a key that doesn't carry one. Opus and
# Sonnet ids spell the minor separately ("claude-opus-4-8",
# "claude-sonnet-5-5"), so capture both parts.
_OPUS_ID_VER_RE = re.compile(r"claude-opus-(\d+)(?:-(\d+))?", re.IGNORECASE)
_SONNET_ID_VER_RE = re.compile(r"claude-sonnet-(\d+)(?:-(\d+))?", re.IGNORECASE)
# The first Sonnet this app offers the xhigh rung on; the app keeps Sonnet 5
# on the standard ladder.
_SONNET_FULL_FROM = (5, 5)
# Haiku ids carry the version too ("claude-haiku-5-5",
# "claude-haiku-4-5-20251001-v1:0"). Haiku 5.5 is the first Haiku with
# adaptive thinking and effort (low to max, probed live 2026-11-16); earlier
# Haiku rejects output_config.effort.
_HAIKU_ID_VER_RE = re.compile(r"claude-haiku-(\d+)-(\d+)", re.IGNORECASE)
_HAIKU_EFFORT_FROM = (5, 5)


def haiku_has_effort(model_id: str) -> bool:
    """True for a Haiku id from 5.5 on: it thinks adaptively, takes effort,
    has a 128K output ceiling, and thinks by default when a request says
    nothing about thinking."""
    m = _HAIKU_ID_VER_RE.search(model_id or "")
    return bool(m) and (int(m.group(1)), int(m.group(2))) >= _HAIKU_EFFORT_FROM


def quiet_call_fields(model_id: str) -> dict:
    """Body fields that keep a short internal call (classifier,
    title, OCR) from thinking.

    Haiku 5.5 thinks by default. On a call with a small max_tokens that
    thinking is billed against the limit and comes back as the first content
    block, so the reply is cut off or missing (measured 2026-11-16: a
    100-token classifier call stopped at max_tokens, a 10-token one returned
    no text). It accepts thinking "disabled", which restores the plain reply
    earlier Haiku gave. Other models get nothing: the ones that think by
    default reject "disabled"."""
    return {"thinking": {"type": "disabled"}} if haiku_has_effort(model_id) else {}


def infer_effort_tier(key: str, model_id: str = "") -> str:
    """Infer a model's raw reasoning ladder when the entry does not declare one.

    full:     Opus 4.8 and up, Sonnet 5.5 and up, Haiku 5.5 and up, and
              Fable (low to max, including the xhigh rung)
    standard: Sonnet up to 5 and Opus 4.0 to 4.7 (low/medium/high/max)
    none:     Haiku up to 4.5 (no effort/thinking)

    Reads the config key first, then falls back to the Bedrock model id, so a
    renamed or dotless entry ("my-opus", "opus5") keeps the ladder of the
    model it actually points at instead of silently degrading to standard and
    losing its top rung.
    """
    k = key.lower()
    if "haiku" in k:
        # The key carries no version ("haiku"), so the id decides.
        return "full" if haiku_has_effort(model_id) else "none"
    if "fable" in k:
        return "full"
    m = _OPUS_RE.match(k)
    if m and (int(m.group(1)), int(m.group(2))) >= (4, 8):
        return "full"
    m = _SONNET_RE.match(k)
    if m and (int(m.group(1)), int(m.group(2))) >= _SONNET_FULL_FROM:
        return "full"

    mid = (model_id or "").lower()
    if mid:
        if "haiku" in mid:
            return "full" if haiku_has_effort(mid) else "none"
        if "fable" in mid:
            return "full"
        m = _OPUS_ID_VER_RE.search(mid)
        if m and (int(m.group(1)), int(m.group(2) or 0)) >= (4, 8):
            return "full"
        m = _SONNET_ID_VER_RE.search(mid)
        if m and (int(m.group(1)), int(m.group(2) or 0)) >= _SONNET_FULL_FROM:
            return "full"
    return "standard"


def effort_tier_for(meta: dict | None, key: str) -> str:
    """This model's raw reasoning ladder name. Explicit config wins, then the
    key, then the Bedrock id (see infer_effort_tier)."""
    meta = meta or {}
    return meta.get("effort_tier") or infer_effort_tier(key, str(meta.get("id") or ""))


def infer_supports_ultracode(meta: dict | None, key: str) -> bool:
    """Whether a model can drive workflow orchestration, when its config entry
    does not say: every model on an orchestration-capable ladder."""
    return effort_tier_for(meta, key) in _ULTRACODE_TIERS


def supports_ultracode(meta: dict | None, key: str) -> bool:
    """What the model's entry says about workflow orchestration. An explicit
    ``supports_ultracode`` in the model metadata wins; otherwise inferred.
    This is the entry's own statement only: :func:`can_orchestrate` is the
    answer a turn and the model list use."""
    declared = (meta or {}).get("supports_ultracode")
    if declared is not None:
        return bool(declared)
    return infer_supports_ultracode(meta, key)


def can_orchestrate(meta: dict | None, key: str) -> bool:
    """Whether the Ultracode switch has an effect for this model.

    True only when all three hold: the entry supports orchestration
    (:func:`supports_ultracode`), the model is not on-device, and the model
    has a reasoning ladder. An on-device turn has no directive and no Workflow
    tools, and a model with no ladder (Haiku up to 4.5) cannot drive a
    script, so an explicit ``supports_ultracode: true`` on either changes
    nothing.
    """
    meta = meta or {}
    if meta.get("is_local"):
        return False
    return supports_ultracode(meta, key) and bool(effort_levels_for(meta, key))


def effort_levels_for(meta: dict | None, key: str) -> list[str]:
    """Allowed effort labels for a model: its raw ladder, real rungs only.
    An on-device model's ladder is its thinking levels, read from its own
    chat template (server/local/thinking.py)."""
    if (meta or {}).get("is_local"):
        from server.local.thinking import levels_for

        return levels_for(key)
    tier = effort_tier_for(meta, key)
    return list(EFFORT_TIERS.get(tier, EFFORT_TIERS["standard"]))


def clamp_effort(level: str, allowed: list[str]) -> str | None:
    """Clamp ``level`` to the nearest allowed label at or below it (matching
    Claude Code's own fallback rule). Returns ``None`` when the model has no
    effort support (empty ``allowed``). A level that thinks never clamps to
    ``none``: on a ladder of only ``none`` and ``max`` (an MLX model with no
    thinking cap), ``high`` keeps thinking at ``max``."""
    if not allowed:
        return None
    if level in allowed:
        return level
    try:
        ci = EFFORT_ORDER.index(level)
    except ValueError:
        ci = EFFORT_ORDER.index(DEFAULT_EFFORT)
    best: str | None = None
    for lv in allowed:
        if lv == "none":
            continue
        i = EFFORT_ORDER.index(lv)
        if i <= ci and (best is None or i > EFFORT_ORDER.index(best)):
            best = lv
    if best:
        return best
    thinking = [lv for lv in allowed if lv != "none"]
    return thinking[0] if thinking else allowed[0]


def resolve_effort(meta: dict | None, key: str, requested: str | None) -> str | None:
    """The one call every entry point should make: normalize a requested label
    and clamp it to what THIS model supports.

    ``None`` means the model has no effort support and must send neither
    ``thinking`` nor ``output_config`` (Haiku). Chat turns, subagents, workflow
    children, cron and headless runs all resolve through here so a session's
    effort survives every hop at the highest level each model can honour.
    """
    return clamp_effort(normalize_effort(requested), effort_levels_for(meta, key))


def cap_effort(level: str | None, cap: str) -> str:
    """``level``, or ``cap`` when ``level`` is above it or not given. An agent
    type with a cap (explore) thinks at most at that level, whatever the
    chat's level. The model's own ladder still applies after this
    (resolve_effort)."""
    if level is None:
        return cap
    level = normalize_effort(level)
    return cap if EFFORT_ORDER.index(level) > EFFORT_ORDER.index(cap) else level


def default_effort_for(meta: dict | None, key: str) -> str:
    """The default effort label for a model (DEFAULT_EFFORT, clamped to what
    the model supports). Falls back to DEFAULT_EFFORT for effort-less models.
    An on-device model that can think starts at its own default level,
    clamped to its ladder (an MLX model with only off and max starts at max)."""
    allowed = effort_levels_for(meta, key)
    if (meta or {}).get("is_local") and allowed:
        from server.local.thinking import DEFAULT_LEVEL

        return clamp_effort(DEFAULT_LEVEL, allowed) or DEFAULT_LEVEL
    return clamp_effort(DEFAULT_EFFORT, allowed) or DEFAULT_EFFORT


def api_effort_for(level: str) -> str:
    """Map a friendly label to the Bedrock ``output_config.effort`` value.

    The label is a rung of the model's own ladder by the time it gets here
    (:func:`resolve_effort` clamps it), so the map needs no model metadata.
    """
    return _LABEL_TO_API.get(level, "high")


def known_effort_label(value: str | None) -> str | None:
    """The app label for a name a caller supplied, or ``None`` if it is not a
    label or a known raw alias.

    Unlike :func:`normalize_effort` this does NOT coerce garbage to the
    default: callers that have a better fallback (an inherited level, say),
    or that refuse an unknown label (:func:`unknown_effort_message`), need to
    tell "the caller asked for something else" apart from "the caller asked
    for nonsense"."""
    v = str(value or "").strip().lower()
    if v in EFFORT_ORDER:
        return v
    return _LABEL_ALIASES.get(v)


def unknown_effort_message(value) -> str | None:
    """The refusal text for an effort label a client sent, or ``None`` when
    the value is absent (``None`` or empty) or is a label the app knows.

    A route that takes a label from a client answers 400 with this text: an
    unknown label is refused, not run at the default level without a word."""
    if value is None or value == "":
        return None
    if isinstance(value, str) and known_effort_label(value) is not None:
        return None
    return f'"{value}" is not a thinking level. The levels are: {", ".join(EFFORT_ORDER)}.'


def normalize_effort(level: str | None) -> str:
    """Map a raw wire alias (``'xhigh'``) onto its app label and any unknown
    value onto DEFAULT_EFFORT, so downstream code never sees a provider-specific
    or unknown value. It knows exactly the names :func:`known_effort_label`
    knows, so a label a route accepted is never coerced here."""
    return known_effort_label(level) or DEFAULT_EFFORT

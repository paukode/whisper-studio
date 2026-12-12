"""The model settings of one chat session: its model, its cloud thinking
level, its on-device thinking level and its Ultracode switch.

Each session owns its settings, as in Claude Code: a change in one session
never changes another, a turn of it that runs, waits on a card or is started
by the app included. They are stored in the session's metadata line as
``modelSettings`` (server/infrastructure/session_store.py), with the keys
``model``, ``effortLevel``, ``localThinkingLevel`` and ``ultracode``. A
missing key is unset.

The stores of the latest pick (the client's selected model and on-device
level, config ``effort_level`` and ``ultracode``) only seed a new session,
and they are the last fallback of a turn whose session and body leave a
setting unset (``requested_*`` below).

Three writes reach the settings:

- a client save (PUT /api/sessions/{id} and the unload beacon) fills the
  keys the stored session lacks and never overwrites one (``filled``). A
  session saved before sessions had settings takes the latest pick this way
  at its next use. A save that only fills never moves ``updated_at``;
- PATCH /api/sessions/{id}/settings, the picker of the session, sets the
  keys it names (``checked`` then ``merged``), and moves nothing else;
- a branch copies them, and a portable export carries them.
"""

from __future__ import annotations

import logging

from server.infrastructure import session_store

log = logging.getLogger("whisper-studio")

KEYS = tuple(session_store.MODEL_SETTINGS_TYPES)


def _local_levels() -> tuple[str, ...]:
    """The on-device thinking levels (server/local/thinking.py)."""
    from server.local.thinking import LEVELS

    return LEVELS


def refusal(key: str, value) -> str | None:
    """Why ``value`` cannot be the setting ``key``, or None when it can."""
    from server.infrastructure.effort import known_effort_label, unknown_effort_message

    if key == "model":
        if isinstance(value, str) and value.strip():
            return None
        return "model must be the key of a chat model (a string that is not empty)."
    if key == "effortLevel":
        if not isinstance(value, str) or not value:
            return "effortLevel must be a thinking level (a string)."
        if known_effort_label(value) is None:
            return unknown_effort_message(value)
        return None
    if key == "localThinkingLevel":
        levels = _local_levels()
        if isinstance(value, str) and value in levels:
            return None
        return f'"{value}" is not an on-device thinking level. The levels are: {", ".join(levels)}.'
    if key == "ultracode":
        return None if isinstance(value, bool) else "ultracode must be true or false."
    return f'"{key}" is not a model setting. The settings are: {", ".join(KEYS)}.'


def _clean(key: str, value):
    """The value as it is stored: the app label of a cloud level (a raw alias
    such as "xhigh" becomes "extra"), a model key without outer spaces."""
    from server.infrastructure.effort import known_effort_label

    if key == "effortLevel":
        return known_effort_label(value)
    if key == "model":
        return value.strip()
    return value


def checked(body) -> tuple[dict, str | None]:
    """The settings of a PATCH body, or the reason it is refused. Every key
    must be a model setting with a valid value, and the body must name at
    least one."""
    if not isinstance(body, dict):
        return {}, "The settings must be a JSON object."
    if not body:
        return {}, "No settings given. The settings are: " + ", ".join(KEYS) + "."
    out = {}
    for key, value in body.items():
        reason = refusal(key, value)
        if reason:
            return {}, reason
        out[key] = _clean(key, value)
    return out, None


def valid(value) -> dict:
    """The valid keys of ``value``, cleaned; the others are dropped. For data
    that is not refused as a whole when one key is bad: a client save and
    an imported export."""
    if not isinstance(value, dict):
        return {}
    return {
        key: _clean(key, value[key])
        for key in KEYS
        if key in value and refusal(key, value[key]) is None
    }


def filled(stored: dict, given) -> dict | None:
    """The stored settings with each valid key of ``given`` that they lack,
    or None when ``given`` adds nothing. A stored key is never overwritten:
    a save sent before a picker change (PATCH) cannot bring the old value
    back."""
    extra = {k: v for k, v in valid(given).items() if k not in stored}
    return {**stored, **extra} if extra else None


def merged(stored: dict, given: dict) -> dict | None:
    """The stored settings with the keys of ``given`` (already ``checked``)
    set, or None when that changes nothing."""
    out = {**stored, **given}
    return None if out == stored else out


def stored(session_id: str) -> dict:
    """The stored settings of a session, read from its metadata line only.
    Empty when the session is not stored or its file cannot be read: the
    caller then takes the latest pick."""
    try:
        meta = session_store.stored_meta(session_id)
    except (OSError, session_store.SessionFileError):
        log.warning("session settings: the file of %s is not readable", session_id, exc_info=True)
        return {}
    return dict(meta.model_settings) if meta is not None else {}


def level_for(settings: dict, *, on_device: bool) -> str | None:
    """The session's thinking level for a model: the on-device level for an
    on-device model, the cloud level for any other. None when unset."""
    return settings.get("localThinkingLevel" if on_device else "effortLevel")


# ── a turn's settings: the body, then the session, then the latest pick ──────


def requested_model(body: dict, settings: dict, default: str | None) -> str | None:
    """The model a turn asks for: the body's, then the session's, then
    ``default`` (the mode's default chat model)."""
    return body.get("model") or settings.get("model") or default


def requested_level(
    body: dict, settings: dict, *, on_device: bool, latched: str | None, default: str
) -> str:
    """The thinking level a turn asks for, before the model's ladder clamps
    it: the body's, then the session's level for this kind of model, then
    the latched config ``effort_level``, then the model's own default."""
    return (
        body.get("effort_level") or level_for(settings, on_device=on_device) or latched or default
    )


def requested_ultracode(body: dict, settings: dict, latched) -> bool:
    """The Ultracode switch a turn asks for. A key in the body wins, an
    explicit false included, then the session's switch, then the latched
    config value. Only the JSON value true is on."""
    if "ultracode" in body:
        return body.get("ultracode") is True
    if "ultracode" in settings:
        return settings["ultracode"] is True
    return latched is True

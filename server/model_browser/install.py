"""Install or remove a browsed GGUF or MLX model as a config-driven local chat model.

A browser install writes exactly the same ``chat_models`` dict entry a user
would add by hand
(server/local/registry.py), into the USER layer (``config.user.json``), then
enqueues the download through the existing models-manager queue. Nothing
downstream is new, the registry merges the entry in, the models catalog derives
a download row from the registry, the composer picker's live refresh shows it,
and load-on-use goes through ``llama-server`` unchanged.

Two hard-won rules from the config machinery are load-bearing here:
  * the entry MUST be written into ``chat_models`` as a DICT, never into the
    derived ``chat_model_meta``, the normalizer rebuilds meta from chat_models
    on every load and would clobber a meta-only entry;
  * the merge must READ the raw USER layer (``_load_user_config``) and write it
    back via ``save_config``, so other user entries survive. It must NOT go
    through ``PUT /api/config``, which replaces ``chat_models`` wholesale.
"""

from __future__ import annotations

import logging
import re

from server.infrastructure import config as config_mod
from server.model_browser import compat

log = logging.getLogger("whisper-studio")

# Context-window default, floor and cap (see resolve_ctx). 32768 is the
# default and the floor for an explicit request: the full tool pool alone
# renders ~17.2K tokens, so a 16K window rejects the first tool-using turn. A
# header context is capped at 32768 (a smaller one is kept as the model's
# real window) so a 256K-capable model still loads on an 18GB Mac; a power
# user can raise ``ctx`` in config or with the chat-input slider.
DEFAULT_CTX = 32768
CTX_CAP = 32768


def _slug(text: str) -> str:
    """Lowercase, dash-separated, filesystem/id-safe slug."""
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def _key_part(text: str) -> str:
    """Lowercase, underscore-separated fragment for a registry/config key."""
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")


def registry_key(repo_id: str, quant: str) -> str:
    """A unique, collision-proof config/registry key for (repo, quant). The
    ``local_`` prefix keeps it clearly on-device and away from the static
    catalog keys (whisper/parakeet/…) and the recommended ``local_gemma`` key."""
    return f"local_{_key_part(repo_id)}__{_key_part(quant)}"


def _model_id(repo_id: str, quant: str) -> str:
    """The picker/runtime sentinel id. MUST start with ``local:``, cloud-path
    code branches on that prefix before any Bedrock call."""
    return f"local:{_slug(repo_id)}-{_slug(quant)}"


def _dir_name(repo_id: str) -> str:
    """The models/ subdirectory for this repo. Recognizable (mirrors the repo
    id) and filesystem-safe. Quants of one repo share the dir and differ by
    filename, the models-manager delete already handles that shared-dir case."""
    return re.sub(r"[^A-Za-z0-9._-]+", "_", repo_id.replace("/", "__"))


def resolve_ctx(requested: int | None, header_ctx: int | None) -> int:
    """The ``ctx`` to write: an explicit request wins (still floored at the 32K
    minimum); otherwise the GGUF header context, capped so it loads on this
    hardware; otherwise the 32K default."""
    if requested:
        return max(DEFAULT_CTX, int(requested))
    if header_ctx:
        return min(int(header_ctx), CTX_CAP)
    return DEFAULT_CTX


def build_entry(
    repo_id: str,
    filename: str,
    quant: str,
    label: str | None,
    n_ctx: int | None,
    header_ctx: int | None,
    mmproj: str | None = None,
) -> tuple[str, dict]:
    """(key, chat_models entry) for a browsed model, the exact hand-config shape.

    ``mmproj`` is the repo's vision projector (compat.pick_mmproj), or None. An
    entry with one is downloaded with it and served with ``--mmproj``; whether
    the model then sees images is read from the running server
    (server/local/vision.py).

    Defaults, all overridable in the config editor afterwards:
      * ``supports_tools`` True only at or above ``AGENTIC_MIN_PARAMS_B`` (or when
        the name carries no size), the tool loop rides on llama-server
        ``--jinja``, which these instruct families support, but a model too small
        to drive it emits raw JSON into the chat instead of a parsed call.

    Thinking needs no flag: the composer offers it for every model whose chat
    template has a thinking mode (server/local/thinking.py), on at max.
    """
    key = registry_key(repo_id, quant)
    entry = {
        "id": _model_id(repo_id, quant),
        "label": label or f"{repo_id.split('/')[-1]} {quant} (Local)",
        "is_local": True,
        "supports_tools": compat.is_agentic_capable(repo_id, filename),
        "repo_id": repo_id,
        "filename": filename,
        "dir": _dir_name(repo_id),
        "ctx": resolve_ctx(n_ctx, header_ctx),
    }
    if mmproj:
        entry["mmproj"] = mmproj
    return key, entry


def build_mlx_entry(
    repo_id: str,
    label: str | None,
    n_ctx: int | None,
    header_ctx: int | None = None,
) -> tuple[str, dict]:
    """(key, chat_models entry) for a browsed MLX model.

    Mirrors build_entry with the format differences: ``engine: "mlx"``, no
    ``filename`` (the weights are a whole-repo snapshot), and the quant tag
    comes from the repo name (an MLX repo IS one quant). Same capability
    defaults, all overridable in the config editor afterwards. ``header_ctx``
    is the model's real window from its config.json (max_position_embeddings),
    fed through the same resolve_ctx policy as a GGUF header.

    The dir gets an ``__mlx`` suffix so it can never collide with the GGUF
    lane's dir for the same repo, MLX deletes remove the WHOLE directory (no
    per-file guard is possible for a snapshot), so a shared dir would put the
    other entry's weights at risk.
    """
    quant = compat.parse_mlx_quant(repo_id) or "mlx"
    key = registry_key(repo_id, quant)
    entry = {
        "id": _model_id(repo_id, quant),
        "label": label or f"{repo_id.split('/')[-1]} (Local MLX)",
        "is_local": True,
        "engine": "mlx",
        "supports_tools": compat.is_agentic_capable(repo_id),
        "repo_id": repo_id,
        "dir": f"{_dir_name(repo_id)}__mlx",
        "ctx": resolve_ctx(n_ctx, header_ctx),
    }
    return key, entry


@config_mod.edits_user_config
def write_entry(key: str, entry: dict) -> None:
    """Merge ONE entry into the USER layer's ``chat_models`` and persist.

    Reads the raw user layer (rich shape preserved), adds/overrides just this
    key, writes back atomically. Other user entries are untouched.
    """
    raw = config_mod._load_user_config()
    chat_models = raw.get("chat_models")
    if not isinstance(chat_models, dict):
        chat_models = {}
    chat_models[key] = entry
    raw["chat_models"] = chat_models
    config_mod.save_config(raw)
    log.info("Model browser installed %s (%s) into the user config.", key, entry.get("repo_id"))


def is_local_model(key: str) -> bool:
    """Whether ``key`` is an on-device model in the effective catalog (installed
    or a downloaded recommendation). Local models are always fully deletable and
    re-downloadable from Discover, so "Remove from list" deletes them outright;
    Bedrock models use the recoverable ``chat_models_disabled`` hide-list."""
    from server.local.registry import local_models

    if key in local_models():
        return True
    meta = config_mod.load_config().get("chat_model_meta") or {}
    return isinstance(meta.get(key), dict) and bool(meta[key].get("is_local"))


def build_recommended_entry(key: str, mmproj: str | None = None) -> tuple[str, dict]:
    """(key, chat_models entry) for a curated Discover recommendation. Keyed by
    its canonical registry key (``local_gemma`` etc.) so the summarization
    defaults that reference that key keep working once it is installed. Raises
    KeyError for an unknown recommendation key."""
    from server.local.registry import RECOMMENDED_LOCAL_MODELS

    rec = RECOMMENDED_LOCAL_MODELS[key]
    entry = {
        "id": rec["id"],
        "label": rec.get("label") or key,
        "is_local": True,
        "supports_tools": bool(rec.get("supports_tools", True)),
        "repo_id": rec["repo_id"],
        "filename": rec["filename"],
        "dir": rec["dir"],
        "ctx": int(rec.get("ctx") or 32768),
    }
    if mmproj:
        entry["mmproj"] = mmproj
    return key, entry


@config_mod.edits_user_config
def adopt_local_summary_llm() -> bool:
    """After the user installs their first local chat model, point summary_llm
    at the active on-device model, but only while they are still on the untouched
    ``backends.summary_llm`` == "haiku" default a fresh install ships.

    A fresh install seeds ``model_mode`` "local" with that cloud summary_llm
    (``FIRST_RUN_USER_CONFIG`` in server/infrastructure/config.py): the app ships
    no local chat model, so a "local" key would point at nothing. The entry lies
    dormant while the mode is local (``resolve_backend`` hardwires the on-device
    backend there) and goes live the moment the user switches to hybrid, which is
    exactly when a stale "haiku" would quietly send the summarize map step to
    the cloud. So both local and hybrid adopt; a user who explicitly chose "cloud" keeps Haiku.

    Uses the ``"local"`` alias (follow the available on-device model) rather than a
    fixed key, so it stays valid as models are added or removed. Never overrides an
    explicit user choice (a specific key, "none", or cloud mode). Returns
    whether it changed anything."""
    from server.infrastructure.model_mode import current_mode

    if current_mode() not in ("local", "hybrid"):
        return False
    raw = config_mod._load_user_config()
    backends = raw.get("backends")
    if not isinstance(backends, dict) or backends.get("summary_llm") != "haiku":
        return False
    backends["summary_llm"] = "local"
    raw["backends"] = backends
    config_mod.save_config(raw)
    log.info("First local install: summary_llm adopted -> 'local' (follow on-device model).")
    return True


# Set in config.user.json by older versions once they had turned tools off for
# the small models themselves. When it is there, a small model with tools on was
# turned back on by the user (a supported choice), so it is not reported.
_TOOLS_SWEEP_FLAG = "small_model_tools_swept"


def small_models_with_tools() -> list[str]:
    """Keys of on-device models in config.user.json that are below the agentic
    threshold yet still have ``supports_tools`` on. Reads only.

    Installs made before the threshold existed all carry ``supports_tools`` True,
    because that was the hardcoded default, including 1-3B models that answer a
    plain "hey" with a raw JSON tool call. New installs get the right value, and
    startup does not edit the user's file for them, so these are reported instead
    (small_model_tool_notices) and the user decides.
    """
    raw = config_mod._load_user_config()
    if raw.get(_TOOLS_SWEEP_FLAG):
        return []
    chat_models = raw.get("chat_models")
    found: list[str] = []
    if isinstance(chat_models, dict):
        for key, entry in chat_models.items():
            if not isinstance(entry, dict) or not entry.get("is_local"):
                continue
            if not entry.get("supports_tools"):
                continue
            # Judge on the same names the install path judged on. An entry with no
            # repo_id (hand-written, weights resolved another way) is left alone.
            if compat.is_agentic_capable(entry.get("repo_id") or "", entry.get("filename") or ""):
                continue
            found.append(key)
    return found


def small_model_tool_notices() -> list[tuple[str, str]]:
    """(title, message) naming the small_models_with_tools(), for startup."""
    keys = small_models_with_tools()
    if not keys:
        return []
    return [
        (
            "Small models still have tool calling on",
            f"These on-device models in {config_mod.USER_CONFIG_PATH} are under "
            f"{compat.AGENTIC_MIN_PARAMS_B:g}B parameters and have tool calling on: "
            f"{', '.join(keys)}. They may answer a plain message with raw tool-call "
            "JSON. To make them chat-only, set supports_tools to false for them in that "
            "file. If you turned tools on yourself, you can ignore this. The app leaves "
            "your file as it is.",
        )
    ]


@config_mod.edits_user_config
def remove_entry(key: str) -> bool:
    """Drop ``key`` from the USER layer's ``chat_models``, and from the
    ``chat_models_disabled`` hide-list, so a deleted local model leaves no
    trace and a later install starts visible. Returns whether the entry was
    present. Leaves the file minimal (drops an emptied ``chat_models``)."""
    raw = config_mod._load_user_config()
    cm = raw.get("chat_models")
    if not isinstance(cm, dict) or key not in cm:
        return False
    cm.pop(key, None)
    if cm:
        raw["chat_models"] = cm
    else:
        raw.pop("chat_models", None)
    disabled = raw.get("chat_models_disabled")
    if isinstance(disabled, list) and key in disabled:
        raw["chat_models_disabled"] = [k for k in disabled if k != key]
    config_mod.save_config(raw)
    log.info("Model browser removed %s from the user config.", key)
    return True


@config_mod.edits_user_config
def tombstone_entry(key: str) -> bool:
    """Add ``key`` to the USER layer's ``chat_models_disabled`` hide-list so a
    BEDROCK model (no weights, lives in the app-owned catalog) vanishes from the
    list and the composer picker while staying recoverable via Chat model
    visibility. Local models are deleted outright instead (they re-download from
    Discover), so this is Bedrock-only.

    Order-preserving and idempotent, returns whether ``key`` was newly added.
    Writes the same key the visibility toggles use, so both paths stay coherent.
    """
    raw = config_mod._load_user_config()
    disabled_raw = raw.get("chat_models_disabled")
    disabled = (
        [k for k in disabled_raw if isinstance(k, str)] if isinstance(disabled_raw, list) else []
    )
    if key in disabled:
        return False
    disabled.append(key)
    raw["chat_models_disabled"] = disabled
    config_mod.save_config(raw)
    log.info("Model browser tombstoned %s into chat_models_disabled.", key)
    return True

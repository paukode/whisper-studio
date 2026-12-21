"""On-device model metadata and prompts.

The weights themselves live in a llama-server subprocess (see
server/local/llama_server.py); this module owns everything *around* that: the
config-driven registry view, GGUF download/paths, the sticky context-size
request, capability flags, and the local system prompt. Only one model is
resident at a time, matching the memory-constrained on-device build (e.g.
M3/18GB).

The engines (llama-server for GGUF, mlx_lm's server for MLX) serve a model
added to config.user.json through their own templates and tool-call parsers,
and when one is unavailable, local turns fail loudly.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping

from server.infrastructure.paths import models_root

log = logging.getLogger("whisper-studio")

# models/ lives under the app home (WHISPER_HOME in a packaged install, the
# repo root in a dev checkout), alongside the ASR models.
MODELS_DIR = models_root()


# Supported on-device models. Keys are prefixed ``local_`` by convention so they
# read as on-device at a glance; detection itself is registry membership (below),
# not the prefix, so a config-added model does not have to follow it.
# The registry is config-driven, see server/local/registry.py. This module-level
# name is kept as a LIVE VIEW for the many callsites that read it like a dict
# (``key in LOCAL_MODELS``, ``LOCAL_MODELS[key]["ctx"]``, iteration): it resolves
# the effective registry (config entries over recommendations) on every access, so a model added to
# config.user.json is picked up without a restart and without touching this file.
class _LocalModelsView(Mapping):
    """Read-only Mapping over the effective registry (config entries over
    recommendations)."""

    def _resolved(self) -> dict[str, dict]:
        from server.local.registry import local_models

        return local_models()

    def __getitem__(self, key):
        return self._resolved()[key]

    def __iter__(self):
        return iter(self._resolved())

    def __len__(self):
        return len(self._resolved())

    def __repr__(self):  # pragma: no cover - debugging aid
        return f"_LocalModelsView({self._resolved()!r})"


LOCAL_MODELS: Mapping[str, dict] = _LocalModelsView()

# The context window (n_ctx) most recently REQUESTED by an explicit load, i.e.
# the size the user picked in the chat-input context-window slider, which loads
# the model via /api/local-model/load?n_ctx=... . A chat turn only asks that the
# model be resident (n_ctx=None); without remembering the choice here, None
# resolves back to the model default and restarts the server smaller mid-turn, so
# the very next message overflows even though the badge says 32K/64K. Keeping it
# sticky makes None mean "keep whatever the user last asked for". Updated only by
# an explicit request, so a lazy start can never downshift the resident window.
_requested_n_ctx: int | None = None


def requested_n_ctx() -> int | None:
    """The context size the user last explicitly asked for, or None.

    Read by the model server when deciding what window to start at, so the
    chat-input slider survives a lazy start later in the session.
    """
    return _requested_n_ctx


def set_requested_n_ctx(n: int | None) -> None:
    """Record an explicit context-size request (slider / API). Ignores None so a
    lazy load can never clear the user's choice."""
    global _requested_n_ctx
    if n is not None:
        _requested_n_ctx = int(n)


def is_local_model(key: str | None) -> bool:
    return bool(key) and key in LOCAL_MODELS


# All on-device model *ids* (the resolved sentinel, not the key) start with this
# prefix. It is the single discriminator shared cloud-path code uses to stay
# offline for local turns, centralised here so a sentinel change can't silently
# re-enable Bedrock calls in a caller.
_LOCAL_ID_PREFIX = "local:"


def is_local_model_id(model_id: str | None) -> bool:
    """True if a resolved model *id* is an on-device sentinel (``local:...``)."""
    return bool(model_id) and model_id.startswith(_LOCAL_ID_PREFIX)


def key_for_id(model_id: str | None) -> str | None:
    """Resolve a local model *id* (sentinel) back to its registry key, or None.
    Lets cloud-path code that only has the model_id reach the local runtime."""
    if not model_id:
        return None
    for k, m in LOCAL_MODELS.items():
        if m["id"] == model_id:
            return k
    return None


def local_model_meta(key: str) -> dict:
    return LOCAL_MODELS.get(key, {})


def gguf_path(key: str) -> str:
    m = LOCAL_MODELS[key]
    return os.path.join(MODELS_DIR, m["dir"], m["filename"])


def is_mlx_model(key: str | None) -> bool:
    """Whether a registry key is an MLX-format model (engine=mlx)."""
    return is_local_model(key) and LOCAL_MODELS[key].get("engine") == "mlx"


# Written into an MLX model's snapshot dir once the download is COMPLETE.
# A snapshot is a directory of many files with no natural "last file", and
# config.json lands long before the safetensors, so presence of any repo file
# cannot be the installed-sentinel the way the GGUF file itself is. The models
# manager uses the same marker (catalog sentinel_rel).
MLX_COMPLETE_MARKER = ".download_complete"


def mlx_dir(key: str) -> str:
    m = LOCAL_MODELS[key]
    return os.path.join(MODELS_DIR, m["dir"])


def is_downloaded(key: str) -> bool:
    if not is_local_model(key):
        return False
    if is_mlx_model(key):
        return os.path.exists(os.path.join(mlx_dir(key), MLX_COMPLETE_MARKER))
    return os.path.exists(gguf_path(key))


# A model's real maximum context, keyed by registry key -> (mtime, value).
# Reading a GGUF header or an MLX config.json on every /api/models call is
# wasteful and the weights only change on a re-download (which moves the mtime),
# so the first read per file is cached.
_MAX_CTX_CACHE: dict[str, tuple[float, int | None]] = {}


def _gguf_max_ctx(path: str) -> int | None:
    """The context length a GGUF header declares, or None if unreadable."""
    from server.model_browser import gguf_kv

    try:
        with open(path, "rb") as f:
            meta = gguf_kv.read_metadata(f)
    except Exception:  # best effort: a bad header only costs the default
        return None
    arch = meta.get("general.architecture")
    value = meta.get(f"{arch}.context_length") if arch else None
    return int(value) if isinstance(value, int) and value > 0 else None


def _mlx_max_ctx(config_path: str) -> int | None:
    """``max_position_embeddings`` from an MLX snapshot's config.json (top level
    or, for a vision model, under ``text_config``), or None if unreadable."""
    import json

    try:
        with open(config_path, encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        return None
    nested = cfg.get("text_config")
    for src in (cfg, nested if isinstance(nested, dict) else {}):
        value = src.get("max_position_embeddings")
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return int(value)
    return None


def model_max_ctx(key: str | None) -> int | None:
    """The largest context window a downloaded local model supports, read from
    the weights themselves (a GGUF header's ``context_length`` or an MLX
    config.json's ``max_position_embeddings``). None when ``key`` is not a
    downloaded local model or the value cannot be read, so the caller keeps its
    own default. The slider's maximum, so it follows the model instead of a
    fixed cap. Cached per file mtime."""
    if not is_downloaded(key):
        return None
    mlx = is_mlx_model(key)
    try:
        probe = os.path.join(mlx_dir(key), "config.json") if mlx else gguf_path(key)
    except KeyError:
        # A registry entry with no on-disk path (an incomplete or stub entry):
        # the weights cannot be read, so the caller keeps its own default.
        return None
    try:
        mtime = os.path.getmtime(probe)
    except OSError:
        return None
    cached = _MAX_CTX_CACHE.get(key)
    if cached is not None and cached[0] == mtime:
        return cached[1]
    value = _mlx_max_ctx(probe) if mlx else _gguf_max_ctx(probe)
    _MAX_CTX_CACHE[key] = (mtime, value)
    return value


def ensure_downloaded(key: str) -> str:
    """Fetch the weights into models/ if absent, returning the load path.

    GGUF: the file (first shard for a sharded model; every shard is fetched,
    since llama-server needs them all present). MLX: the snapshot directory,
    the whole repo is fetched and a completion marker written last, so a
    half-downloaded snapshot never reads as installed.

    Marked as a fetch in flight for the whole call, so the config/disk sync
    keeps the entry while its file is still arriving (this path runs outside
    the download manager: a chat that loads a missing model, the workspace
    dialog).
    """
    from server.model_browser.disk_sync import fetching

    with fetching(key):
        return _ensure_downloaded(key)


def _ensure_downloaded(key: str) -> str:
    if is_mlx_model(key):
        return _ensure_mlx_downloaded(key)
    from huggingface_hub import hf_hub_download

    m = LOCAL_MODELS[key]
    local_dir = os.path.join(MODELS_DIR, m["dir"])
    # The vision projector first: the weight file is the installed sentinel,
    # so a model never reads as installed while its projector is missing. An
    # entry that gained a projector after its weights landed gets it here too.
    projector = m.get("mmproj")
    if projector and not os.path.exists(os.path.join(local_dir, projector)):
        log.info("Downloading the vision projector %s for %s ...", projector, key)
        hf_hub_download(repo_id=m["repo_id"], filename=projector, local_dir=local_dir)
    path = gguf_path(key)
    if os.path.exists(path):
        # Positive confirmation so "did it download or just load?" is obvious.
        log.info("Local model %s already present at %s, loading from disk.", key, path)
        return path
    from server.model_browser.compat import shard_filenames

    # llama-server is handed the FIRST shard and finds the rest by naming
    # convention, so every shard must be on disk.
    filenames = shard_filenames(m["filename"])
    log.info(
        "Downloading local model %s (%d file(s), first=%s) into %s ...",
        key,
        len(filenames),
        m["filename"],
        MODELS_DIR,
    )
    for fn in filenames:
        hf_hub_download(repo_id=m["repo_id"], filename=fn, local_dir=local_dir)
    log.info("Local model %s download complete.", key)
    return path


def mmproj_path(key: str) -> str | None:
    """The vision projector file of GGUF model ``key`` when its entry names one
    and it is on disk, else None."""
    m = LOCAL_MODELS.get(key) or {}
    projector = m.get("mmproj")
    if not projector or m.get("engine") == "mlx":
        return None
    path = os.path.join(MODELS_DIR, m["dir"], projector)
    return path if os.path.exists(path) else None


def _ensure_mlx_downloaded(key: str) -> str:
    local_dir = mlx_dir(key)
    marker = os.path.join(local_dir, MLX_COMPLETE_MARKER)
    if os.path.exists(marker):
        log.info("Local model %s already present at %s, loading from disk.", key, local_dir)
        return local_dir
    from huggingface_hub import snapshot_download

    m = LOCAL_MODELS[key]
    log.info("Downloading MLX model %s (%s) into %s ...", key, m["repo_id"], local_dir)
    snapshot_download(repo_id=m["repo_id"], local_dir=local_dir)
    with open(marker, "w") as f:
        f.write("")
    log.info("Local model %s download complete.", key)
    return local_dir


def loaded_key() -> str | None:
    """The key of the currently resident local model, or None.
    Lets callers follow the active model (e.g. the one-shot map step) instead of
    pinning a fixed key and evicting the resident one to load it."""
    from server.local import serving

    return serving.resident_key()


_LOCAL_SYSTEM_BASE = (
    "You are a helpful, concise assistant running locally on the user's device. "
    "Answer the user directly and clearly. You do not have access to tools, the "
    "workspace filesystem, or the internet, so do not claim to use them."
)

# When tools are enabled we must NOT tell the model it has no tools/internet,
# that makes it refuse instead of calling the declared tools. This prompt does
# the opposite: it tells the model it has a full toolset (declared separately in
# the chat template) and to use it. The exact tool list is rendered by the
# template, so we describe capabilities rather than enumerate every tool.
_LOCAL_SYSTEM_TOOLS = (
    "You are a capable assistant running locally on the user's device, with a set "
    "of tools available to you. The tools you may use are declared in this "
    "conversation; rely on those rather than assuming. Depending on what is "
    "enabled they may let you search and read the web, read and search the "
    "workspace, inspect code, run git, manage tasks and memory, and edit or create "
    "files. Use the declared tools whenever they help: DO NOT claim you lack "
    "tools, internet, or a filesystem when a matching tool is declared. To use a "
    "tool, emit a tool call; then answer using the result. Prefer reading and "
    "searching before answering questions about the user's code or files. Actions "
    "that change files or run commands will pause for the user's approval before "
    "they take effect, so propose them when needed; the user will approve or "
    "reject. Call only the tools you actually need, and stop calling tools once "
    "you can answer."
)


# Said right after the shared keep-working rule. A model that announces a step
# and stops ends the turn with nothing done: the loop only resumes it after a
# tool call (seen on a Gemma 4 coder fine-tune, 2026-10-20).
_SAME_REPLY = "When you say what you are about to do, make that tool call in the same reply."


def _tools_identity() -> str:
    """The tools-on identity plus the multi-step rule the cloud prompt carries
    (server/prompts/base.py KEEP_WORKING) and its progress-line rule
    (server/prompts/reply_style.py PROGRESS_LINES), so a local model follows
    the same tool-calling and progress instructions as the cloud models.
    Imported here, not at module level: server.prompts pulls in the whole
    prompt registry."""
    from server.prompts.base import KEEP_WORKING, OUTSIDE_CONTENT
    from server.prompts.reply_style import PROGRESS_LINES

    return f"{_LOCAL_SYSTEM_TOOLS} {KEEP_WORKING}{OUTSIDE_CONTENT}{_SAME_REPLY} {PROGRESS_LINES}"


def _local_workspace_note(ws_path: str) -> str:
    """A trimmed workspace marker for the local prompt.

    The cloud ``workspace_prompt`` is ~400 tokens of write/approval workflow the
    on-device model doesn't need spelled out. This is the one thing it DOES need:
    that a workspace is connected right now and it should reach it via ws_* tools
    instead of telling the user no project was provided.

    The third sentence pins what an unnamed "this code" refers to. Measured
    2026-10-23 on "can you review this code for me?" (5 runs per model and
    prompt): Gemma 4 12B and Qwen3.5 9B asked which file to review instead of
    looking in 1 to 4 of 5 runs, more often with the longer cloud prompt. Every
    other request in that benchmark already ended in a valid tool call."""
    return (
        f"A code workspace is connected at '{ws_path}'. When the user asks about "
        "their project, code, or files, use the file tools (Read, Grep, "
        "Glob, LS) to read and search it: do NOT say that no "
        'file, folder, or project was provided. A request about "this code", "the '
        'code", "my project" or "the repo" that names no file means this '
        "workspace, so list and read it with those tools first instead of asking "
        "which file to look at. Read files before answering questions about them."
    )


def build_local_system_prompt(
    whisper_md: str = "",
    memory: str = "",
    tools: bool = False,
    ws_path: str = "",
) -> str:
    """A lean system prompt for local turns.

    The cloud system prompt carries ~2-2.5k tokens of tool/workspace/skill
    guidance the local runtime can't act on, feeding it to a small on-device
    model just slows prefill (a longer warm-up) and eats the n_ctx budget. Keep
    a short identity plus any genuinely useful project/memory context. When
    ``tools`` is set, use the tools-positive identity instead of the no-tools one.

    When a workspace is connected AND tools are on, append a short marker so the
    model knows to reach the codebase with ws_* tools. Without tools there are no
    ws_* tools to call, so the marker is skipped, the honest no-tools identity
    stands.
    """
    from server.prompts.rules import append_rules

    parts = [_tools_identity() if tools else _LOCAL_SYSTEM_BASE]
    if tools and ws_path:
        parts.append(_local_workspace_note(ws_path))
    for extra in (whisper_md, memory):
        if extra and extra.strip():
            parts.append(extra.strip())
    return append_rules("\n\n".join(parts))


def supports_tools(key: str) -> bool:
    return bool(LOCAL_MODELS.get(key, {}).get("supports_tools"))

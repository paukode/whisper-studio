"""The managed-model catalog: every downloadable model, with live disk state.

One entry per model the app can download on demand, ASR/diarization weights,
the workspace-index models, and the on-device chat GGUFs. Each entry records
where the model lives under ``models_root()`` and which file marks it as
installed, REUSING the layout the owning module's ensure_* function checks
(same directory, same sentinel file) rather than inventing a parallel check.

Paths are re-rooted at ``models_root()`` on every query instead of read from
the owning modules' frozen ``*_MODEL_DIR`` constants: those are resolved once
at import time, so they go stale when ``WHISPER_HOME`` changes afterwards
(tests, packaged-app relaunch). The *relative* layout, directory name and
sentinel filename, is taken from the modules themselves, so the check cannot
drift from what the ensure functions actually download.

The static entries are built lazily (the ASR modules import numpy) and cached;
local-chat entries are re-read from the config-driven registry on every call so
a model added to config.user.json shows up without a restart.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from functools import lru_cache

from server.infrastructure.paths import models_root

log = logging.getLogger("whisper-studio")

GROUP_TRANSCRIPTION = "transcription"
GROUP_INDEXING = "indexing"
GROUP_LOCAL_CHAT = "local-chat"


@dataclass(frozen=True)
class ModelEntry:
    key: str
    label: str
    group: str  # transcription | indexing | local-chat
    repo_id: str
    dir_name: str  # directory under models_root()
    sentinel_rel: str  # file (relative to the dir) whose existence == installed
    ensure_module: str  # dotted module holding the blocking download function
    ensure_func: str
    ensure_arg: str | None = None  # single positional arg (registry key for GGUFs)
    gguf_filename: str | None = None  # local-chat: the one target file in the repo
    # One-line "what is this good for" shown on the model's card in Settings.
    note: str = ""
    # Always-installed infrastructure model: bundled into the Mac app, fetched
    # by setup.sh, hidden from the Settings model lists (the recording gate
    # still sees it in the catalog by key and can heal a missing copy).
    bundled: bool = False


@lru_cache(maxsize=1)
def _static_entries() -> tuple[ModelEntry, ...]:
    """Transcription + indexing entries, derived from the owning modules.

    ``dir_name``/``sentinel_rel`` are computed from the modules' own path
    constants (relative to their MODELS_DIR) so the catalog checks exactly the
    files their ensure functions download. Whisper's sentinel is the module's
    WHISPER_SENTINEL; the Parakeet and Canary sentinels are local variables
    inside their ensure functions, so their basenames are mirrored here with a
    pointer to the source.
    """
    from server.asr import canary_translator, parakeet_backend, whisper_backend
    from server.diarization import embedder as speaker_embedder
    from server.index import config as ic

    def rel(path: str, root: str) -> str:
        return os.path.relpath(path, root)

    return (
        ModelEntry(
            key="whisper_large_v3",
            label="Whisper Large v3",
            group=GROUP_TRANSCRIPTION,
            repo_id=whisper_backend.WHISPER_REPO_ID,
            dir_name=rel(whisper_backend.WHISPER_MODEL_DIR, whisper_backend.MODELS_DIR),
            sentinel_rel=whisper_backend.WHISPER_SENTINEL,
            ensure_module="server.asr.whisper_backend",
            ensure_func="_ensure_model",
            note=(
                "Highest transcription accuracy, 99 languages, detects the "
                "language per sentence, best for mixed-language meetings. "
                "Translates into English only."
            ),
        ),
        ModelEntry(
            key="canary",
            label="Canary 1B v2",
            group=GROUP_TRANSCRIPTION,
            repo_id=canary_translator.CANARY_REPO_ID,
            dir_name=rel(canary_translator.CANARY_MODEL_DIR, canary_translator.MODELS_DIR),
            # Mirrors canary_translator._ensure_model's weight_file check.
            sentinel_rel="model.safetensors",
            ensure_module="server.asr.canary_translator",
            ensure_func="_ensure_model",
            note=(
                "The translator behind the transcript's Canary translate "
                "option: 25 European languages to and from English, "
                "whichever model is transcribing. It does not transcribe."
            ),
        ),
        ModelEntry(
            key="voxlingua_lid",
            label="Language ID (VoxLingua107)",
            group=GROUP_TRANSCRIPTION,
            bundled=True,
            repo_id="speechbrain/lang-id-voxlingua107-ecapa",
            dir_name="lang-id-voxlingua107-ecapa",
            # The first file of lid._ensure_model's check; is_installed
            # asks for the weights too.
            sentinel_rel="hyperparams.yaml",
            ensure_module="server.asr.lid",
            ensure_func="_ensure_model",
            note=(
                "Tiny classifier that detects the spoken language of each "
                "sentence (107 languages). Tells Canary which language a "
                "Parakeet line is in before it translates it."
            ),
        ),
        ModelEntry(
            key="parakeet",
            label="Parakeet TDT 0.6B v3",
            group=GROUP_TRANSCRIPTION,
            repo_id=parakeet_backend.PARAKEET_REPO_ID,
            dir_name=rel(parakeet_backend.PARAKEET_MODEL_DIR, parakeet_backend.MODELS_DIR),
            # Mirrors parakeet_backend._ensure_parakeet_model's weight_file check.
            sentinel_rel="model.safetensors",
            ensure_module="server.asr.parakeet_backend",
            ensure_func="_ensure_parakeet_model",
            note=(
                "Lowest latency: words appear live as you speak, in 25 "
                "European languages. No translation support."
            ),
        ),
        ModelEntry(
            key="redimnet_speaker",
            label="ReDimNet2 Speaker Encoder",
            group=GROUP_TRANSCRIPTION,
            bundled=True,
            repo_id=speaker_embedder.REDIMNET_HUB,
            dir_name=rel(speaker_embedder.REDIMNET_CACHE_DIR, speaker_embedder.MODELS_DIR),
            # Mirrors embedder._ensure_redimnet_files: torch.hub drops the
            # checkpoint at this path inside the cache dir.
            sentinel_rel=speaker_embedder.REDIMNET_SENTINEL,
            ensure_module="server.diarization.embedder",
            ensure_func="_ensure_redimnet_files",
            note=(
                "Default speaker encoder: tells voices apart for the "
                "transcript's Speaker labels and voiceprints. Ships with "
                "the app; if deleted, re-downloads from GitHub."
            ),
        ),
        ModelEntry(
            key="ecapa_speaker",
            label="ECAPA Speaker Encoder",
            group=GROUP_TRANSCRIPTION,
            bundled=True,
            repo_id=speaker_embedder.ECAPA_REPO_ID,
            dir_name=rel(speaker_embedder.ECAPA_MODEL_DIR, speaker_embedder.MODELS_DIR),
            # The first file of embedder._ensure_ecapa_files' check;
            # is_installed asks for the weights too.
            sentinel_rel="hyperparams.yaml",
            ensure_module="server.diarization.embedder",
            ensure_func="_ensure_ecapa_files",
            note="Speaker encoder used when speaker_embedder is set to ecapa.",
        ),
        ModelEntry(
            key="qwen3_embed",
            label="Qwen3 Embedding 0.6B",
            group=GROUP_INDEXING,
            repo_id=ic.EMBED_MODEL,
            dir_name=rel(ic.EMBED_MODEL_DIR, ic.MODELS_DIR),
            sentinel_rel=rel(ic.EMBED_SENTINEL, ic.EMBED_MODEL_DIR),
            ensure_module="server.index.embedder",
            ensure_func="ensure_embed_model",
        ),
        ModelEntry(
            key="qwen3_rerank",
            label="Qwen3 Reranker 0.6B",
            group=GROUP_INDEXING,
            repo_id=ic.RERANK_MODEL,
            dir_name=rel(ic.RERANK_MODEL_DIR, ic.MODELS_DIR),
            sentinel_rel=rel(ic.RERANK_SENTINEL, ic.RERANK_MODEL_DIR),
            ensure_module="server.index.reranker",
            ensure_func="ensure_rerank_model",
        ),
        ModelEntry(
            key="gliner",
            label="GLiNER Large v2.5",
            group=GROUP_INDEXING,
            repo_id=ic.GLINER_MODEL,
            dir_name=rel(ic.GLINER_MODEL_DIR, ic.MODELS_DIR),
            sentinel_rel=rel(ic.GLINER_SENTINEL, ic.GLINER_MODEL_DIR),
            # ensure_gliner_model also pre-caches the backbone tokenizer, so
            # the first extraction after a download works offline. Do not swap
            # this for a bare snapshot_download.
            ensure_module="server.index.extractor",
            ensure_func="ensure_gliner_model",
        ),
        ModelEntry(
            key="gliner2",
            label="GLiNER2 Large v1",
            group=GROUP_INDEXING,
            repo_id=ic.GLINER2_MODEL,
            dir_name=rel(ic.GLINER2_MODEL_DIR, ic.MODELS_DIR),
            sentinel_rel=rel(ic.GLINER2_SENTINEL, ic.GLINER2_MODEL_DIR),
            ensure_module="server.index.extractor",
            ensure_func="ensure_gliner2_model",
        ),
    )


def _local_chat_entries() -> list[ModelEntry]:
    """One entry per on-device chat model in the config-driven registry.

    Re-read on every call (the registry is a live view of config.user.json).
    The sentinel matches ``server.local.runtime.is_downloaded``: for GGUF the
    weight file itself, for MLX the completion marker ensure_downloaded writes
    after the whole snapshot lands (config.json arrives long before the
    safetensors, so no repo file can be the sentinel). MLX entries carry no
    ``gguf_filename``, which also makes the size estimate sum the whole repo.
    """
    from server.local.registry import local_models
    from server.local.runtime import MLX_COMPLETE_MARKER

    static_keys = {e.key for e in _static_entries()}
    out: list[ModelEntry] = []
    for key, m in local_models().items():
        if key in static_keys:  # a config key must not shadow a static catalog entry
            log.warning("Local model key %r collides with a catalog entry; skipping.", key)
            continue
        is_mlx = m.get("engine") == "mlx"
        out.append(
            ModelEntry(
                key=key,
                label=m.get("label") or key,
                group=GROUP_LOCAL_CHAT,
                repo_id=m["repo_id"],
                dir_name=m["dir"],
                sentinel_rel=MLX_COMPLETE_MARKER if is_mlx else m["filename"],
                ensure_module="server.local.runtime",
                ensure_func="ensure_downloaded",
                ensure_arg=key,
                gguf_filename=None if is_mlx else m["filename"],
            )
        )
    return out


def entries() -> list[ModelEntry]:
    return list(_static_entries()) + _local_chat_entries()


def get_entry(key: str) -> ModelEntry | None:
    for e in entries():
        if e.key == key:
            return e
    return None


def model_dir(entry: ModelEntry) -> str:
    return os.path.join(models_root(), entry.dir_name)


def is_installed(entry: ModelEntry) -> bool:
    """The sentinel file is there, and for a speech snapshot so is every file
    its loader reads (a download that stopped early leaves the YAML alone)."""
    from server.infrastructure.speech_snapshots import missing_files

    folder = model_dir(entry)
    return os.path.exists(os.path.join(folder, entry.sentinel_rel)) and not missing_files(folder)


def gguf_paths(entry: ModelEntry) -> list[str]:
    """Every path on disk that belongs to a GGUF entry's file in its folder:
    each shard of it, and Hugging Face's per-file download bookkeeping under
    ``.cache/huggingface/download`` (lock, metadata, and the .incomplete
    partial of a download in flight). Other quants of the same repo share the
    folder and are not included. Reads only; creates nothing."""
    import glob

    # The name hf gives a partial download (huggingface_hub/_local_folder.py,
    # LocalDownloadFilePaths.incomplete_path), pinned with the hf version.
    from huggingface_hub._local_folder import _short_hash

    from server.model_browser.compat import shard_filenames

    root = model_dir(entry)
    download = os.path.join(root, ".cache", "huggingface", "download")
    found: list[str] = []
    for name in shard_filenames(entry.gguf_filename or ""):
        for path in (
            os.path.join(root, name),
            os.path.join(download, f"{name}.lock"),
            os.path.join(download, f"{name}.metadata"),
        ):
            if os.path.exists(path):
                found.append(path)
        # hf hashes the metadata file's BASENAME and keeps the partial next to
        # it, so a shard in a repo subfolder ("Q4_K_M/x-00001-of-00003.gguf")
        # has its partial under download/Q4_K_M/.
        sub = os.path.dirname(name)
        partial = f"{_short_hash(os.path.basename(name) + '.metadata')}.*.incomplete"
        found.extend(glob.glob(os.path.join(glob.escape(os.path.join(download, sub)), partial)))
    return found


def bytes_on_disk(entry: ModelEntry) -> int:
    """Bytes the model has on disk, including hf's .incomplete files, so an
    in-flight download's progress is visible as growth. A GGUF entry counts
    only its own file (every shard) because the quants of one repo share a
    folder; any other entry counts its whole folder."""
    root = model_dir(entry)
    if not os.path.isdir(root):
        return 0
    if entry.gguf_filename:
        total = 0
        for path in gguf_paths(entry):
            try:
                total += os.path.getsize(path)
            except OSError:
                continue
        return total
    total = 0
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            try:
                total += os.path.getsize(os.path.join(dirpath, name))
            except OSError:
                continue
    return total

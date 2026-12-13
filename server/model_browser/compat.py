"""Compatibility rules for the in-app model browser.

No network here: the rules that decide which Hugging Face repos the local
engines can run, which publishers count as official, and how to turn a repo's
file list into a clean per-quant picker.

The single most important rule: only offer a model whose architecture the
engine that serves it loads. Offering a model that then fails at load with
"unknown model architecture" after a multi-GB download is the exact failure
this gate exists to prevent. The architectures come from the installed engines
themselves (server/model_browser/engine_archs.py), so an engine upgrade widens
the gate with no change here.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass

from server.model_browser import engine_archs

# ── Architecture gate ────────────────────────────────────────────────────────
# Architectures llama.cpp loads that are not chat models, so Discover never
# offers them for chat: the projector "arch" of mmproj files, encoders and
# embedding models, speech models, speculative-decoding draft heads, diffusion
# language models (llama-server serves none) and OCR models.
NON_CHAT_ARCHS: frozenset[str] = frozenset(
    {
        "clip",
        "bert",
        "modern-bert",
        "nomic-bert",
        "nomic-bert-moe",
        "neo-bert",
        "jina-bert-v2",
        "jina-bert-v3",
        "eurobert",
        "t5",
        "t5encoder",
        "gemma-embedding",
        "gemma-embedding2",
        "llama-embed",
        "wavtokenizer-dec",
        "qwen3tts",
        "pockettts",
        "eagle3",
        "dflash",
        "dream",
        "llada",
        "llada-moe",
        "rnd1",
        "deepseek2-ocr",
        "paddleocr",
    }
)

# Hugging Face pipeline tags of chat models. Many new GGUF and MLX repos carry
# "image-text-to-text" (a multimodal chat model) or no tag at all, so a repo
# with no tag counts as chat and the architecture gate decides.
CHAT_PIPELINES: frozenset[str] = frozenset(
    {
        "text-generation",
        "image-text-to-text",
        "any-to-any",
        "audio-text-to-text",
        "video-text-to-text",
    }
)


def chat_pipeline(tag: str | None) -> bool:
    """True when a repo's pipeline tag is a chat one, or the repo has none."""
    return not tag or tag in CHAT_PIPELINES


# The model makers' own Hugging Face organizations. A repo from one of them, or
# a conversion whose base model comes from one, is an official model: Discover
# ranks those first.
OFFICIAL_AUTHORS: tuple[str, ...] = (
    "Qwen",
    "deepseek-ai",
    "google",
    "meta-llama",
    "mistralai",
    "microsoft",
    "openai",
    "nvidia",
    "ibm-granite",
    "zai-org",
    "moonshotai",
    "MiniMaxAI",
    "allenai",
    "CohereLabs",
    "HuggingFaceTB",
    "LiquidAI",
    "tiiuae",
    "baidu",
    "tencent",
    "stepfun-ai",
    "inclusionAI",
    "ByteDance-Seed",
    "internlm",
    "openbmb",
    "LGAI-EXAONE",
    "swiss-ai",
    "arcee-ai",
    "ServiceNow-AI",
    "XiaomiMiMo",
    "meituan-longcat",
)
_OFFICIAL = frozenset(a.lower() for a in OFFICIAL_AUTHORS)


def is_official_author(author: str | None) -> bool:
    return bool(author) and author.lower() in _OFFICIAL


# Curated GGUF publishers browsed by default. "Search all of HF" is
# an explicit opt-in (``all=1``) to keep quality/safety high.
TRUSTED_AUTHORS: tuple[str, ...] = (
    "unsloth",
    "bartowski",
    "lmstudio-community",
    "ggml-org",
    "Qwen",
    "google",
    "mistralai",
)

# ── Agentic (tool-calling) gate ──────────────────────────────────────────────
# Running the tool loop is a capability, not a format switch. llama-server's
# --jinja parses whatever tool-call syntax the model's template declares, so the
# plumbing works for any instruct family; what small models cannot do is USE it.
# Below roughly 7B they reliably fail in one of two ways:
#   * they emit the call as bare JSON in the answer instead of the template's
#     tool-call syntax, so upstream's parser never sees a call and the raw JSON
#     lands in the chat as text (the exact symptom this gate exists to prevent);
#   * they fire a tool at all on a message that needed none, because the tool
#     pool dominates a prompt that is mostly schemas.
# So a model under the threshold is installed as chat-only: no pool, no tool
# instructions, a much smaller prompt, and answers instead of JSON. It is a
# DEFAULT, not a lock, `supports_tools` is editable in the config afterwards.
AGENTIC_MIN_PARAMS_B = 7.0

# "1.5B", "8B", "30B-A3B" → the leading number. Anchored with \b so a quant token
# or a bit-width ("8bit") can't be read as a parameter count. Underscores are
# normalized to dashes by the callers before matching.
_PARAM_SIZE_RE = re.compile(r"(\d+(?:\.\d+)?)\s*[bB]\b")

# ── Memory-fit gate ──────────────────────────────────────────────────────────
# Nothing here is sized for any particular machine, the caller (service.py)
# measures the RUNNING machine's physical memory and companion-model footprint
# at call time and passes those in. These two constants are machine-independent
# rules of thumb applied to whatever RAM the machine actually reports:
#   * Apple's Metal (and most GPU/unified-memory backends) will not let one
#     process claim all of physical RAM before the OS starts reclaiming pages
#     out from under it, recommendedMaxWorkingSetSize on Apple Silicon sits
#     around 3/4 of total unified memory. 0.75 approximates that ceiling on any
#     machine, not just the one this was observed on.
#   * A resident context needs more than the raw weights: the KV cache at the
#     context the app loads the model with, plus llama.cpp's compute buffers.
#     The KV cache is per model (gguf_kv.py reads it from the GGUF header) and
#     at 32K ranges from a fraction of a GiB to more than the weights. Only a
#     model whose header gives no KV shape (an MLX snapshot, an unreadable
#     header) falls back to the flat RUNTIME_OVERHEAD_BYTES for both.
#   * COMPUTE_OVERHEAD_BYTES covers the rest of the process. Measured
#     2026-10-23 on an 18 GB M3 Pro (llama-server b10289, 32K, a 30K-token
#     prompt): compute buffers, recurrent state and process memory came to
#     0.45 GiB (Qwen3.5 9B), 0.56 GiB (Ministral 3 14B) and 0.93 GiB (Gemma 4
#     12B, of which 0.63 GiB were two sliding-window context checkpoints).
#     Not counted here: the server's prompt cache and context checkpoints,
#     which grow during a session. server/local/llama_server.py::cache_caps
#     limits them to what this estimate leaves of the budget.
MEM_BUDGET_FRACTION = 0.75
RUNTIME_OVERHEAD_BYTES = 2 << 30  # 2 GiB
COMPUTE_OVERHEAD_BYTES = 1 << 30  # 1 GiB, beside a known KV cache

# Second threshold within the budget: a quant that fits but leaves little
# headroom is flagged "tight" rather than a clean "ok", since another app's
# memory pressure can tip it into the same failure.
_TIGHT_FRACTION = 0.85


def needed_bytes(size_bytes: int | None, kv_cache_bytes: int | None = None) -> int | None:
    """How much free memory this quant needs to run at all: its own weights,
    the KV cache, and llama.cpp's compute buffers. ``kv_cache_bytes`` is the
    model's KV cache at the context the app runs it with; None (unknown)
    falls back to the flat RUNTIME_OVERHEAD_BYTES for the cache and buffers
    together. None when size is unknown, so the caller omits the field rather
    than render a guess. Lets the UI state the requirement in the model's own
    terms ("needs about N GB free") instead of only a relative verdict."""
    if not size_bytes or size_bytes <= 0:
        return None
    if kv_cache_bytes is None:
        return size_bytes + RUNTIME_OVERHEAD_BYTES
    return size_bytes + max(0, kv_cache_bytes) + COMPUTE_OVERHEAD_BYTES


def fit_verdict(
    size_bytes: int | None,
    total_mem_bytes: int | None,
    reserved_bytes: int = 0,
    kv_cache_bytes: int | None = None,
) -> str | None:
    """Whether a quant of ``size_bytes`` can run alongside ``reserved_bytes``
    of other resident models on a machine with ``total_mem_bytes`` of RAM.

    Returns ``'ok'``, ``'tight'``, or ``'too_big'``; ``None`` when either size
    is unknown or non-positive, so the caller can omit the field rather than
    render a guess. ``total_mem_bytes`` and ``reserved_bytes`` describe the
    CALLER's machine, this function hardcodes no machine's numbers, only the
    fractions above. ``kv_cache_bytes`` is as for needed_bytes.
    """
    needed = needed_bytes(size_bytes, kv_cache_bytes)
    if needed is None or not total_mem_bytes or total_mem_bytes <= 0:
        return None
    budget = MEM_BUDGET_FRACTION * total_mem_bytes - max(0, reserved_bytes)
    if needed > budget:
        return "too_big"
    if needed > _TIGHT_FRACTION * budget:
        return "tight"
    return "ok"


def arch_supported(arch: str | None) -> bool:
    """True when ``arch`` (from the GGUF header) is a chat architecture the
    installed llama-server loads."""
    if not arch:
        return False
    name = arch.strip().lower()
    return name not in NON_CHAT_ARCHS and name in engine_archs.llama_archs()


# ── MLX lane ─────────────────────────────────────────────────────────────────

# The default publishers of ready-converted MLX weights, used as the trusted
# scope for MLX searches (most GGUF trusted authors publish no MLX repos).
MLX_TRUSTED_AUTHORS: tuple[str, ...] = ("mlx-community", "lmstudio-community")

# MLX repo names end in a quant tag ("-4bit", "-8bit", "-bf16",
# "-4bit-DWQ", ...). One repo IS one quant, there is no per-file picker.
_MLX_QUANT_RE = re.compile(
    r"(?:^|[-_.])(?P<quant>\d+(?:\.\d+)?bit(?:-DWQ|-AWQ)?|bf16|fp16|f16|fp32)(?=$|[-_.])",
    re.IGNORECASE,
)


def mlx_arch_supported(model_type: str | None) -> bool:
    """True when a repo's config ``model_type`` is one the installed mlx-lm or
    mlx-vlm (vision models) serves."""
    if not model_type:
        return False
    kind = model_type.strip().lower()
    return kind in engine_archs.mlx_archs() or kind in engine_archs.vlm_archs()


def parse_mlx_quant(repo_id: str) -> str | None:
    """The quant tag in an MLX repo name ("4bit", "8bit", "bf16", ...), or None.
    Takes the LAST match, mirroring parse_quant."""
    name = repo_id.rsplit("/", 1)[-1]
    matches = list(_MLX_QUANT_RE.finditer(name))
    if not matches:
        return None
    return matches[-1].group("quant").lower()


# ── Filename parsing: quant token, shards, mmproj, MTP ────────────────────────

# The quant code in a GGUF filename: an optional Unsloth "UD-" dynamic prefix
# followed by an IQ*/Q* code (Q4_K_M, Q5_K_S, Q8_0, Q4_0, IQ4_XS, IQ2_M …), or a
# float type (BF16/F16/F32). Anchored on a delimiter so it can't match a stray
# letter inside the model name.
_QUANT_RE = re.compile(
    r"(?:^|[-_.])"
    r"(?P<quant>(?:UD-)?(?:IQ\d+(?:_[A-Za-z0-9]+)*|Q\d+(?:_[A-Za-z0-9]+)*)|BF16|FP16|F16|F32|MXFP4)"
    r"(?=$|[-_.])",
    re.IGNORECASE,
)

# A sharded GGUF: "<base>-00001-of-00003.gguf". The first shard (00001) is the
# one passed to llama-server, which then finds the rest by naming convention.
_SHARD_RE = re.compile(
    r"^(?P<base>.+?)-(?P<idx>\d{5})-of-(?P<total>\d{5})\.gguf$",
    re.IGNORECASE,
)


def parse_quant(filename: str) -> str | None:
    """The quant token in a GGUF filename, or None if none is recognizable.

    Takes the LAST match so a repo/model name that happens to contain a
    quant-like token doesn't shadow the real one at the end of the name.
    """
    base = re.sub(r"\.gguf$", "", filename, flags=re.IGNORECASE)
    matches = list(_QUANT_RE.finditer(base))
    if not matches:
        return None
    return matches[-1].group("quant").upper()


def shard_info(filename: str) -> tuple[str, int, int] | None:
    """(logical_base, index, total) for a sharded GGUF, else None.

    ``logical_base`` is the filename with the shard suffix stripped, so every
    shard of one logical model maps to the same base for grouping.
    """
    m = _SHARD_RE.match(filename)
    if not m:
        return None
    return m.group("base"), int(m.group("idx")), int(m.group("total"))


def shard_filenames(filename: str) -> list[str]:
    """Every filename of the sharded GGUF ``filename`` belongs to (its first
    shard names the group), or just ``[filename]`` when it is not sharded."""
    info = shard_info(filename)
    if info is None:
        return [filename]
    base, _idx, total = info
    return [f"{base}-{i:05d}-of-{total:05d}.gguf" for i in range(1, total + 1)]


def is_mmproj(filename: str) -> bool:
    """A vision projector (mmproj) file. It is not a chat model on its own, so
    the quant picker hides it; an install fetches it next to the weights
    (pick_mmproj) so llama-server can load it with ``--mmproj``."""
    return "mmproj" in filename.lower()


# The projector precision to prefer when a repo ships several. The projector
# is small next to the weights, and a quantized projector reads images worse.
_MMPROJ_ORDER = ("F16", "BF16", "F32", "Q8_0")


def pick_mmproj(files: list[tuple[str, int]] | list[str]) -> str | None:
    """The vision projector to install with a GGUF model of this repo, or None
    when the repo ships none. ``files`` is the repo's listing, as
    ``[(filename, size)]`` or plain filenames. F16 first, then BF16, F32 and
    Q8_0; with none of those, the largest projector."""
    found: list[tuple[str, int]] = []
    for f in files:
        name, size = (f, 0) if isinstance(f, str) else (f[0], int(f[1] or 0))
        if name.lower().endswith(".gguf") and is_mmproj(name):
            found.append((name, size))
    if not found:
        return None
    for tag in _MMPROJ_ORDER:
        for name, _size in sorted(found):
            if re.search(rf"(?:^|[-_.]){tag}(?=[-_.])", os.path.basename(name), re.IGNORECASE):
                return name
    return max(found, key=lambda f: (f[1], f[0]))[0]


# An "mtp" token bounded by a delimiter or a path separator: Unsloth ships the
# multi-token prediction head as "MTP/mtp-<Model>-Q8_0.gguf".
_MTP_RE = re.compile(r"(?:^|[/_.-])mtp(?=$|[/_.-])", re.IGNORECASE)


def is_mtp_head(filename: str) -> bool:
    """A multi-token prediction (MTP) draft head, hidden. It holds only the
    next-token layer for speculative decoding, so llama-server cannot load it
    as a chat model on its own."""
    return bool(_MTP_RE.search(filename))


def param_count_b(repo_id: str, filename: str = "") -> float | None:
    """Parameter count in BILLIONS parsed from the repo name, falling back to the
    GGUF filename, or None when neither carries a size.

    First match wins, so an MoE "30B-A3B" reads as its 30B total rather than its
    3B active count, and a family version ("Qwen2.5-Coder-1.5B") can't be
    mistaken for a size, "2.5" is not followed by a B.
    """
    for text in (repo_id, filename):
        if not text:
            continue
        m = _PARAM_SIZE_RE.search(text.replace("_", "-"))
        if m:
            return float(m.group(1))
    return None


def param_size_label(repo_id: str) -> str | None:
    """A human parameter-size label parsed from the repo name (e.g. "0.6B",
    "8B", "30B"), or None."""
    n = param_count_b(repo_id)
    if n is None:
        return None
    return f"{n:g}B"


def is_agentic_capable(repo_id: str, filename: str = "") -> bool:
    """Whether this model is big enough to be trusted with the tool pool, i.e.
    the ``supports_tools`` default on install.

    Unknown size counts as capable: a repo that simply doesn't put its parameter
    count in the name should not silently lose a capability, and the warning this
    feeds only makes a claim we can actually support.
    """
    n = param_count_b(repo_id, filename)
    return True if n is None else n >= AGENTIC_MIN_PARAMS_B


@dataclass
class QuantOption:
    """One selectable quant in the repo detail view (shards already folded in)."""

    quant: str
    filename: str  # first shard for a sharded model, else the single file
    size_bytes: int
    is_sharded: bool
    shard_count: int = 1


def group_gguf_files(files: list[tuple[str, int]]) -> list[QuantOption]:
    """Fold a repo's ``[(filename, size_bytes)]`` into per-quant options.

    Rules:
      * only ``*.gguf`` files;
      * ``*mmproj*`` projector files are dropped (vision, not chat);
      * MTP draft heads (``MTP/mtp-*.gguf``) are dropped (not a whole model);
      * shards (``-00001-of-000NN.gguf``) collapse to ONE option, sizes summed,
        the first shard kept as the load target;
      * files with no recognizable quant token are skipped (base/unknown dumps).
    One option per (quant); if two files share a quant the larger wins, which
    keeps a single clean row per quant in the picker.
    """
    # base_key -> accumulator. For sharded files the base_key folds all shards.
    grouped: dict[str, dict] = {}
    for filename, size in files:
        if not filename.lower().endswith(".gguf"):
            continue
        if is_mmproj(filename) or is_mtp_head(filename):
            continue
        quant = parse_quant(filename)
        if not quant:
            continue
        shard = shard_info(filename)
        if shard is not None:
            base, idx, total = shard
            key = f"shard::{base}"
            acc = grouped.setdefault(
                key,
                {
                    "quant": quant,
                    "filename": filename,
                    "size": 0,
                    "is_sharded": True,
                    "shard_count": total,
                    "first_idx": idx,
                },
            )
            acc["size"] += int(size or 0)
            # Keep the first shard (00001) as the load target.
            if idx < acc.get("first_idx", 10**9):
                acc["first_idx"] = idx
                acc["filename"] = filename
        else:
            key = f"quant::{quant}"
            acc = grouped.get(key)
            if acc is None or int(size or 0) > acc["size"]:
                grouped[key] = {
                    "quant": quant,
                    "filename": filename,
                    "size": int(size or 0),
                    "is_sharded": False,
                    "shard_count": 1,
                }

    options = [
        QuantOption(
            quant=acc["quant"],
            filename=acc["filename"],
            size_bytes=acc["size"],
            is_sharded=acc["is_sharded"],
            shard_count=acc["shard_count"],
        )
        for acc in grouped.values()
    ]
    # Smallest first: a natural download-size ordering for the picker.
    options.sort(key=lambda o: o.size_bytes)
    return options


# Preference ladder for the pre-selected "recommended" quant:
# Q4_K_M, then Unsloth's UD-Q4_K_XL, then nearby 4/5-bit K-quants.
_RECOMMENDED_ORDER = (
    "Q4_K_M",
    "UD-Q4_K_XL",
    "Q4_K_S",
    "Q5_K_M",
    "UD-Q5_K_XL",
    "Q5_K_S",
    "Q4_0",
    "UD-Q4_K_M",
)


def recommended_quant(options: list[QuantOption]) -> str | None:
    """The filename to pre-select. Prefers Q4_K_M, then UD-Q4_K_XL, then a nearby
    4/5-bit quant; failing all of those, the median-sized option (avoids picking
    the tiny Q2 or the huge Q8/F16 extremes)."""
    if not options:
        return None
    by_quant = {o.quant.upper(): o for o in options}
    for pref in _RECOMMENDED_ORDER:
        if pref.upper() in by_quant:
            return by_quant[pref.upper()].filename
    ordered = sorted(options, key=lambda o: o.size_bytes)
    return ordered[len(ordered) // 2].filename

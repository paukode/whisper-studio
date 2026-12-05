"""Speaker embedding encoders, behind one call.

Two encoders share one contract (float32 mono 16 kHz -> L2-normalized
vector), selected by the ``speaker_embedder`` config key:

ReDimNet2-B2 (default)
    0.57% EER on VoxCeleb1-O against ECAPA-VoxCeleb's ~1%, and the gap
    widens on the windows this app actually feeds it: the turn splitter
    embeds ~1.25 s slices, well under the ~3 s ECAPA was trained for.
    3.6M params, 15 MB checkpoint, MIT licensed, loaded through torch.hub.

ECAPA-VoxCeleb
    The other choice for ``speaker_embedder``. Each encoder loads only when
    it is the configured one; a load failure raises, it never switches.

Both happen to emit 192 dimensions, but vectors from different encoders
are NOT comparable. Anything that persists an embedding must record which
encoder produced it (see voiceprints.py) and refuse cross-encoder matches.

Batch encoding matters here: the turn splitter embeds 10-25 windows per
utterance, and one padded forward pass is several times cheaper than a
loop of single-window calls.
"""

from __future__ import annotations

import logging
import os
import threading

import numpy as np

from server.infrastructure.paths import models_root

log = logging.getLogger("whisper-studio")

NAME_REDIMNET = "redimnet"
NAME_ECAPA = "ecapa"

MODELS_DIR = models_root()
ECAPA_MODEL_DIR = os.path.join(MODELS_DIR, "spkrec-ecapa-voxceleb")
ECAPA_REPO_ID = "speechbrain/spkrec-ecapa-voxceleb"

# ReDimNet2 variant. b2 is the accuracy/compute knee: 3.6M params and 0.95
# GMACs for 0.57% EER. b3/b4 buy ~0.15% more at 3-5x the compute, which is
# not worth it when the encoder runs on every utterance AND every turn
# window of a live meeting.
REDIMNET_HUB = "PalabraAI/redimnet2"
# torch.hub caches the repo and its weights here, under models/ with
# everything else the app downloads, rather than in ~/.cache.
REDIMNET_CACHE_DIR = os.path.join(MODELS_DIR, "torch-hub")
REDIMNET_VARIANT = "b2"
# The checkpoint torch.hub drops inside the cache dir; its presence is what
# the Settings model card checks for "Installed" (see models_manager).
REDIMNET_SENTINEL = os.path.join("checkpoints", f"{REDIMNET_VARIANT}-vox2-lm.pt")

# Speaker encoders are trained on ~3 s utterances. Below ~1 s the embedding
# is dominated by phoneme content, not speaker identity.
MIN_EMBED_SAMPLES = 16000  # 1.0 s @ 16 kHz

_encoder = None
_encoder_name: str | None = None
# The last load failure, as (encoder name, message). A failed load is not
# retried on every sentence (each ReDimNet2 attempt is a torch.hub network
# call): the same error is raised again until the encoder is installed from
# Settings, the configured encoder changes, or a new recording starts
# (forget_load_error).
_load_error: tuple[str, str] | None = None
_lock = threading.Lock()


def forget_load_error() -> None:
    """Let the next embed try the load again. Called once per recording
    connection, so "start a new recording" in the error message is a retry."""
    global _load_error
    with _lock:
        _load_error = None


def configured_name() -> str:
    """Which encoder the config asks for (unknown values fall back to ReDimNet2)."""
    from server.infrastructure.config import get as config_value

    raw = str(config_value("speaker_embedder") or NAME_REDIMNET).strip().lower()
    return raw if raw in (NAME_REDIMNET, NAME_ECAPA) else NAME_REDIMNET


def active_name() -> str | None:
    """The encoder actually loaded, or None before the first embed.

    Callers that persist vectors read this rather than ``configured_name()``:
    the config can change after the encoder loaded.
    """
    return _encoder_name


def _load_redimnet():
    """ReDimNet2 via torch.hub, cached under models/ with the app's other weights."""
    import torch

    torch.hub.set_dir(REDIMNET_CACHE_DIR)
    model = torch.hub.load(
        REDIMNET_HUB,
        "redimnet2",
        model_name=REDIMNET_VARIANT,
        train_type="lm",
        pretrained=True,
        trust_repo=True,
    )
    model.eval()
    return model


def _ensure_redimnet_files() -> str:
    """Download the ReDimNet2 repo and checkpoint if absent (idempotent).

    torch.hub has no download-only call, so this loads the model once and
    drops it; at 15 MB the transient load is trivial, and the files stay
    in REDIMNET_CACHE_DIR for the real load later. Gives the Settings
    model card the same blocking ensure function every other entry has.
    A successful install clears a remembered load failure.
    """
    global _load_error
    _load_redimnet()
    _load_error = None
    return REDIMNET_CACHE_DIR


def _ensure_ecapa_files() -> str:
    """Download the ECAPA encoder into models/ if absent (idempotent)."""
    global _load_error
    hyperparams = os.path.join(ECAPA_MODEL_DIR, "hyperparams.yaml")
    if not os.path.exists(hyperparams):
        from huggingface_hub import snapshot_download

        log.info("Downloading Speaker ID model %s ...", ECAPA_REPO_ID)
        snapshot_download(
            repo_id=ECAPA_REPO_ID,
            local_dir=ECAPA_MODEL_DIR,
        )
        log.info("Speaker ID model download complete.")
    if _load_error is not None and _load_error[0] == NAME_ECAPA:
        _load_error = None
    return os.path.abspath(ECAPA_MODEL_DIR)


def _load_ecapa():
    from speechbrain.inference.speaker import EncoderClassifier

    _ensure_ecapa_files()
    return EncoderClassifier.from_hparams(
        source=os.path.abspath(ECAPA_MODEL_DIR),
        savedir=os.path.abspath(ECAPA_MODEL_DIR),
    )


def _get_encoder():
    """Lazily load the configured encoder. A load failure raises, and the
    same error is raised again without a new attempt (see _load_error)."""
    global _encoder, _encoder_name, _load_error
    if _encoder is not None:
        return _encoder
    with _lock:
        if _encoder is not None:
            return _encoder
        want = configured_name()
        if _load_error is not None and _load_error[0] == want:
            raise RuntimeError(_load_error[1])
        label = f"ReDimNet2-{REDIMNET_VARIANT}" if want == NAME_REDIMNET else "ECAPA"
        log.info("Loading Speaker ID model (%s)...", label)
        try:
            _encoder = _load_redimnet() if want == NAME_REDIMNET else _load_ecapa()
        except Exception as e:
            _load_error = (
                want,
                f"Speaker ID model {label} could not load: {e}. "
                "Install it in Settings > Models, then start a new recording.",
            )
            raise RuntimeError(_load_error[1]) from e
        _encoder_name = want
        _load_error = None
        log.info("Speaker ID model loaded (%s).", label)
        return _encoder


def preload() -> None:
    """Eager load for startup warmup. Blocks."""
    _get_encoder()


def _forward(batch: np.ndarray) -> np.ndarray:
    """(B, T) float32 -> (B, D) raw embeddings on whichever encoder is loaded."""
    import torch

    model = _get_encoder()
    signal = torch.from_numpy(batch)
    with torch.no_grad():
        if _encoder_name == NAME_REDIMNET:
            out = model(signal)
        else:
            out = model.encode_batch(signal)
    return out.reshape(batch.shape[0], -1).cpu().numpy()


def _normalize(vec: np.ndarray) -> np.ndarray | None:
    norm = float(np.linalg.norm(vec))
    if norm == 0.0 or not np.isfinite(norm):
        return None
    return (vec / norm).astype(np.float32)


def encode(audio: np.ndarray | None) -> np.ndarray | None:
    """One window -> L2-normalized embedding, or None if it is too short to mean anything."""
    if audio is None or len(audio) < MIN_EMBED_SAMPLES:
        return None
    return _normalize(_forward(audio.astype(np.float32)[None, :])[0])


def encode_batch(windows: list[np.ndarray]) -> list[np.ndarray | None]:
    """Many windows -> embeddings, in one padded forward pass.

    Windows under the length floor keep their slot as None rather than
    shifting the results, so callers can zip against their own list.
    Zero-padding to the longest window is safe for both encoders (they
    pool over time), and windows here differ by at most a hop anyway.
    """
    usable = [i for i, w in enumerate(windows) if w is not None and len(w) >= MIN_EMBED_SAMPLES]
    out: list[np.ndarray | None] = [None] * len(windows)
    if not usable:
        return out
    width = max(len(windows[i]) for i in usable)
    batch = np.zeros((len(usable), width), dtype=np.float32)
    for row, i in enumerate(usable):
        w = windows[i]
        batch[row, : len(w)] = w
    vectors = _forward(batch)
    for row, i in enumerate(usable):
        out[i] = _normalize(vectors[row])
    return out

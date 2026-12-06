"""Which files make a copy of a speech model snapshot complete.

The language-ID and ECAPA speaker models are Hub snapshots that SpeechBrain
loads from a folder. A download that stops early leaves the small files (the
YAML first) and no weights, and the Hub client, when it is offline, returns
such a folder as it is. So "the YAML is there" does not mean "the model is
there". Every place that asks the question asks it here: the Mac build before
it bundles the folders (macapp/build_app.sh), the loaders' ensure functions
(which setup.sh runs), and the model catalog.

Standard library only at import time: the build runs this with the bundled
interpreter before the app exists.
"""

from __future__ import annotations

import logging
import os

log = logging.getLogger("whisper-studio")

# Folder name under the models root -> the files SpeechBrain reads from it
# (hyperparams.yaml and the paths of its pretrainer).
REQUIRED_FILES: dict[str, tuple[str, ...]] = {
    "lang-id-voxlingua107-ecapa": (
        "hyperparams.yaml",
        "embedding_model.ckpt",
        "classifier.ckpt",
        "label_encoder.txt",
    ),
    "spkrec-ecapa-voxceleb": (
        "hyperparams.yaml",
        "embedding_model.ckpt",
        "mean_var_norm_emb.ckpt",
        "classifier.ckpt",
        "label_encoder.txt",
    ),
}


class IncompleteSnapshot(RuntimeError):
    """A snapshot folder still lacks required files after a download."""


def missing_files(model_dir: str) -> list[str]:
    """The required files that ``model_dir`` lacks (absent or empty), in the
    order of REQUIRED_FILES. The folder's name says which snapshot it is; a
    folder of another model has no required files here."""
    required = REQUIRED_FILES.get(os.path.basename(os.path.normpath(model_dir)), ())
    missing = []
    for name in required:
        try:
            if os.path.getsize(os.path.join(model_dir, name)) > 0:
                continue
        except OSError:
            pass
        missing.append(name)
    return missing


def ensure_snapshot(repo_id: str, model_dir: str) -> str:
    """Download ``repo_id`` into ``model_dir`` unless the copy there is
    complete, and return the folder's absolute path. Raises IncompleteSnapshot
    when the download leaves required files out."""
    if missing_files(model_dir):
        from huggingface_hub import snapshot_download

        log.info("Downloading %s ...", repo_id)
        snapshot_download(repo_id=repo_id, local_dir=model_dir)
        left = missing_files(model_dir)
        if left:
            raise IncompleteSnapshot(
                f"The copy of {repo_id} in {model_dir} is incomplete: no {', '.join(left)}"
            )
        log.info("Download of %s complete.", repo_id)
    return os.path.abspath(model_dir)

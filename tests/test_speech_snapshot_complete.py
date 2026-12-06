"""A speech model copy is complete only when its weights are there.

The language-ID and ECAPA speaker models are Hub snapshots. A download that
stops early leaves the small files (the YAML among them) and no weights. The
Mac build, setup.sh (through the loaders' ensure functions), the loaders and
the model catalog all ask one check, so a YAML-only folder is never bundled,
never loaded and never shown as installed.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys

import pytest

from server.infrastructure import speech_snapshots as snaps

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

SNAPSHOT_DIRS = sorted(snaps.REQUIRED_FILES)


def _fill(folder, names) -> None:
    os.makedirs(folder, exist_ok=True)
    for name in names:
        with open(os.path.join(folder, name), "w") as f:
            f.write("x")


@pytest.fixture
def hub(monkeypatch):
    """A Hub whose download writes the files it is told to, and records each
    call. ``hub.gives`` is the list of file names one download leaves."""
    import huggingface_hub

    class Hub:
        gives: tuple[str, ...] = ()
        calls: list[tuple[str, str]] = []

    Hub.calls = []

    def snapshot_download(repo_id, local_dir, **kw):
        Hub.calls.append((repo_id, str(local_dir)))
        _fill(local_dir, Hub.gives)
        return str(local_dir)

    monkeypatch.setattr(huggingface_hub, "snapshot_download", snapshot_download)
    return Hub


@pytest.mark.parametrize("dirname", SNAPSHOT_DIRS)
def test_a_yaml_only_folder_is_incomplete(tmp_path, dirname):
    folder = tmp_path / dirname
    required = snaps.REQUIRED_FILES[dirname]
    assert "hyperparams.yaml" in required and len(required) > 1

    assert snaps.missing_files(str(folder)) == list(required)  # no folder at all
    _fill(folder, ["hyperparams.yaml"])
    assert snaps.missing_files(str(folder)) == [n for n in required if n != "hyperparams.yaml"]
    _fill(folder, required)
    assert snaps.missing_files(str(folder)) == []


def test_an_empty_weight_file_counts_as_missing(tmp_path):
    dirname = SNAPSHOT_DIRS[0]
    folder = tmp_path / dirname
    required = snaps.REQUIRED_FILES[dirname]
    _fill(folder, required)
    weight = next(n for n in required if n.endswith(".ckpt"))
    open(folder / weight, "w").close()
    assert snaps.missing_files(str(folder)) == [weight]


def test_ensure_downloads_a_yaml_only_copy_and_leaves_a_complete_one(tmp_path, hub):
    dirname = SNAPSHOT_DIRS[0]
    folder = str(tmp_path / dirname)
    _fill(folder, ["hyperparams.yaml"])
    hub.gives = snaps.REQUIRED_FILES[dirname]

    assert snaps.ensure_snapshot("invented/repo", folder) == os.path.abspath(folder)
    assert hub.calls == [("invented/repo", folder)]

    snaps.ensure_snapshot("invented/repo", folder)
    assert len(hub.calls) == 1  # complete: nothing to fetch


def test_ensure_fails_when_the_download_leaves_weights_out(tmp_path, hub):
    """Offline, the Hub client returns an existing folder as it is. That is
    not a complete copy, and the error names what the folder lacks."""
    dirname = SNAPSHOT_DIRS[0]
    folder = str(tmp_path / dirname)
    _fill(folder, ["hyperparams.yaml"])
    hub.gives = ()

    with pytest.raises(snaps.IncompleteSnapshot) as err:
        snaps.ensure_snapshot("invented/repo", folder)
    for name in snaps.REQUIRED_FILES[dirname]:
        assert (name in str(err.value)) == (name != "hyperparams.yaml")


def test_the_language_id_loader_fetches_a_yaml_only_copy(tmp_path, hub, monkeypatch):
    from server.asr import lid

    folder = str(tmp_path / os.path.basename(lid.LID_MODEL_DIR))
    monkeypatch.setattr(lid, "LID_MODEL_DIR", folder)
    _fill(folder, ["hyperparams.yaml"])
    hub.gives = snaps.REQUIRED_FILES[os.path.basename(folder)]

    lid._ensure_model()

    assert hub.calls == [(lid.LID_REPO_ID, folder)]
    assert snaps.missing_files(folder) == []


def test_the_ecapa_loader_fetches_a_yaml_only_copy(tmp_path, hub, monkeypatch):
    from server.diarization import embedder

    folder = str(tmp_path / os.path.basename(embedder.ECAPA_MODEL_DIR))
    monkeypatch.setattr(embedder, "ECAPA_MODEL_DIR", folder)
    _fill(folder, ["hyperparams.yaml"])
    hub.gives = snaps.REQUIRED_FILES[os.path.basename(folder)]

    embedder._ensure_ecapa_files()

    assert hub.calls == [(embedder.ECAPA_REPO_ID, folder)]
    assert snaps.missing_files(folder) == []


@pytest.mark.parametrize("key", ["voxlingua_lid", "ecapa_speaker"])
def test_the_catalog_shows_a_yaml_only_copy_as_not_installed(tmp_path, monkeypatch, key):
    from server.models_manager import catalog

    monkeypatch.setattr(catalog, "models_root", lambda: str(tmp_path))
    entry = catalog.get_entry(key)
    folder = catalog.model_dir(entry)
    assert os.path.basename(folder) in snaps.REQUIRED_FILES

    _fill(folder, ["hyperparams.yaml"])
    assert catalog.is_installed(entry) is False
    _fill(folder, snaps.REQUIRED_FILES[os.path.basename(folder)])
    assert catalog.is_installed(entry) is True


# The Mac build: the step that caches the snapshots it bundles.

_STEP = re.compile(
    r"^(?P<call>[^\n]*\"\$BUNDLED_MODELS_CACHE\" <<'PYEOF')\n(?P<body>.*?)\nPYEOF$",
    re.S | re.M,
)


def _bundle_step() -> tuple[str, str]:
    with open(os.path.join(ROOT, "macapp", "build_app.sh"), encoding="utf-8") as f:
        m = _STEP.search(f.read())
    assert m, "build_app.sh no longer has the bundled speech model step"
    return m["call"], m["body"]


def _run_bundle_step(cache: str, hf_home: str) -> subprocess.CompletedProcess:
    """Run the step's Python the way the script does, with the Hub offline."""
    call, body = _bundle_step()
    # The step imports the shared check, so the script must put the repo on
    # the path of the bundled interpreter.
    assert 'PYTHONPATH="$REPO_ROOT"' in call
    env = {
        **os.environ,
        "PYTHONPATH": ROOT,
        "HF_HUB_OFFLINE": "1",
        "HF_HOME": hf_home,
    }
    return subprocess.run(
        [sys.executable, "-", cache],
        input=body,
        text=True,
        capture_output=True,
        env=env,
        cwd=ROOT,
        timeout=120,
    )


def test_the_build_stops_on_a_yaml_only_cache_offline(tmp_path):
    cache = tmp_path / "bundled-models"
    for dirname in SNAPSHOT_DIRS:
        _fill(cache / dirname, snaps.REQUIRED_FILES[dirname])
    broken = SNAPSHOT_DIRS[-1]
    lost = [n for n in snaps.REQUIRED_FILES[broken] if n != "hyperparams.yaml"]
    for name in lost:
        os.unlink(cache / broken / name)

    done = _run_bundle_step(str(cache), str(tmp_path / "hf"))

    assert done.returncode != 0, done.stdout
    assert broken in done.stderr
    assert "cached" not in done.stdout  # the step never reports the cache as ready


def test_the_build_accepts_a_complete_cache_offline(tmp_path):
    cache = tmp_path / "bundled-models"
    for dirname in SNAPSHOT_DIRS:
        _fill(cache / dirname, snaps.REQUIRED_FILES[dirname])

    done = _run_bundle_step(str(cache), str(tmp_path / "hf"))

    assert done.returncode == 0, done.stderr


def test_the_build_bundles_the_snapshots_the_check_knows():
    """Each snapshot the build bundles has its required files listed, so no
    bundled speech snapshot goes out unchecked."""
    _call, body = _bundle_step()
    bundled = set(re.findall(r'"speechbrain/[^"]+",\s*"([^"]+)"', body))
    assert bundled and bundled <= set(snaps.REQUIRED_FILES)

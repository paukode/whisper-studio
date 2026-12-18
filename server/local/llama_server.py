"""Lifecycle for the ``llama-server`` subprocess that serves on-device models.

Why llama.cpp's own server: it owns the tool-calling and reasoning parsers for
every model family it supports, so a new GGUF dropped into config gets tool
calls and a thinking channel without a hand-written per-family parser.

What this module owns:
  * finding the pinned binary (the app's bundled copy, or setup.sh's)
  * starting it against one model at a chosen context size, and waiting for
    /health
  * one resident model at a time, switching models stops the old process first,
    matching the memory-constrained on-device build (e.g. M3/18GB)
  * stopping it cleanly on server shutdown so no orphan holds the port or RAM

It deliberately does NOT know about chat, tools or SSE, server/local/
server_stream.py speaks HTTP to whatever this has running.
"""

from __future__ import annotations

import logging
import os
import signal
import socket
import subprocess
import threading
import time
from pathlib import Path

log = logging.getLogger("whisper-studio")

# The build in llama_pin.env, which both installers fetch. A binary older than
# the pin lacks architectures and flags the app relies on, so refusing early
# with the fix beats a confusing "unknown model architecture" at load.
MIN_BUILD = 13465

# Where setup.sh installs the pinned build for a source checkout.
_VENDOR_BINARY = Path(__file__).resolve().parents[2] / "vendor" / "llama" / "bin" / "llama-server"

_STARTUP_TIMEOUT = float(os.environ.get("WHISPER_LLAMA_SERVER_TIMEOUT", "600"))
# One-shot (non-chat) generations: a long prompt on a 12B can prefill for a
# couple of minutes before the first token, so this is generous by design. The
# callers are all background work that must not wedge on a slow decode either.
_ONESHOT_TIMEOUT = float(os.environ.get("WHISPER_LLAMA_ONESHOT_TIMEOUT", "600"))
_HOST = "127.0.0.1"

# The server's own caches grow in host memory during a session, beside the
# weights, KV cache and compute buffers that the Discover fit grade counts:
#   * the prompt cache (--cache-ram, 8 GiB by default) saves the slot's used KV
#     cache whenever a different prompt arrives (a subagent, a one-shot job), so
#     the first chat's next turn restores it instead of prefilling it again;
#   * context checkpoints (--ctx-checkpoints, 32 per slot by default) copy the
#     sliding-window or recurrent state near the end of each prompt, so a turn
#     whose prompt diverges there resumes without a full prefill.
# Both are capped per model so the loaded model stays inside the fit budget:
# the checkpoints get a fixed count, the prompt cache what is left over, never
# more than the server's own default. Three checkpoints, the set the server
# makes near the end of one prompt. Measured 2026-10-23 over multi-round chats
# on Qwen3.5 9B and Gemma 4 12B: a continued chat restored the newest, and a
# new prompt that shared the previous one's system prompt restored the oldest
# of the three. With two, Qwen3.5 prefilled that prompt again in full (3,466
# tokens instead of 895). A Gemma 4 checkpoint is 320 MiB, and every prompt
# cache entry carries copies of them.
_CTX_CHECKPOINTS = 3
_CACHE_RAM_DEFAULT_MIB = 8192

_lock = threading.Lock()
# Serializes the whole (re)start sequence in ensure_serving. _lock only guards
# the quick state reads/writes; without a second lock around stop()+spawn+wait,
# N concurrent loads of the same model each stop the previous call's freshly
# spawned server and start their own, so every server is SIGKILLed ~1s in and
# none becomes ready ("failed to become ready"). This lock makes duplicates
# coalesce: the first loads, the rest re-check and reuse it.
_load_lock = threading.Lock()
_proc: subprocess.Popen | None = None
# ``vision``: what the running server said about images in /props, or None
# before it answered (server/local/vision.py reads it).
_state: dict = {"key": None, "port": None, "n_ctx": None, "vision": None}
_log_path: str | None = None


class LlamaServerUnavailable(RuntimeError):
    """The binary is missing or too old, carries the actionable fix."""


def binary_path() -> str | None:
    """Absolute path to ``llama-server``, or None if it isn't installed.

    ``WHISPER_LLAMA_SERVER_PATH`` (set by the packaged app to its bundled
    binary) wins, else the copy setup.sh installs under ``vendor/llama``. A
    llama-server on PATH or from Homebrew is never used, so a different build
    cannot serve models in place of the pinned one."""
    override = os.environ.get("WHISPER_LLAMA_SERVER_PATH", "").strip()
    candidate = os.path.abspath(os.path.expanduser(override)) if override else str(_VENDOR_BINARY)
    if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
        return candidate
    return None


def installed_build() -> int | None:
    """The installed build number, or None when there is no binary or its
    ``--version`` output names no build (ensure_available refuses both).

    llama-server prints its build to stderr and also loads a GPU backend on
    ``--version``. A ``--version`` that cannot run raises
    LlamaServerUnavailable with the reason.
    """
    exe = binary_path()
    if not exe:
        return None
    try:
        out = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise LlamaServerUnavailable(f"Could not run '{exe} --version': {e}") from e
    blob = f"{out.stderr}\n{out.stdout}"
    import re

    # MIN_BUILD compares the build number, read the way setup.sh's
    # llama_server_build reads it: "version: 0.5.0 (build 10350, commit
    # 7fe450e)" since llama.cpp took semantic versions, "version: 10090
    # (7347430f4)" before. A semantic version's major is never the build, so
    # "version:" only counts when the "(" of the commit follows the number.
    m = re.search(r"^\s*version:\s*(\d+)\s*\(", blob, re.I | re.M) or re.search(
        r"build[:\s]+(\d+)", blob, re.I
    )
    return int(m.group(1)) if m else None


def ensure_available() -> str:
    """Return the binary path, or raise with the exact command to fix it."""
    exe = binary_path()
    if not exe:
        raise LlamaServerUnavailable(
            "llama-server is not installed, so on-device models cannot run. "
            "Run 'bash setup.sh', which installs the pinned llama.cpp build."
        )
    build = installed_build()
    if build is None:
        raise LlamaServerUnavailable(
            f"Could not read the build of {exe} from its --version output, so it may be "
            f"older than build {MIN_BUILD}. Run 'bash setup.sh' to install the pinned build."
        )
    if build < MIN_BUILD:
        raise LlamaServerUnavailable(
            f"llama-server build {build} is too old for current model architectures "
            f"(need >= {MIN_BUILD}; older builds fail with 'unknown model "
            "architecture'). Run 'bash setup.sh' to install the pinned build."
        )
    return exe


def _free_port() -> int:
    """An ephemeral free port. Bound and released, so there is a small race with
    other processes; the health wait below surfaces a loser immediately."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind((_HOST, 0))
        return int(s.getsockname()[1])


def is_running() -> bool:
    with _lock:
        return _proc is not None and _proc.poll() is None


def resident_key() -> str | None:
    """Key of the model currently being served, or None."""
    with _lock:
        return _state["key"] if _proc is not None and _proc.poll() is None else None


def resident_n_ctx() -> int | None:
    """Context size the running process was started with, or None.

    This is the TRUE window for an on-device turn, the ``--ctx-size`` the
    subprocess was launched with, so the context meter must read it here rather
    than from the cloud ``context_windows`` config map, which knows nothing about
    local models.
    """
    with _lock:
        if _proc is None or _proc.poll() is not None:
            return None
        return _state["n_ctx"]


def base_url() -> str | None:
    with _lock:
        if _proc is None or _proc.poll() is not None or not _state["port"]:
            return None
        return f"http://{_HOST}:{_state['port']}"


def resident_vision() -> tuple[str, bool] | None:
    """(key, sees images) for the running server once /props answered, else None."""
    with _lock:
        if _proc is None or _proc.poll() is not None or _state["vision"] is None:
            return None
        return _state["key"], bool(_state["vision"])


def _probe_vision(port: int) -> bool:
    """Whether the server at ``port`` takes images: ``modalities.vision`` in
    its /props answer, which is true only when a projector loaded. An answer
    that cannot be read counts as no vision, so no image is sent to a server
    that would reject it."""
    import json
    import urllib.error
    import urllib.request

    try:
        with urllib.request.urlopen(f"http://{_HOST}:{port}/props", timeout=10) as r:
            props = json.loads(r.read().decode("utf-8", errors="replace"))
    except (urllib.error.URLError, OSError, TimeoutError, ValueError) as e:
        log.warning("llama-server /props could not be read (%s); images are not sent.", e)
        return False
    modalities = props.get("modalities") if isinstance(props, dict) else None
    return bool(isinstance(modalities, dict) and modalities.get("vision"))


def log_tail(lines: int = 40) -> str:
    """Last lines of the subprocess log, used to explain a failed start."""
    if not _log_path or not os.path.exists(_log_path):
        return ""
    try:
        with open(_log_path, errors="replace") as f:
            return "".join(f.readlines()[-lines:])
    except Exception:  # pragma: no cover - defensive
        return ""


def stop() -> None:
    """Terminate the subprocess if running. Safe to call when it isn't."""
    global _proc
    with _lock:
        proc, _proc = _proc, None
        _state.update(key=None, port=None, n_ctx=None, vision=None)
    if proc is None or proc.poll() is not None:
        return
    log.info("Stopping llama-server (pid %s).", proc.pid)
    proc.terminate()
    try:
        proc.wait(timeout=20)
    except subprocess.TimeoutExpired:
        log.warning("llama-server did not exit on SIGTERM; killing.")
        proc.kill()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:  # pragma: no cover - defensive
            log.error("llama-server pid %s would not die.", proc.pid)


def _wait_healthy(port: int, proc: subprocess.Popen, deadline: float) -> bool:
    """Poll /health until the server answers, the process dies, or we time out."""
    import urllib.error
    import urllib.request

    url = f"http://{_HOST}:{port}/health"
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return False
        try:
            with urllib.request.urlopen(url, timeout=5) as r:
                if r.status == 200:
                    return True
        except (urllib.error.URLError, OSError, TimeoutError):
            pass
        time.sleep(1.0)
    return False


def cache_caps(
    needed_bytes: int | None, budget_bytes: int | None, checkpoint_bytes: int
) -> tuple[int, int]:
    """``(context checkpoints, prompt cache MiB)`` for a model that needs
    ``needed_bytes`` once loaded, inside ``budget_bytes``. The checkpoints come
    first (prefix reuse on window and hybrid models depends on them); the
    prompt cache gets what is left of the budget, up to the server's default.
    No room left, or a size that is unknown, gives no prompt cache."""
    if needed_bytes is None or budget_bytes is None:
        return _CTX_CHECKPOINTS, 0
    spare = budget_bytes - needed_bytes - _CTX_CHECKPOINTS * max(0, checkpoint_bytes)
    return _CTX_CHECKPOINTS, min(max(0, spare) >> 20, _CACHE_RAM_DEFAULT_MIB)


def _weights_bytes(model_path: str) -> int:
    """On-disk size of the weights, every shard of a sharded GGUF included."""
    from server.model_browser.compat import shard_info

    folder, name = os.path.split(model_path)
    shard = shard_info(name)
    if shard is None:
        return os.path.getsize(model_path)
    base, _index, total = shard
    return sum(
        os.path.getsize(os.path.join(folder, f"{base}-{i:05d}-of-{total:05d}.gguf"))
        for i in range(1, total + 1)
    )


def _cache_cap_args(model_path: str, n_ctx: int) -> list[str]:
    """--ctx-checkpoints and --cache-ram for this model at ``n_ctx`` on this
    machine, from its GGUF header and the fit budget. Never raises: a header or
    a budget it cannot read gives no prompt cache."""
    needed = budget = None
    checkpoint = 0
    try:
        from server.model_browser import compat, gguf_kv, service

        budget = service.memory_budget_bytes()
        with open(model_path, "rb") as f:
            shape = gguf_kv.kv_shape(gguf_kv.read_metadata(f))
        if shape is not None:
            checkpoint = gguf_kv.checkpoint_bytes(shape)
        kv = gguf_kv.kv_cache_bytes(shape, n_ctx) if shape else None
        needed = compat.needed_bytes(_weights_bytes(model_path), kv)
    except Exception as e:
        log.debug("Could not size llama-server caches for %s: %s", model_path, e)
    checkpoints, cache_mib = cache_caps(needed, budget, checkpoint)
    return ["--ctx-checkpoints", str(checkpoints), "--cache-ram", str(cache_mib)]


def ensure_serving(key: str, n_ctx: int | None = None) -> str:
    """Guarantee ``key`` is being served and return its base URL.

    Reuses the running process when it already serves this key at this context
    size; otherwise stops it and starts a new one (only one model is resident).
    Blocking, a cold start loads gigabytes of weights, so call it off the event
    loop. Raises LlamaServerUnavailable with the fix, or RuntimeError with the
    subprocess log tail when the model itself fails to load.
    """
    global _proc, _log_path

    from server.local.registry import local_models
    from server.local.runtime import MODELS_DIR, ensure_downloaded, requested_n_ctx

    models = local_models()
    if key not in models:
        raise RuntimeError(f"Unknown local model: {key}")
    meta = models[key]
    # Explicit request > the user's last slider choice (sticky, kept in
    # runtime.py) > the model's ctx > 32768. Without the sticky tier a lazy
    # chat-turn start would restart the server at the model default even
    # though the badge shows the user's choice. 32768 is the default, not a
    # floor: the full tool pool alone renders ~17.2K tokens, so a 16K window
    # rejects the first turn.
    target_ctx = int(n_ctx or requested_n_ctx() or meta.get("ctx") or 32768)

    with _lock:
        if (
            _proc is not None
            and _proc.poll() is None
            and _state["key"] == key
            and _state["n_ctx"] == target_ctx
        ):
            return f"http://{_HOST}:{_state['port']}"

    # Serialize the whole (re)start. Without this, N concurrent loads of the same
    # model (the UI fired four /api/local-model/load for local_gemma at once) each
    # run stop()+spawn, so every call kills the previous call's freshly spawned
    # server ~1s in and none survives to become healthy ("failed to become
    # ready"). Holding _load_lock across stop→spawn→wait makes duplicates
    # coalesce: the first loads it, the rest re-check below and reuse it.
    with _load_lock:
        # Re-check under the load lock: a concurrent call we queued behind may have
        # just brought up exactly what we want, so don't stop-and-restart it.
        with _lock:
            if (
                _proc is not None
                and _proc.poll() is None
                and _state["key"] == key
                and _state["n_ctx"] == target_ctx
            ):
                return f"http://{_HOST}:{_state['port']}"

        exe = ensure_available()
        # Fetch weights before spawning: a missing GGUF would otherwise surface as
        # an opaque subprocess exit, and the download can take a long time.
        model_path = ensure_downloaded(key)

        stop()  # one resident model at a time

        port = _free_port()
        os.makedirs(os.path.join(MODELS_DIR, ".logs"), exist_ok=True)
        log_path = os.path.join(MODELS_DIR, ".logs", f"llama-server-{key}.log")
        caps = _cache_cap_args(model_path, target_ctx)
        from server.local.vision import projector_to_load

        projector = projector_to_load(key)
        cmd = [
            exe,
            "--model",
            model_path,
            # --jinja is what activates the model's own chat template AND upstream's
            # per-family tool-call parser. Without it, tools are not parsed at all.
            "--jinja",
            "--host",
            _HOST,
            "--port",
            str(port),
            "--ctx-size",
            str(target_ctx),
            # ONE slot. The default is 4, and each slot gets its own KV cache, so
            # the default quadruples KV memory for a single-user desktop app,
            # enough to OOM Metal on an 18GB machine at a large context. One
            # request at a time is also what the UI does.
            "--parallel",
            "1",
            # Reuse cached prompt prefixes across turns via KV shifting, so a
            # follow-up turn doesn't re-prefill the whole system+tools prompt.
            "--cache-reuse",
            "256",
            # Extract reasoning into a separate channel instead of leaking the raw
            # thought markers into the answer.
            "--reasoning-format",
            "auto",
            # Prompt cache and checkpoints sized to the fit budget (see cache_caps).
            *caps,
            # The vision projector, when the entry has one on disk and the
            # user did not turn vision off (server/local/vision.py).
            *(["--mmproj", projector] if projector else []),
        ]
        # Last, so an override in the environment wins over the flags above.
        extra = os.environ.get("WHISPER_LLAMA_SERVER_ARGS", "").split()
        cmd.extend(extra)

        log.info(
            "Starting llama-server for %s (n_ctx=%d, %s) on port %d; log -> %s",
            key,
            target_ctx,
            " ".join(caps),
            port,
            log_path,
        )
        logfile = open(log_path, "w")
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=logfile,
                stderr=subprocess.STDOUT,
                # Own process group so a signal aimed at our shell/parent doesn't
                # take the model server down mid-turn.
                start_new_session=True,
            )
        except Exception as e:
            logfile.close()
            raise RuntimeError(f"Could not start llama-server: {e}") from e

        with _lock:
            _proc = proc
            _log_path = log_path
            _state.update(key=key, port=port, n_ctx=target_ctx)

        if not _wait_healthy(port, proc, time.monotonic() + _STARTUP_TIMEOUT):
            tail = log_tail()
            stop()
            raise RuntimeError(
                f"llama-server failed to become ready for {key}. Last log lines:\n{tail}"
            )
        vision = _probe_vision(port)
        with _lock:
            if _proc is proc:
                _state["vision"] = vision
        log.info("llama-server ready for %s on port %d (vision: %s).", key, port, vision)
        return f"http://{_HOST}:{port}"


def _strip_reasoning_markers(text: str) -> str:
    """Drop a model's reasoning-channel markers (and any reasoning ahead of the
    close marker) from one-shot content.

    Observed on the non-streaming endpoint: when upstream's reasoning parser does
    not claim a model's thought channel, ``reasoning_content`` comes back empty and
    the content arrives as ``"<channel|>the real answer"``, sometimes with the
    whole thought block ahead of it. Callers here want clean prose or JSON (session
    summaries, one-shot extraction), so keep only what follows the LAST close marker
    and drop any stray markers. Text without markers is returned untouched.
    """
    if not text:
        return text
    for close in ("<channel|>", "</think>"):
        if close in text:
            text = text.rsplit(close, 1)[1]
    for stray in ("<|channel>thought", "<|channel>", "<think>", "<|think|>"):
        text = text.replace(stray, "")
    return text.strip()


def reap_orphans() -> int:
    """Kill leftover llama-server processes serving OUR models. Returns the count.

    The lifespan shutdown hook stops the child on a graceful exit, but SIGKILL
    (force quit, OOM killer, `kill -9`) skips it, and because the child runs in
    its own session it survives, holding gigabytes and its port forever. Called
    at startup so a hard-killed run cleans up after itself.

    Matching is deliberately narrow: only processes whose ``--model`` path is
    inside our models directory. A llama-server the user runs for their own
    purposes is never touched.
    """
    from server.local.runtime import MODELS_DIR

    try:
        out = subprocess.run(
            ["ps", "-axo", "pid=,args="], capture_output=True, text=True, timeout=20
        ).stdout
    except Exception as e:  # pragma: no cover - environment dependent
        log.debug("Could not scan for llama-server orphans: %s", e)
        return 0

    # Both spellings of the models directory count. The child is spawned with
    # MODELS_DIR joined as-is (runtime.gguf_path), so that is the path ps reports;
    # when the checkout sits behind a symlink (a worktree under /tmp, a symlinked
    # home or dev directory) the resolved path is a different string, and matching
    # on realpath alone walks straight past our own orphan.
    markers = {MODELS_DIR, os.path.realpath(MODELS_DIR)}
    killed = 0
    for line in out.splitlines():
        line = line.strip()
        if not line or "llama-server" not in line:
            continue
        pid_str, _, args = line.partition(" ")
        if not pid_str.isdigit() or not any(m in args for m in markers):
            continue
        pid = int(pid_str)
        if pid == os.getpid():
            continue
        try:
            os.kill(pid, signal.SIGTERM)
            killed += 1
            log.info("Reaped orphaned llama-server (pid %d) from a previous run.", pid)
        except (ProcessLookupError, PermissionError) as e:
            log.debug("Could not reap llama-server pid %d: %s", pid, e)
    return killed

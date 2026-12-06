import asyncio
import logging
import os
import threading
from contextlib import asynccontextmanager

# Stop on anything but macOS on Apple silicon BEFORE any third-party or server
# module loads, so an unsupported machine gets one clear message (fail closed).
from server.infrastructure.platform_guard import require_macos_arm64

require_macos_arm64()

from fastapi import FastAPI
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles

from server.agents.routes import router as agents_router
from server.approval.bootstrap import register_defaults as register_approval_defaults
from server.approval.router import router as approval_router
from server.attachments import cleanup_loop
from server.attachments import router as attachments_router
from server.buddy import router as buddy_router
from server.capture_helper import router as capture_helper_router
from server.chat import router as chat_router
from server.chat.compact_route import router as compact_router
from server.chat.compaction_log import router as compaction_log_router
from server.chat.request_snapshots import router as request_snapshots_router
from server.code_tools.status import router as code_tools_router
from server.code_tools.turn_checks import router as code_checks_router
from server.costs.routes import router as cost_router
from server.cron_scheduler import init_scheduler
from server.cron_scheduler import router as cron_router
from server.diarization.routes import router as speakers_router
from server.doctor import router as doctor_router
from server.git.router import router as git_router
from server.goals.routes import router as goals_router
from server.hooks.routes import router as hooks_router
from server.index import init_index_scheduler
from server.index import router as index_router
from server.infrastructure.async_tasks import spawn
from server.infrastructure.config import router as config_router
from server.infrastructure.config_raw_routes import router as config_raw_router
from server.infrastructure.data_retention import router as data_retention_router
from server.infrastructure.feature_flags import router as feature_flags_router
from server.infrastructure.log_format import configure_logging
from server.infrastructure.paths import bootstrap_home
from server.infrastructure.sessions import router as sessions_router
from server.lsp_proxy import router as lsp_proxy_router
from server.mcp import mcp_manager
from server.mcp_routes import router as mcp_router
from server.memory.router import memory_router
from server.migrations.runner import run_migrations
from server.model_browser import router as model_browser_router
from server.models_manager import router as models_manager_router
from server.notifications import router as notifications_router
from server.onboarding.routes import router as onboarding_router
from server.plans.routes import router as plans_router
from server.plugins import init_plugins
from server.plugins import router as plugins_router
from server.preview.manager import preview_manager
from server.preview.routes import router as preview_router
from server.preview.screencast import router as preview_screencast_router
from server.security.permissions import router as permissions_router
from server.skills import init_skills, whisper_md_router
from server.skills import router as skills_router
from server.stream_tunnel import router as stream_tunnel_router
from server.tasks.routes import router as background_tasks_router
from server.tasks_tracker import router as tasks_router
from server.terminal import router as terminal_router
from server.update_check import router as update_check_router
from server.websocket import router as ws_router
from server.workflows.routes import router as workflows_router
from server.workspace import router as workspace_router

configure_logging()
log = logging.getLogger("whisper-studio")

# ── Packaged-app bootstrap ───────────────────────────────────────────────────
# Runs at import, before anything reads the config or spawns a subprocess:
#  * bootstrap_home() seeds $WHISPER_HOME (config/pricing/rules/skills + the
#    directory tree) on first run; a no-op in a dev checkout (env unset).
#    The Mac shell already puts WHISPER_BIN_DIR (the bundle's binary dir)
#    first on PATH, so library-internal spawns (e.g. mlx_whisper's bare
#    "ffmpeg" call) resolve to the bundled binaries.
bootstrap_home()
# Adopt the user's login-shell environment: PATH is widened with their real
# tool locations (Homebrew, pipx, nvm, …) so spawned commands resolve under the
# minimal environment a GUI-launched .app inherits, and the full environment
# is kept for MCP servers. Packaged mode only.
from server.infrastructure.binaries import load_login_shell_env  # noqa: E402

load_login_shell_env()


class _QuietPollAccessLog(logging.Filter):
    """Drop uvicorn access-log lines for high-frequency UI poll endpoints so an
    in-progress index (the dialog polls index status every 2s) doesn't bury the
    terminal. Only these pure-polling GETs are hidden; every other request —
    builds, connects, removes, errors — still logs normally."""

    # GET paths, with or without a query string. Status-qualified so a
    # failing poll (non-200) still logs. The preview poll alone was 75% of a
    # 221K-line backend.log before it was quieted here and slowed in
    # useDockLiveWatcher.
    _NOISY = (
        "/api/workspace/index/status",
        "/api/preview/sessions",
        "/api/workspace/status",
        "/api/notifications/unread-count",
    )

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:
            return True  # keep a line this filter cannot read
        if 'HTTP/1.1" 200' not in msg:
            return True
        return not any(f'"GET {p} ' in msg or f'"GET {p}?' in msg for p in self._NOISY)


def _raise_fd_soft_limit() -> None:
    """Bump RLIMIT_NOFILE soft to the hard cap so a burst of agents
    can't exhaust the macOS default of 256 file descriptors.

    Without the bump, a team-agent spawn cascades:
        [Errno 24] Too many open files
        -> sqlite "unable to open database file"
        -> "Could not connect to bedrock-runtime…" (socket() returns 24)
        -> "Failed to resolve …" (resolver also needs sockets)

    Each agent owns its own toolchain (boto3 pool, sqlite handle,
    ripgrep / git subprocesses), so the headroom multiplies fast.
    macOS hard limit is normally 10240+, so raising the soft cap to
    match is free and dramatically reduces the chance of hitting
    the wall during a parallel team run.
    """
    try:
        import resource

        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        if hard == resource.RLIM_INFINITY:
            target = 4096
        elif soft < hard:
            target = hard
        else:
            target = soft
        if target > soft:
            resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
            log.info("RLIMIT_NOFILE raised from %d to %d (hard=%s)", soft, target, hard)
    except Exception as exc:
        log.warning("failed to raise RLIMIT_NOFILE: %s", exc)


_raise_fd_soft_limit()


def _trust_system_certs() -> None:
    """Verify TLS against the OS trust store (the macOS keychain), not only the
    bundled certifi CA list.

    The packaged runtime is python-build-standalone, which knows nothing of the
    keychain, so behind a TLS-intercepting corporate proxy every HTTPS fetch
    failed CERTIFICATE_VERIFY_FAILED while the same sites opened fine in the
    browser. truststore swaps ssl.SSLContext for one that also consults the
    system store, so urllib (WebFetch), requests (Tavily) and httpx (the OpenAI
    SDK) all pick it up without per-call changes. Must run before any of them
    build a context, hence module import time. A failure stops the boot with
    its reason.

    The injection alone broke every Bedrock call: botocore builds the ORIGINAL
    ssl.SSLContext, whose property setters recursed once the module global
    named truststore's subclass ("maximum recursion depth exceeded" on every
    chat turn). server.infrastructure.tls repairs those setters right after
    injecting, and undoes the injection (then raises) if the repair cannot be
    proven.
    """
    from server.infrastructure.tls import install_system_trust

    install_system_trust()


_trust_system_certs()


def _import_hub_once() -> None:
    """Import huggingface_hub's API modules once, on this thread, at boot.

    huggingface_hub loads its submodules lazily, and that lazy import is not
    thread-safe: Discover fans one search out over about twenty threads, and
    when they all made the first import at once it failed with a circular
    import error. The failure stuck for the life of the process, so every
    later search, repo page and download came back empty. Importing here
    first leaves the threads nothing to race on. Costs about 0.7 s of boot.
    """
    import huggingface_hub

    huggingface_hub.HfApi  # noqa: B018 (the lazy attribute import is the point)
    huggingface_hub.HfFileSystem  # noqa: B018


_import_hub_once()

# Import executor modules to trigger registration. Each module registers
# tool executors as a side effect of being imported. A module that fails to
# import stops the boot with its traceback (every dependency is pinned).
import importlib  # noqa: E402 (must come after configure_logging)

_EXECUTOR_MODULES = (
    "server.executors.web",
    "server.executors.code",
    "server.executors.content",
    "server.executors.terminal",
    "server.executors.tool_script",  # ToolScript (programmatic tool calling)
    "server.documents.executors",  # InspectDocument
    "server.prompt_tools",  # VerifyChange / Artifact.build / ActionsSetup
    "server.executors.preview",  # metadata-only — dispatch is in tool_router.py
    "server.search",  # Grep / Glob
    "server.index",  # SemanticSearch
    "server.rules_tools",  # Remember (the user's rules under ~/.whisper)
    "server.agent_tools.skill_tools",  # Skill.list, for tool scripts (chat uses tool_router.py)
)

for _modname in _EXECUTOR_MODULES:
    importlib.import_module(_modname)

BASE_DIR = os.path.dirname(os.path.dirname(__file__))


def _warm_transcription_models() -> None:
    """Warm Parakeet and the speaker encoder at startup, nothing else.

    Parakeet is the streaming/record engine (config alias ``"streaming"``); loading
    it here makes the first mic/record click instant, and the speaker encoder
    labels every recorded sentence. Every other model stays lazy and loads on
    first real use: Whisper (only used for file transcription, and not the default
    engine) downloads/loads on demand, and the chat/index models load when a turn
    or a build needs them. Keeping startup to one GPU model also avoids the MPS
    memory contention that could OOM an index build (the speaker encoder runs
    on the CPU).

    Both are warmed only when Parakeet is the active record engine; if the
    user has switched the engine to Whisper, nothing is eager-loaded at startup
    (Whisper still loads lazily on first record).
    """
    from server.asr import get_backend, resolve_name
    from server.infrastructure.config import get as config_value
    from server.models_manager import catalog

    if resolve_name(config_value("transcription_backend")) != "parakeet":
        return
    # Warm only when the weights are already on disk. preload() would otherwise
    # trigger the 2.3 GB download at boot — on a fresh install downloading is
    # the user's call (Models panel or first record), never a boot side-effect.
    entry = catalog.get_entry("parakeet")
    if entry is None or not catalog.is_installed(entry):
        log.info("Parakeet not downloaded yet; skipping startup warmup")
        return
    try:
        get_backend("parakeet").preload()
    except Exception as e:
        log.warning("Parakeet warmup failed: %s", e)
    # The speaker encoder too: it labels every recorded sentence, and left
    # lazy it loaded on the first sentence of each launch (3 to 4 s in field
    # logs). Small (tens of MB, CPU), and only when already on disk.
    from server import diarization
    from server.diarization import embedder

    key = (
        "ecapa_speaker" if embedder.configured_name() == embedder.NAME_ECAPA else "redimnet_speaker"
    )
    speaker_entry = catalog.get_entry(key)
    if speaker_entry is None or not catalog.is_installed(speaker_entry):
        return
    try:
        diarization.preload()
    except Exception as e:
        log.warning("Speaker model warmup failed: %s", e)


def _start_parent_watchdog() -> None:
    """Exit when the process that launched us is gone.

    The macOS app shell sets WHISPER_PARENT_PID to its own pid. Its quit path
    SIGTERMs us, but a SIGKILLed or crashed shell sends nothing — the backend
    would linger headless, holding the port and any resident model. Reparenting
    (getppid() changing away from the shell's pid) is the reliable signal; on
    it, stop llama-server and exit. Not started in dev (env var unset)."""
    raw = os.environ.get("WHISPER_PARENT_PID", "").strip()
    if not raw:
        return
    try:
        parent_pid = int(raw)
    except ValueError:
        log.warning("Ignoring non-numeric WHISPER_PARENT_PID=%r", raw)
        return

    def _watch() -> None:
        import time

        while os.getppid() == parent_pid:
            time.sleep(5)
        log.info("Parent shell (pid %d) is gone; shutting down", parent_pid)
        try:
            from server.local import serving

            serving.stop()
        except Exception:
            # The process exits next either way; the log keeps the reason.
            log.exception("Stopping the on-device model server failed")
        os._exit(0)

    threading.Thread(target=_watch, name="parent-watchdog", daemon=True).start()


def _seed_bundled_models() -> None:
    """First-launch copy of the always-on speech models shipped in the app.

    build_app.sh stages the language-ID and speaker-encoder snapshots into
    ``<backend>/models-bundled/``; on boot, any bundled model directory that
    is missing from the live models root is copied over, so those models are
    present before the first recording without a download. A dir that already
    exists is left alone (the per-model ensure functions heal partial copies).
    A copy that fails is removed and stops the boot with its reason. Source
    checkouts have no models-bundled dir (setup.sh downloads the language-ID,
    speaker-encoder and ReDimNet2 models instead), so this does nothing there."""
    import shutil

    from server.infrastructure.paths import models_root

    src_root = os.path.join(BASE_DIR, "models-bundled")
    if not os.path.isdir(src_root):
        return
    dst_root = models_root()
    os.makedirs(dst_root, exist_ok=True)
    for name in sorted(os.listdir(src_root)):
        src = os.path.join(src_root, name)
        dst = os.path.join(dst_root, name)
        if not os.path.isdir(src) or os.path.exists(dst):
            continue
        try:
            shutil.copytree(src, dst)
        except BaseException:
            shutil.rmtree(dst, ignore_errors=True)  # never leave a half copy
            raise
        log.info("Seeded bundled model %s", name)


def _old_config_notice_list() -> list[tuple[str, str]]:
    """Every startup notice about old settings, from the config layer and from
    the on-device model entries. A check that fails is logged and skipped."""
    notices: list[tuple[str, str]] = []
    try:
        from server.infrastructure.config import old_config_notices

        notices += old_config_notices()
    except Exception as e:
        log.warning("Checking for old config settings failed: %s", e)
    try:
        from server.model_browser.install import small_model_tool_notices

        notices += small_model_tool_notices()
    except Exception as e:
        log.warning("Checking small on-device models for tool calling failed: %s", e)
    return notices


def _report_old_config() -> None:
    """Say at startup that an old config file, key or value is ignored, instead
    of skipping it quietly: a log line on every start, and a bell notification
    the first time only (record_notification_once). This report never writes
    the user's config.user.json; the user decides what to change. (The one
    startup write to that file for an old value is a numbered migration that
    converts a retired value once: server/migrations/033.)"""
    from server.notifications import record_notification_once

    for title, message in _old_config_notice_list():
        log.warning("%s: %s", title, message)
        try:
            record_notification_once(
                source="config", title=title, message=message, status="warning"
            )
        except Exception as e:  # the log line above already carries the notice
            log.warning("Could not show the notice %r in the app: %s", title, e)


@asynccontextmanager
async def lifespan(app):
    # Installed here (not at import) so it survives uvicorn's own logging
    # dictConfig, which runs before the lifespan and would otherwise reset the
    # access logger's filters.
    logging.getLogger("uvicorn.access").addFilter(_QuietPollAccessLog())
    # Quiet a cosmetic third-party flood: pdfminer (via MarkItDown) logs a
    # FontBBox warning for every malformed font descriptor while extracting
    # scanned/older PDFs during folder indexing. Harmless; keep ERROR+ only.
    logging.getLogger("pdfminer").setLevel(logging.ERROR)
    run_migrations()
    # Migration 028 moved every transcript out of the database: give the
    # space back once (a no-op when the file holds little free space).
    from server.infrastructure.storage_migration import compact_database
    from server.migrations.runner import DB_PATH as _SESSIONS_DB

    if compact_database(_SESSIONS_DB):
        log.info("sessions.db compacted")
    # The session files are the sessions; the table is their index. A file
    # that was copied in, restored or removed while the app was closed shows
    # in the session list from this start on.
    from server.infrastructure.sessions import sync_index

    _added, _removed = sync_index()
    if _added or _removed:
        log.info("Session index: %d added, %d removed to match the files", _added, _removed)
    _seed_bundled_models()
    # Close any compaction bracket a crash left open, so the per-session
    # compaction logs never claim an in-flight compaction that died silently.
    from server.chat.compaction_log import reconcile_orphans

    reconcile_orphans()
    # Old settings (an old config.json, retired keys and values, small on-device
    # models still set to call tools) are reported, never rewritten: apart
    # from a numbered migration that converts a retired value once (033, run
    # by run_migrations above), startup leaves config.user.json exactly as
    # the user saved it.
    _report_old_config()
    init_skills()
    init_plugins(app)
    # Start the git file watcher and point it at the connected workspace.
    # Watches .git/HEAD, .git/config, and the current branch ref — pushes
    # invalidations to the SSE subscribers so the UI updates within ~1s
    # of any out-of-band git change, without polling.
    from server.git.watcher import git_watcher
    from server.workspace import get_workspace_path

    git_watcher.start()
    git_watcher.set_workspace(get_workspace_path())
    # The file tree's own watcher: workspace_changed frames for every visible
    # change under the connected folder, so the tree and the open tabs follow
    # the disk without a refresh (server/workspace/watcher.py).
    from server.workspace.watcher import workspace_watcher

    workspace_watcher.set_workspace(get_workspace_path())
    # A previous run killed with SIGKILL (force quit / OOM) never ran the
    # shutdown hook below, leaving its on-device model server alive and holding
    # gigabytes. Reap those before anything else needs the memory.
    from server.local import serving

    await asyncio.to_thread(serving.reap_orphans)
    cleanup_task = asyncio.create_task(cleanup_loop())
    # Starts the configured MCP servers, then keeps them matched to
    # mcp_servers.json (edits from any source apply without a restart).
    mcp_task = asyncio.create_task(mcp_manager.run())
    # Warm the transcription stack in the background so the first
    # recording doesn't pay model-load latency. The websocket path loads
    # everything lazily anyway, so a warmup failure only costs the first
    # user a wait — best-effort by design.
    spawn(asyncio.to_thread(_warm_transcription_models), name="model-warmup")
    # Local chat models: config entries and weights on disk become one set.
    from server.model_browser import disk_sync

    spawn(asyncio.to_thread(disk_sync.reconcile_quietly), name="model-disk-sync")
    _start_parent_watchdog()
    # Unified background-task framework: capture the server loop for
    # thread-safe session-event emission, then reconcile leases left
    # 'running' by a previous server process (dead shell pids fail cleanly,
    # surviving ones are re-adopted).
    from server.tasks.events import init_task_service
    from server.tasks.registry import reconcile_on_boot

    await init_task_service()
    reconcile_on_boot()

    # Flip orphaned workflow runs (server died mid-run) to 'stale'; journals
    # stay resumable.
    from server.workflows.manager import reconcile_stale as _wf_reconcile

    _wf_reconcile()
    # Prune notifications past the retention window (30 days).
    from server.notifications import gc_old as _notifications_gc

    _notifications_gc()
    await init_scheduler()
    await init_index_scheduler()
    # Record our PID so the background index-refresh agent (launchd) knows the
    # app is running and stays idle, avoiding a double refresh of the same index.
    from server.index import agent as index_agent

    index_agent.mark_app_running()
    # If the app moved or was updated since the agent was registered, the plist
    # bakes stale paths (interpreter, code dir, log path) — re-register it.
    index_agent.heal_if_stale()
    yield
    index_agent.mark_app_stopped()
    git_watcher.stop()
    workspace_watcher.stop()
    # Stop the on-device model server before the loop tears down; an orphaned
    # one would keep holding its port and gigabytes of weights.
    try:
        serving.stop()
    except Exception:  # shutdown goes on; the log keeps the reason
        log.exception("Stopping the on-device model server failed")
    # Stop the config watcher first so it cannot start a server while the
    # rest are being shut down.
    mcp_task.cancel()
    await asyncio.gather(mcp_task, return_exceptions=True)
    await mcp_manager.stop_all()
    await preview_manager.stop_all()
    cleanup_task.cancel()
    # Wait for the cancellations to actually take effect before the
    # event loop tears down. Without an awaited gather, uvicorn may
    # close the loop while these tasks are still resolving CancelError,
    # leaving "Task was destroyed but it is pending" warnings — or
    # worse, half-done cleanup. ``return_exceptions=True`` keeps a
    # noisy cancellation from masking the shutdown path.
    await asyncio.gather(cleanup_task, return_exceptions=True)


app = FastAPI(lifespan=lifespan)

# Reject cross-site requests (CSRF / DNS-rebinding defense). The API is
# unauthenticated and bound to localhost; this stops a malicious web page you
# visit from POSTing to http://localhost:<port>/api/... and triggering, e.g.,
# the command-execution endpoints. See server/infrastructure/security.py.
from server.infrastructure.security import origin_guard  # noqa: E402

app.middleware("http")(origin_guard)

# Mount all routers
app.include_router(agents_router)
app.include_router(config_router)
app.include_router(config_raw_router)
app.include_router(data_retention_router)
app.include_router(request_snapshots_router)
app.include_router(compaction_log_router)
app.include_router(compact_router)
app.include_router(mcp_router)
app.include_router(skills_router)
app.include_router(whisper_md_router)
app.include_router(onboarding_router)
app.include_router(memory_router)
app.include_router(workspace_router)
app.include_router(attachments_router)
app.include_router(chat_router)
app.include_router(sessions_router)
app.include_router(ws_router)
app.include_router(stream_tunnel_router)
app.include_router(capture_helper_router)
app.include_router(speakers_router)
app.include_router(permissions_router)
app.include_router(hooks_router)
app.include_router(goals_router)
app.include_router(workflows_router)
app.include_router(tasks_router)
app.include_router(background_tasks_router)
app.include_router(notifications_router)
app.include_router(cron_router)
app.include_router(models_manager_router)
# The in-app model browser (search HF → pick a quant → install). Its routes live
# under /api/models/browse/*, a distinct sub-path from the manager's /{key}
# routes above, so the two never collide.
app.include_router(model_browser_router)
app.include_router(index_router)
app.include_router(plugins_router)
app.include_router(code_tools_router)
app.include_router(code_checks_router)
app.include_router(lsp_proxy_router)
app.include_router(terminal_router)
app.include_router(buddy_router)
app.include_router(doctor_router)
app.include_router(update_check_router)
app.include_router(git_router)
app.include_router(feature_flags_router)
app.include_router(cost_router)
app.include_router(approval_router)
app.include_router(preview_router)
app.include_router(preview_screencast_router)
app.include_router(plans_router)

# Register declarative approval specs for built-in workspace tools.
# This is a function call (not a side-effect of import) so test code can
# register a fresh set without import-order surprises.
register_approval_defaults()


# Static files. Vite emits content-hashed filenames under dist/assets, so those
# are safe to cache immutably for a year (a new build = a new filename). Every
# other file keeps its name across builds (static/style.css, static/modules,
# fonts), so it is revalidated on each load: the Mac app keeps one origin
# across launches (sticky port), and heuristic caching let WebKit show the
# previous version's stylesheets and page after an update.
_NO_CACHE = "no-cache"


class _CachedStatic(StaticFiles):
    async def get_response(self, path, scope):
        resp = await super().get_response(path, scope)
        if resp.status_code == 200:
            if "assets/" in path:
                resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
            else:
                resp.headers["Cache-Control"] = _NO_CACHE
        return resp


app.mount("/static", _CachedStatic(directory=os.path.join(BASE_DIR, "static")), name="static")

# The bundled documentation site (docs/ in the repo, staged next to server/ in
# the packaged app). Served for the in-app docs panel and the @docs references;
# every install ships it, so a missing site stops the boot.
from server.docs_qa import docs_dir as _docs_dir  # noqa: E402

_docs = _docs_dir()
if not _docs:
    raise RuntimeError(
        "The documentation site (docs/index.html) is missing: the install is incomplete."
    )
app.mount("/docs-site", StaticFiles(directory=_docs, html=True), name="docs-site")


def _spa_index_response() -> Response:
    react_index = os.path.join(BASE_DIR, "static", "dist", "index.html")
    if os.path.exists(react_index):
        # The page names the hashed bundles, so it must never be served stale.
        return FileResponse(react_index, headers={"Cache-Control": _NO_CACHE})
    return Response(
        content="Frontend build missing. Run: npm install && npm run build",
        status_code=503,
        media_type="text/plain",
    )


@app.get("/")
async def index():
    # Serve the React build; without one there is nothing to serve.
    return _spa_index_response()


@app.get("/favicon.ico")
async def favicon():
    return Response(status_code=204)


@app.get("/health")
async def health():
    return {"status": "ok"}


if __name__ == "__main__":
    import uvicorn

    os.chdir(BASE_DIR)
    port = int(os.environ.get("PORT", 41430))
    # Bind to localhost by default so the dev server isn't exposed on
    # every coffee-shop / hotel / conference Wi-Fi the laptop joins.
    # Power users wanting LAN access set HOST=0.0.0.0 explicitly, and list the
    # LAN origin in WHISPER_TRUSTED_ORIGINS (the origin guard refuses it
    # otherwise):
    #
    #   HOST=0.0.0.0 WHISPER_TRUSTED_ORIGINS=... bash setup.sh --prod
    host = os.environ.get("HOST", "127.0.0.1")
    # uvicorn closes idle keep-alive sockets after 5s by default, which is
    # shorter than most of the UI's poll intervals (4s, 5s, 10s, 15s, 30s,
    # 60s). The browser holds those sockets open across the gap and picks
    # one up again for the next request; when its pick lands on the same
    # tick as the server's teardown, the request dies at the transport
    # layer with no response at all ("Load failed" in the WebView). It hit
    # whatever request happened to grab the dying socket, which is why it
    # looked random. 75s clears the slowest poll with room to spare.
    uvicorn.run(app, host=host, port=port, timeout_keep_alive=75)

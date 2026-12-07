"""
Cron scheduler for Whisper Studio.

Schedules recurring tasks using APScheduler.

A job's ``schedule`` is a discriminated union:

    {"type": "interval", "seconds": 1800}                       # every N (anchored)
    {"type": "cron", "hour": 9, "minute": 0,                    # wall-clock, tz-aware
     "day_of_week": "mon-fri", "tz": "America/New_York"}
    {"type": "at", "run_at": "2026-07-06T09:00:00",             # one-shot, auto-disables
     "tz": "America/New_York"}

Timezone defaults to the host system zone (from /etc/localtime) unless a
``cron_timezone`` config value or a per-job ``schedule.tz`` overrides it, so
"daily at 09:00" fires at the intended local hour and stays correct across DST.
"""

import asyncio
import json
import logging
import os
import tempfile
import threading
import uuid
from datetime import UTC, datetime

from fastapi import APIRouter

from server.approval.markers import approval_request

# The run loop lives in cron_runner.py (kept out of this file for the size
# budget): an asyncio coroutine over the shared chat/engine turn loop,
# scheduled as a tracked task via _spawn_cron_run below. Cron.run reaches back
# for load_cron_jobs / _push_result / _server_loop / mark_running / mark_done
# LAZILY, so this module-level import is not a cycle.
from server.cron_runner import _execute_cron_prompt
from server.cron_schedule import (
    _parse_dt,
    _zone,
    compute_next_run,
    cron_catch_up_due,
    entry_fault,
    reject_interval_minutes,
    schedule_label,
    stored_job_fault,
)
from server.cron_schedule import (
    build_trigger as _build_trigger,
)

# Schedule-domain logic (timezone, validation, labels, triggers, next-run)
# lives in cron_schedule.py to keep this runtime file under the size budget.
# Aliased so existing call sites read unchanged.
from server.cron_schedule import (
    validate_schedule as _validate_schedule,
)
from server.infrastructure.paths import data_root

log = logging.getLogger("whisper-studio")

router = APIRouter(prefix="/api/cron", tags=["cron"])

DATA_DIR = data_root()
CRON_PATH = os.path.join(DATA_DIR, "cron_jobs.json")

_scheduler = None

# Captured at init_scheduler() so background threads can dispatch coroutines
# (append_message) and live-publish events from outside the event loop.
_server_loop: asyncio.AbstractEventLoop | None = None

# Serializes read-modify-write on cron_jobs.json so a concurrent
# toggle+delete+create can't last-write-wins over each other.
_CRON_FILE_LOCK = threading.Lock()

# The jobs with a live run in this process. Only the functions below touch
# it (mark_running, mark_done, is_running, run_state): it guards against a
# run-now firing on top of a still-running execution (the scheduled path is
# already guarded by APScheduler max_instances=1) and is what Stop and the
# Settings list read.
_IN_PROGRESS_LOCK = threading.Lock()
_in_progress: set[str] = set()

# History text for a run whose outcome write failed: mark_done closes its
# lease with this.
UNRECORDED_OUTCOME = "[interrupted] the run ended without recording its outcome"


def mark_running(job_id: str, task: asyncio.Task | None) -> bool:
    """Claim ``job_id`` for one run driven by ``task``. False when a run of
    it is already live.

    The stop handle is registered at the same instant, so a stop request in
    the run's setup window is never lost.
    """
    from server import cron_events

    with _IN_PROGRESS_LOCK:
        if job_id in _in_progress:
            return False
        _in_progress.add(job_id)
        cron_events.open_run(job_id, task)
    return True


def mark_done(job_id: str, run_id: str) -> None:
    """Release a run claimed by mark_running, on every exit path.

    Backstop first: every exit path records the outcome through
    _push_result, which logs and swallows a failed history write. The lease
    is closed here if it is still open, BEFORE the job leaves the set, so
    history never says 'running' for a run that is gone. A lease already
    closed is left as it is (first writer wins).
    """
    from server import cron_events, cron_history

    try:
        cron_history.finish_run(run_id, status="failed", text=UNRECORDED_OUTCOME)
    except Exception as exc:
        log.warning("cron: failed to close run lease %s: %s", run_id, exc)
    cron_events.close_run(job_id)
    with _IN_PROGRESS_LOCK:
        _in_progress.discard(job_id)


def is_running(job_id: str) -> bool:
    with _IN_PROGRESS_LOCK:
        return job_id in _in_progress


def _utc_now_iso() -> str:
    # Trailing Z for parity with how the frontend renders timestamps.
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _is_past(iso: str | None) -> bool:
    """True when an ISO timestamp is at or before now (UTC)."""
    if not iso:
        return False
    try:
        dt = _parse_dt(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt <= datetime.now(UTC)
    except Exception:
        return False


def _at_job_already_fired(job: dict) -> bool:
    """A one-shot 'at' job that can no longer arm: it has fired (fired_at or
    last_run set), or its instant has already passed."""
    sch = job.get("schedule") or {}
    if sch.get("type") != "at":
        return False
    if job.get("fired_at") or job.get("last_run"):
        return True
    return _is_past(sch.get("run_at"))


def _next_run_iso(job: dict) -> str | None:
    """Next fire time for a job: null when disabled or in the old format, else
    the live scheduler's value (falling back to a pure projection)."""
    if not job.get("enabled", True) or not _has_schedule(job):
        return None
    jid = job.get("id")
    if _scheduler is not None and jid:
        j = _scheduler.get_job(jid)
        if j is not None and j.next_run_time is not None:
            return j.next_run_time.isoformat()
    projected = compute_next_run(job.get("schedule") or {})
    # A projection at or before now never arms (a one-shot 'at' whose instant
    # has passed projects its own past run_at). Report no next run rather than a
    # stale timestamp the UI would count down from.
    if _is_past(projected):
        return None
    return projected


# ── Persistence ──────────────────────────────────────────────────────────────

# A job stored in the old format (interval_minutes, no schedule) is listed but
# never scheduled or run, and the app never changes it on disk.
OLD_JOB_NOTICE_TITLE = "Old scheduled job is not run"
OLD_JOB_ERROR = (
    "This job has no schedule (the old interval_minutes format), so it cannot run. "
    "Give it a schedule, or delete it and create it again."
)


def _has_schedule(job: dict) -> bool:
    """False for a job in the old format (no schedule dict)."""
    return isinstance(job.get("schedule"), dict)


def _report_old_jobs(jobs: list[dict]) -> None:
    """One notice per stored job in the old format. Nothing on disk changes."""
    from server.notifications import old_format_notice

    for job in jobs:
        if _has_schedule(job):
            continue
        name = job.get("name") or job.get("id") or "(unnamed)"
        old_format_notice(
            title=OLD_JOB_NOTICE_TITLE,
            message=(
                f"The job '{name}' in {CRON_PATH} has interval_minutes and no schedule, "
                "an old format the app no longer reads, so it is not scheduled or run. "
                "The file is left as it is. Edit the job and give it a schedule, or "
                "delete it and create it again."
            ),
        )


class CronJobsUnreadable(RuntimeError):
    """cron_jobs.json exists but cannot be read as a job list. Reading it as
    empty would let the next write replace every stored job."""


class _StoredJobs(list):
    """The jobs of one read of cron_jobs.json. ``kept`` holds the entries that
    are not jobs, each with its place in the file, so a write puts them back."""

    kept: tuple[tuple[int, object], ...] = ()


_logged_entry_faults: set[tuple[str, int, str]] = set()


def load_cron_jobs() -> list[dict]:
    """The jobs as stored, unchanged (old-format jobs included). A missing
    file is no jobs; a file that cannot be read raises CronJobsUnreadable. An
    entry that is not a job (entry_fault) is left out and logged once; it
    stays in the file."""
    try:
        with open(CRON_PATH) as f:
            data = json.load(f)
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as e:
        raise CronJobsUnreadable(f"{CRON_PATH} cannot be read: {e}") from e
    entries = data.get("jobs", []) if isinstance(data, dict) else None
    if not isinstance(entries, list):
        raise CronJobsUnreadable(f"{CRON_PATH} does not hold a job list")
    jobs, kept = _StoredJobs(), []
    for place, entry in enumerate(entries):
        fault = entry_fault(entry)
        if fault is None:
            jobs.append(entry)
            continue
        kept.append((place, entry))
        if (CRON_PATH, place, fault) not in _logged_entry_faults:
            _logged_entry_faults.add((CRON_PATH, place, fault))
            log.warning(
                "cron: entry %d of %s is not a job (%s); it is left as it is and not used",
                place + 1,
                CRON_PATH,
                fault,
            )
    jobs.kept = tuple(kept)
    return jobs


def save_cron_jobs(jobs: list[dict]):
    """Atomic write (temp file + os.replace) so a crash can't truncate."""
    os.makedirs(DATA_DIR, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=DATA_DIR, prefix=".cron_jobs.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump({"jobs": jobs}, f, indent=2)
        os.replace(tmp, CRON_PATH)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _mutate_jobs(fn):
    """Locked read-modify-write on cron_jobs.json. ``fn(jobs)`` mutates the list
    in place and returns any result value, which this returns. The file is
    written only when ``fn`` changed something, so a no-op (a refused change, a
    deleted session that owned no runnable job) leaves it as it is. ``fn`` gets
    the jobs only: an entry that is not a job goes back to its place."""
    with _CRON_FILE_LOCK:
        jobs = load_cron_jobs()
        before = json.dumps(jobs, sort_keys=True, default=str)
        result = fn(jobs)
        if json.dumps(jobs, sort_keys=True, default=str) != before:
            entries = list(jobs)
            for place, entry in getattr(jobs, "kept", ()):
                entries.insert(min(place, len(entries)), entry)
            save_cron_jobs(entries)
        return result


# ── Inline-in-chat delivery ──────────────────────────────────────────────────


def _resolve_target_session(session_id: str) -> str:
    """Where a firing's card should land: the owning session, unless it was
    deleted or archived — then the pinned Scheduled Reports inbox."""
    try:
        from server.infrastructure.sessions import ensure_cron_inbox, get_session_meta

        if not session_id:
            return ensure_cron_inbox()
        meta = get_session_meta(session_id)
        if meta is None or meta.get("archived"):
            return ensure_cron_inbox()
        return session_id
    except Exception:
        return session_id


def _emit_cron_event(
    session_id: str,
    *,
    event_type: str,
    cron_id: str,
    cron_name: str,
    schedule_label_str: str | None = None,
    next_run: str | None = None,
    text: str | None = None,
    status: str | None = None,
    run_id: str | None = None,
    duration_ms: int | None = None,
) -> None:
    """Persist a cron_event row into chat_history AND publish it live.

    The persisted row matches the frontend ChatMessage shape (``cronEvent``
    nested, empty ``content``, mirrored ``timestamp``); the event-bus event is
    ``{type: "cron_event", cronEvent: {...}}`` so the SSE drainers can
    discriminate it. Safe to call from any thread. No-ops if the loop hasn't
    been captured yet.
    """
    if not session_id:
        return

    timestamp = _utc_now_iso()
    payload: dict = {
        "event_type": event_type,
        "cron_id": cron_id,
        "cron_name": cron_name,
        "timestamp": timestamp,
    }
    if schedule_label_str is not None:
        payload["schedule_label"] = schedule_label_str
    if next_run is not None:
        payload["next_run"] = next_run
    if text is not None:
        payload["text"] = text
    if status is not None:
        payload["status"] = status
    if run_id is not None:
        payload["run_id"] = run_id
    if duration_ms is not None:
        payload["duration_ms"] = duration_ms

    # Delegates to the generalized session-event service (persist + publish);
    # the payload shape above is unchanged so the frontend needs no changes.
    from server.tasks.events import emit_session_event

    emit_session_event(session_id, role="cron_event", payload_key="cronEvent", payload=payload)


def _push_result(
    job: dict,
    text: str,
    status: str = "ok",
    *,
    run_id: str,
    duration_ms: int | None = None,
):
    """Record a finished run to cron_runs AND surface it inline in the owning
    (or inbox) session."""
    job_id = job.get("id", "")
    job_name = job.get("name", "(unknown)")
    session_id = job.get("session_id", "")
    sch = job.get("schedule") or {}
    next_run = _next_run_iso(job)

    target = _resolve_target_session(session_id)

    try:
        from server import cron_history
        from server.infrastructure.config import load_config

        max_runs = int(load_config().get("cron_max_runs_per_job", 200))
        cron_history.finish_run(
            run_id,
            status=status,
            text=text,
            duration_ms=duration_ms,
            next_run=next_run,
            max_per_job=max_runs,
        )
    except Exception as exc:
        log.warning("cron: failed to record run history: %s", exc)

    if target:
        _emit_cron_event(
            target,
            event_type="cron_fired",
            cron_id=job_id or job_name,
            cron_name=job_name,
            schedule_label_str=schedule_label(sch),
            next_run=next_run,
            text=text,
            status=status,
            run_id=run_id,
            duration_ms=duration_ms,
        )


# ── Scheduler ────────────────────────────────────────────────────────────────


async def init_scheduler():
    global _scheduler, _server_loop
    try:
        _server_loop = asyncio.get_running_loop()
    except RuntimeError:
        _server_loop = None

    # Boot pass: reconcile EVERY 'running' lease regardless of age — the
    # scheduler was down and can't own any, even one opened just before restart.
    try:
        from server import cron_history

        reconciled = cron_history.reconcile_interrupted()
        if reconciled:
            log.info("cron: reconciled %d interrupted run(s) to failed", reconciled)
    except Exception as exc:
        log.warning("cron: history init failed: %s", exc)

    try:
        jobs = load_cron_jobs()
    except CronJobsUnreadable as e:
        # Boot goes on with nothing armed; the Settings list and every cron
        # change report the same error until the file is fixed.
        log.error("cron: no jobs scheduled: %s", e)
        jobs = []
    # A job that cannot be read is logged and left out of each step below. It
    # stays on disk and in the Settings list, where the user can fix it.
    faults = [(job, stored_job_fault(job)) for job in jobs]
    for job, fault in faults:
        if fault:
            log.warning(
                "cron: stored job %r is not scheduled and is left as it is: %s",
                job.get("name") or job.get("id"),
                fault,
            )
    jobs = [job for job, fault in faults if not fault]
    _report_old_jobs(jobs)
    from server.cron_missed import report_missed_runs

    try:
        report_missed_runs(jobs)
    except Exception as exc:
        # The notice is a report: a failure to write it never stops the jobs.
        log.warning("cron: missed-run notice failed: %s", exc)
    from apscheduler.schedulers.asyncio import AsyncIOScheduler

    _scheduler = AsyncIOScheduler()
    _scheduler.start()
    for job in jobs:
        if job.get("enabled", True):
            _add_job_to_scheduler(job, catch_up=True)
    log.info("Cron scheduler started with %d jobs", len(jobs))


def _spawn_cron_run(job_id: str) -> None:
    """Start `_execute_cron_prompt` as a tracked asyncio task on the server's
    event loop, from whichever thread the caller is on.

    `_make_runner`'s `_run` (below) is itself an async job function, so
    APScheduler's AsyncIOExecutor schedules it directly onto the loop via
    ``loop.create_task`` (confirmed against apscheduler.executors.asyncio —
    a NON-coroutine job function is what falls back to the executor's
    thread pool) — meaning `_run` already runs on `_server_loop` and could
    call `asyncio.create_task` directly. But `run_job_now` (the "run now"
    button, and the `Cron.run` tool dispatched through
    server.tool_router -> execute_cron_tool, which runs on a worker thread
    via `_submit`/`loop.run_in_executor`) can reach this from OFF the loop.
    Hopping through `call_soon_threadsafe` when needed makes this safe from
    either kind of caller. Uses `server.infrastructure.async_tasks.spawn`
    (not a bare `create_task`) so the task survives GC and a failure is
    logged instead of silently vanishing.
    """
    if _server_loop is None:
        log.warning("cron: cannot start run for %s — server loop unavailable", job_id)
        return

    def _spawn_tracked() -> None:
        import contextvars

        from server.agents.tool_access import read_only_scope
        from server.approval.agent_asks import asks_in_chat_scope
        from server.infrastructure.async_tasks import spawn
        from server.tasks.owner import run_owned

        # A scheduled run is its own unattended turn, never a plan-mode one
        # and never the run of an agent that asks in its chat. The
        # scheduler's timer can carry the context of whatever call last
        # changed it (a Cron.create from a plan-mode turn or from such an
        # agent), so the run starts from a copy with both scopes off.
        context = contextvars.copy_context()
        context.run(read_only_scope.set, False)
        context.run(asks_in_chat_scope.set, False)
        # Its commands are its own: a chat Stop in the job's session spares them.
        spawn(
            run_owned(f"cron:{job_id}", _execute_cron_prompt(job_id)),
            name=f"cron-run-{job_id}",
            context=context,
        )

    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    if running is _server_loop:
        _spawn_tracked()
    else:
        _server_loop.call_soon_threadsafe(_spawn_tracked)


def _make_runner(job_id: str):
    async def _run(_job_id=job_id):
        def _mark(jobs):
            for j in jobs:
                if j.get("id") == _job_id:
                    j["last_run"] = _utc_now_iso()
                    j["run_count"] = j.get("run_count", 0) + 1
                    # One-shot 'at' jobs disable BEFORE executing so a crash in
                    # the fire→persist window can't re-deliver on restart.
                    if (j.get("schedule") or {}).get("type") == "at":
                        j["enabled"] = False
                        j["fired_at"] = _utc_now_iso()
                    log.info("Cron '%s' triggered (session=%s)", j.get("name"), j.get("session_id"))
                    return dict(j)
            return None

        # Off the loop: this coroutine runs directly on the server's event
        # loop (see _spawn_cron_run's docstring), so a synchronous
        # _mutate_jobs call here (file lock + write) would block every other
        # coroutine on the process for its duration.
        job = await asyncio.to_thread(_mutate_jobs, _mark)
        if job is None:
            return
        _spawn_cron_run(_job_id)

    return _run


def _add_job_to_scheduler(job: dict, *, catch_up: bool = False):
    if not _scheduler:
        return
    fault = stored_job_fault(job)
    if fault:
        # The same rule as at startup: a job the app cannot read never arms.
        log.warning("cron: job %r is not scheduled: %s", job.get("name") or job.get("id"), fault)
        return
    if not job.get("enabled", True) or not _has_schedule(job):
        return
    sch = job["schedule"]
    # Never re-arm a one-shot that already fired or whose instant has passed.
    if sch.get("type") == "at":
        if job.get("fired_at"):
            return
        try:
            run_at = _parse_dt(sch["run_at"])
            if run_at.tzinfo is None:
                run_at = run_at.replace(tzinfo=_zone(sch.get("tz")))
            if run_at <= datetime.now(UTC):
                return
        except Exception:
            return
    from server.infrastructure.config import load_config

    grace = int(load_config().get("cron_misfire_grace_sec", 3600))
    try:
        trigger = _build_trigger(sch, last_run_iso=job.get("last_run"))
        # Wall-clock catch-up (boot only): a cron job whose fire fell during
        # downtime gets a fresh future-only trigger and would skip it (interval
        # jobs self-heal via their past start_date). Replay the missed fire ONCE
        # before arming the trigger (whose next fire is strictly future, so no
        # double-fire); gated on catch_up so create/update never runs retroactively.
        if catch_up and cron_catch_up_due(sch, job.get("last_run"), grace):
            log.info("cron: catch-up fire for '%s' (missed during downtime)", job.get("name"))
            # _run is now a coroutine function (see _make_runner) — calling it
            # only builds the coroutine object, it does not run it. This call
            # site (init_scheduler, at boot) is already on the server's event
            # loop, so schedule it as a tracked task instead of silently
            # dropping the catch-up fire.
            from server.infrastructure.async_tasks import spawn

            spawn(_make_runner(job["id"])(), name=f"cron-catchup-{job['id']}")
        _scheduler.add_job(
            _make_runner(job["id"]),
            trigger=trigger,
            id=job["id"],
            replace_existing=True,
            coalesce=True,
            max_instances=1,
            misfire_grace_time=grace,
        )
    except Exception as e:
        log.error("Failed to schedule job '%s': %s", job.get("name"), e)


def _remove_job_from_scheduler(job_id: str):
    if not _scheduler:
        return
    from apscheduler.jobstores.base import JobLookupError

    try:
        _scheduler.remove_job(job_id)
    except JobLookupError:
        pass  # not armed (paused, fired one-shot, old format): nothing to remove


def run_job_now(job_id: str) -> dict:
    """Fire a job off-schedule, right now. Returns a status dict."""
    jobs = load_cron_jobs()
    job = next((j for j in jobs if j.get("id") == job_id), None)
    if not job:
        return {"error": "job not found"}
    if not _has_schedule(job):
        return {"error": OLD_JOB_ERROR}
    if is_running(job_id):
        return {"error": "job is already running"}
    _spawn_cron_run(job_id)
    return {"started": True, "job_id": job_id}


def on_session_deleted(session_id: str) -> None:
    """Session-delete cascade: disable + flag orphaned every job that owned this
    session (never hard-delete — the user may re-home it), and repoint its run
    history to the inbox so nothing is lost."""
    if not session_id:
        return

    def _orphan(jobs):
        changed = []
        for j in jobs:
            # An old-format job never runs and is left as stored.
            if j.get("session_id") == session_id and _has_schedule(j):
                j["enabled"] = False
                j["orphaned"] = True
                changed.append(j.get("id", ""))
        return changed

    changed = _mutate_jobs(_orphan)
    for jid in changed:
        _remove_job_from_scheduler(jid)
    if changed:
        try:
            from server import cron_history
            from server.infrastructure.sessions import ensure_cron_inbox

            cron_history.repoint_session(session_id, ensure_cron_inbox())
        except Exception as exc:
            log.warning("cron: repoint run history failed: %s", exc)


# ── Public job shape (API) ───────────────────────────────────────────────────


def run_state(job_id: str) -> str | None:
    """'running' only while this process runs the job, else the last recorded
    outcome (None when it never ran).

    Stop acts on the live run, so the history row alone never makes a job
    'running': a lease left open with no live run (its outcome write failed)
    reads as 'failed', the status boot reconcile gives it. Decided under the
    in-progress lock: a run marks itself in progress before it opens its
    lease, so a new run cannot open one between the two checks.
    """
    from server import cron_history

    with _IN_PROGRESS_LOCK:
        if job_id in _in_progress:
            return "running"
        status = cron_history.last_status(job_id)
    return "failed" if status == "running" else status


def _job_public(job: dict) -> dict:
    """Enrich a stored job for the API: schedule label, next run, run state,
    and owning-session presence/title."""
    out = dict(job)
    if _has_schedule(job):
        out["schedule_label"] = schedule_label(job["schedule"])
    else:
        # An old-format job never runs, so the API shows it off, whatever the
        # stored file says.
        out["schedule_label"] = "not scheduled (old format)"
        out["enabled"] = False
        out["old_format"] = True
    out["next_run"] = _next_run_iso(job)
    jid = job.get("id", "")
    out["run_state"] = run_state(jid)
    sid = job.get("session_id", "")
    from server.infrastructure.sessions import get_session_meta

    meta = get_session_meta(sid) if sid else None
    out["session_exists"] = meta is not None
    out["session_title"] = meta.get("title") if meta else None
    return out


# ── Tools exposed to Claude ──────────────────────────────────────────────────

_SCHEDULE_TOOL_SCHEMA = {
    "type": "object",
    "description": (
        "When to run. One of: "
        "{type:'interval', every_minutes:N} for 'every N minutes'; "
        "{type:'cron', hour:H, minute:M, day_of_week:D} for a wall-clock time — "
        "day_of_week is '*' (daily), 'mon-fri' (weekdays), 'sat,sun' (weekends), "
        "a single day like 'mon', or a list 'mon,thu'; hour/minute may be a comma "
        "string for multiple times ('9,16'); "
        "{type:'at', run_at:'YYYY-MM-DDTHH:MM:SS'} for a one-time run. "
        "Examples: 'daily at 9am' -> {type:'cron',hour:9,minute:0}; "
        "'weekdays at noon' -> {type:'cron',hour:12,day_of_week:'mon-fri'}; "
        "'every Monday 8am' -> {type:'cron',hour:8,day_of_week:'mon'}; "
        "'every 30 min' -> {type:'interval',every_minutes:30}. "
        "Timezone is the host system zone unless you pass tz (IANA name)."
    ),
    "properties": {
        "type": {"type": "string", "enum": ["interval", "cron", "at"]},
        "every_minutes": {"type": "number"},
        "hour": {"type": ["integer", "string"]},
        "minute": {"type": ["integer", "string"]},
        "day_of_week": {"type": "string"},
        "run_at": {"type": "string"},
        "tz": {"type": "string", "description": "IANA name; omit to use the host timezone"},
    },
}

CRON_TOOLS = [
    {
        "name": "Cron.create",
        "description": (
            "Schedule a recurring or one-time task. Runs the prompt on the given "
            "schedule (wall-clock times supported, e.g. daily at 9am)."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Unique job name"},
                "prompt": {
                    "type": "string",
                    "description": "The instruction to execute on each trigger",
                },
                "schedule": _SCHEDULE_TOOL_SCHEMA,
            },
            "required": ["name", "prompt"],
        },
    },
    {
        "name": "Cron.update",
        "description": "Edit an existing cron job's prompt and/or schedule and/or enabled state.",
        "input_schema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Current job name to edit"},
                "new_name": {"type": "string"},
                "prompt": {"type": "string"},
                "schedule": _SCHEDULE_TOOL_SCHEMA,
                "enabled": {"type": "boolean"},
            },
            "required": ["name"],
        },
    },
    {
        "name": "Cron.run",
        "description": "Run a cron job once right now, off its schedule.",
        "input_schema": {
            "type": "object",
            "properties": {"name": {"type": "string", "description": "Job name to run"}},
            "required": ["name"],
        },
    },
    {
        "name": "Cron.list",
        "description": "List all scheduled cron jobs with their schedules and next run.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "Cron.delete",
        "description": "Delete a scheduled cron job by name.",
        "input_schema": {
            "type": "object",
            "properties": {"name": {"type": "string", "description": "Job name to delete"}},
            "required": ["name"],
        },
    },
]


def _validate_job_model(model: str | None) -> str:
    """Per-job model override: must be a configured Anthropic chat model
    (the unattended loop only speaks the Anthropic InvokeModel API).
    Returns the validated key or '' (use the default fallback chain)."""
    key = (model or "").strip()
    if not key:
        return ""
    from server.infrastructure.config import load_config

    chat_models = load_config().get("chat_models", {})
    resolved = str(chat_models.get(key, ""))
    if "anthropic" not in resolved.lower():
        raise ValueError(
            f"model '{key}' is not a configured Anthropic chat model; "
            "cron jobs support Anthropic models only"
        )
    return key


def _create_job(name, prompt, schedule, session_id, model: str = "") -> dict:
    job = {
        "id": str(uuid.uuid4())[:8],
        "name": name,
        "prompt": prompt,
        "schedule": schedule,
        "enabled": True,
        "orphaned": False,
        "run_count": 0,
        "created_at": _utc_now_iso(),
        "last_run": None,
        "session_id": session_id,
        "model": model,
    }
    _mutate_jobs(lambda jobs: jobs.append(job))
    _add_job_to_scheduler(job)
    _emit_cron_event(
        session_id,
        event_type="cron_created",
        cron_id=job["id"],
        cron_name=name,
        schedule_label_str=schedule_label(schedule),
        next_run=_next_run_iso(job),
    )
    return job


def execute_cron_tool(
    tool_name: str, tool_input: dict, session_id: str = "", gate: bool = True
) -> str:
    """Run a cron tool. ``gate`` True (the model's tool call, via tool_router)
    routes the mutations (create/update/run) through the approval gate so they
    follow the permission mode (category "cron"); the HTTP routes, where the
    person in Settings IS the approval, pass gate=False to apply the change
    inline. Reads (list) and a delete are never gated."""
    if tool_name == "Cron.create":
        from server.cron_runner import SCHEDULED_RUNS
        from server.infrastructure.cloud_guard import cloud_refusal

        # A job created in Local mode could only ever fail when it fires
        # (Cron.run refuses there too), so say so now instead.
        refusal = cloud_refusal(SCHEDULED_RUNS)
        if refusal:
            return json.dumps({"error": refusal})
        name = tool_input.get("name", "").strip()
        prompt = tool_input.get("prompt", "").strip()
        if not name or not prompt:
            return json.dumps({"error": "name and prompt required"})
        if not session_id:
            return json.dumps({"error": "session_id is required to create a cron job"})
        if any(j.get("name") == name for j in load_cron_jobs()):
            return json.dumps({"error": f"Job '{name}' already exists. Delete it first."})
        try:
            reject_interval_minutes(tool_input)
            schedule = _validate_schedule(tool_input.get("schedule"))
        except ValueError as e:
            return json.dumps({"error": str(e)})
        try:
            model = _validate_job_model(tool_input.get("model"))
        except ValueError as e:
            return json.dumps({"error": str(e)})
        # Validated. The model's tool call follows the permission mode
        # (category "cron"): the gate asks in every mode but bypass, denies in
        # dontAsk, and refuses an unattended run; _do_cron_create makes the job
        # once allowed. The HTTP route (a person in Settings) applies it inline.
        payload = {
            "action": "Cron.create",
            "name": name,
            "prompt": prompt,
            "schedule": schedule,
            "model": model,
            "session_id": session_id,
        }
        if gate:
            return approval_request(payload)
        return _cron_create_apply(payload)

    if tool_name == "Cron.update":
        name = tool_input.get("name", "").strip()
        job = next((j for j in load_cron_jobs() if j.get("name") == name), None)
        if not job:
            return json.dumps({"error": f"No cron job named '{name}'"})
        patch: dict = {}
        if tool_input.get("new_name", "").strip():
            new_name = tool_input["new_name"].strip()
            # Mirror Cron.create's uniqueness rule: a rename can't collide with a
            # DIFFERENT job's name (renaming a job to its own name is a no-op).
            if any(
                j.get("name") == new_name and j.get("id") != job["id"] for j in load_cron_jobs()
            ):
                return json.dumps({"error": f"Job '{new_name}' already exists."})
            patch["name"] = new_name
        if tool_input.get("prompt", "").strip():
            patch["prompt"] = tool_input["prompt"].strip()
        if "enabled" in tool_input:
            patch["enabled"] = bool(tool_input["enabled"])
        try:
            reject_interval_minutes(tool_input)
        except ValueError as e:
            return json.dumps({"error": str(e)})
        if tool_input.get("schedule") is not None:
            try:
                patch["schedule"] = _validate_schedule(tool_input["schedule"])
            except ValueError as e:
                return json.dumps({"error": str(e)})
        # An old-format job never runs: a change that does not give it a schedule
        # is refused, so it cannot look switched on while it never fires.
        if "schedule" not in patch and not _has_schedule(job):
            return json.dumps({"error": OLD_JOB_ERROR})
        if tool_input.get("model") is not None:
            try:
                patch["model"] = _validate_job_model(tool_input.get("model"))
            except ValueError as e:
                return json.dumps({"error": str(e)})
        # Validated. The update follows the permission mode (category "cron")
        # for the model; the HTTP route applies it inline.
        payload = {
            "action": "Cron.update",
            "job_id": job["id"],
            "patch": patch,
            "name": name,
            "session_id": session_id,
        }
        if gate:
            return approval_request(payload)
        return _cron_update_apply(payload)

    if tool_name == "Cron.run":
        name = tool_input.get("name", "").strip()
        job = next((j for j in load_cron_jobs() if j.get("name") == name), None)
        if not job:
            return json.dumps({"error": f"No cron job named '{name}'"})
        # Refused before any approval card: an old-format job cannot run.
        if not _has_schedule(job):
            return json.dumps({"error": OLD_JOB_ERROR})
        # Triggering an unattended run now follows the permission mode
        # (category "cron") for the model; the HTTP route fires it inline.
        payload = {
            "action": "Cron.run",
            "job_id": job["id"],
            "name": name,
            "session_id": session_id,
        }
        if gate:
            return approval_request(payload)
        return _cron_run_apply(payload)

    if tool_name == "Cron.list":
        return json.dumps(
            {
                "jobs": [_job_public(j) for j in load_cron_jobs()],
                "scheduler_active": _scheduler is not None,
            }
        )

    if tool_name == "Cron.delete":
        name = tool_input.get("name", "")
        deleted = _delete_jobs(lambda j: j.get("name") == name)
        if session_id:
            for j in deleted:
                _emit_cron_event(
                    session_id,
                    event_type="cron_deleted",
                    cron_id=j.get("id", ""),
                    cron_name=j.get("name", name),
                    schedule_label_str=schedule_label(j.get("schedule")),
                )
        return json.dumps({"deleted": len(deleted), "name": name})

    return json.dumps({"error": f"Unknown cron tool: {tool_name}"})


def _apply_job_update(job_id: str, patch: dict) -> dict | None:
    """Merge a patch into a job under lock, then atomically reschedule.

    Preserves run_count/last_run/created_at (the user's history). When the
    schedule changes, the interval anchor resets to now (last_run cleared) so
    the new cadence doesn't fire off a stale last_run.
    """

    def _merge(jobs):
        for j in jobs:
            if j.get("id") == job_id:
                schedule_changed = "schedule" in patch and patch["schedule"] != j.get("schedule")
                j.update(patch)
                if schedule_changed:
                    j["last_run"] = None
                    j.pop("fired_at", None)
                return dict(j)
        return None

    updated = _mutate_jobs(_merge)
    if updated is None:
        return None
    _remove_job_from_scheduler(job_id)
    if updated.get("enabled", True):
        _add_job_to_scheduler(updated)
    return updated


def _delete_jobs(pred) -> list[dict]:
    """Remove jobs matching pred; returns the removed jobs."""

    def _do(jobs):
        deleted = [j for j in jobs if pred(j)]
        jobs[:] = [j for j in jobs if not pred(j)]
        return deleted

    deleted = _mutate_jobs(_do)
    for j in deleted:
        _remove_job_from_scheduler(j.get("id", ""))
    # Purge the deleted jobs' run history so their rows don't leak into the
    # recent-runs feed (the sidebar unread badges) forever.
    if deleted:
        try:
            from server import cron_history

            cron_history.delete_job_runs([j.get("id", "") for j in deleted])
        except Exception as exc:
            log.warning("cron: failed to purge run history for deleted jobs: %s", exc)
    return deleted


# ── Approval executors for the cron tools ────────────────────────────────────
# Cron.create/Cron.update/Cron.run follow the permission mode (category
# "cron"): the gate asks in every mode but bypass, denies in dontAsk, and lets
# the auto classifier decide. execute_cron_tool validates the input and returns
# a [WS_APPROVAL] payload; these executors do the mutation once the mode (or a
# person) allows it, and refuse an unattended run with no person to ask.


def _cron_create_apply(payload: dict) -> str:
    """Make the job and return the result JSON. Shared by the HTTP route
    (execute_cron_tool gate=False) and the approval executor below."""
    job = _create_job(
        payload.get("name", ""),
        payload.get("prompt", ""),
        payload.get("schedule"),
        payload.get("session_id", ""),
        model=payload.get("model"),
    )
    return json.dumps(
        {
            "created": True,
            "job": _job_public(job),
            "schedule_label": schedule_label(payload.get("schedule")),
            "next_run": _next_run_iso(job),
        }
    )


def _cron_update_apply(payload: dict) -> str:
    updated = _apply_job_update(payload.get("job_id", ""), payload.get("patch") or {})
    if not updated:
        return json.dumps({"error": "update failed"})
    session_id = payload.get("session_id") or ""
    if session_id:
        _emit_cron_event(
            session_id,
            event_type="cron_updated",
            cron_id=updated["id"],
            cron_name=updated.get("name", payload.get("name", "")),
            schedule_label_str=schedule_label(updated.get("schedule")),
            next_run=_next_run_iso(updated),
        )
    return json.dumps({"updated": True, "job": _job_public(updated)})


def _cron_run_apply(payload: dict) -> str:
    return json.dumps(run_job_now(payload.get("job_id", "")))


async def _do_cron_create(payload: dict):
    from server.approval.spec import ApprovalOutcome, refuse_if_agent

    refusal = refuse_if_agent(payload, what="Scheduling a job")
    if refusal:
        return refusal
    return ApprovalOutcome(ok=True, output=_cron_create_apply(payload))


async def _do_cron_update(payload: dict):
    from server.approval.spec import ApprovalOutcome, refuse_if_agent

    refusal = refuse_if_agent(payload, what="Changing a scheduled job")
    if refusal:
        return refusal
    result = json.loads(_cron_update_apply(payload))
    if "error" in result:
        return ApprovalOutcome(ok=False, error=result["error"])
    return ApprovalOutcome(ok=True, output=json.dumps(result))


async def _do_cron_run(payload: dict):
    from server.approval.spec import ApprovalOutcome, refuse_if_agent

    refusal = refuse_if_agent(payload, what="Running a scheduled job now")
    if refusal:
        return refusal
    return ApprovalOutcome(ok=True, output=_cron_run_apply(payload))


def register_cron_approval() -> None:
    """ApprovalSpecs for the cron mutation tools (category "cron"), called from
    server/approval/bootstrap.py's register_defaults()."""
    from server.approval.registry import register
    from server.approval.spec import ApprovalSpec

    register(
        "Cron.create",
        ApprovalSpec(
            category="cron",
            preview="text",
            summary=lambda p: (
                f"Schedule job '{p.get('name', '?')}' ({schedule_label(p.get('schedule'))})"
            ),
            executor=_do_cron_create,
            risk_hint="high",
            payload_fields=["name", "prompt", "schedule", "model", "session_id"],
        ),
    )
    register(
        "Cron.update",
        ApprovalSpec(
            category="cron",
            preview="text",
            summary=lambda p: f"Update scheduled job '{p.get('name', '?')}'",
            executor=_do_cron_update,
            risk_hint="medium",
            payload_fields=["job_id", "patch", "name", "session_id"],
        ),
    )
    register(
        "Cron.run",
        ApprovalSpec(
            category="cron",
            preview="text",
            summary=lambda p: f"Run scheduled job '{p.get('name', '?')}' now",
            executor=_do_cron_run,
            risk_hint="medium",
            payload_fields=["job_id", "name", "session_id"],
        ),
    )


# HTTP handlers live in the sibling cron_routes module; importing it registers
# them on ``router`` via decorator side-effects. Imported here (after router and
# the engine/job helpers it depends on are defined) so
# ``from server.cron_scheduler import router`` yields a fully-wired router.
from server import cron_routes  # noqa: E402,F401

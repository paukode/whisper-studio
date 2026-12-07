"""The startup notice for scheduled runs missed while the app was closed.

server/cron_scheduler.py calls report_missed_runs once at boot, before it
arms the jobs. A missed run is never handled in silence: the notice says,
for each job, whether it runs late on its own or waits for the user.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from server.cron_schedule import _parse_dt, _zone, missed_fire

log = logging.getLogger("whisper-studio")

MISSED_NOTICE_TITLE = "Missed scheduled runs"


def _when(moment: datetime, tz: str | None) -> str:
    """A fire time as the user reads it: the job's own time zone."""
    return moment.astimezone(_zone(tz)).strftime("%Y-%m-%d %H:%M %Z").strip()


def _missed_run(job: dict, now: datetime, grace: int) -> tuple[str, str | None] | None:
    """The notice line for one stored job and the missed fire of a recurring
    job (UTC, ISO 8601; None for a one-shot), or None when the job missed
    nothing or its missed fire was reported at an earlier startup. Raises for
    a job that cannot be read (an unknown time zone, a field of the wrong
    kind)."""
    from server.cron_scheduler import _has_schedule

    if not job.get("enabled", True) or not _has_schedule(job):
        return None
    sch = job["schedule"]
    name = job.get("name") or job.get("id") or "(unnamed)"
    if sch.get("type") == "at":
        if job.get("fired_at") or job.get("missed_noticed_at"):
            return None
        run_at = _parse_dt(sch["run_at"])
        if run_at.tzinfo is None:
            run_at = run_at.replace(tzinfo=_zone(sch.get("tz")))
        if run_at > now:
            return None
        return (
            f"'{name}' was due {_when(run_at, sch.get('tz'))} and did not run. "
            "A one-shot never runs late on its own: click 'Run now' in Settings, "
            "Scheduled tasks, to run it, or delete it.",
            None,
        )
    fire = missed_fire(sch, job.get("last_run"), now)
    if fire is None:
        return None
    fire_iso = fire.astimezone(UTC).isoformat()
    if job.get("missed_noticed_fire") == fire_iso:
        return None
    when = _when(fire, sch.get("tz"))
    if sch.get("type") == "interval":
        outcome = "It runs once shortly after startup to make up for it."
    elif (now - fire).total_seconds() <= grace:
        outcome = "It runs once now to make up for it."
    else:
        outcome = (
            f"That is more than {max(1, grace // 60)} minutes ago, so it is not made "
            "up; the job runs again at its next scheduled time."
        )
    return f"'{name}' missed its run at {when}. {outcome}", fire_iso


def report_missed_runs(jobs: list[dict]) -> None:
    """At startup, one bell notice that lists the runs missed while the app
    was closed, and what happens to each:

    - a one-shot whose time passed does not run: the user starts it (Run in
      Scheduled tasks) or deletes it. It is listed once; ``missed_noticed_at``
      on the job keeps the next startup quiet;
    - an interval job makes its missed run up once, shortly after startup;
    - a cron job makes it up only inside the catch-up window
      (``cron_misfire_grace_sec``), and an older missed run is skipped.

    A missed fire of a recurring job is listed once too: ``missed_noticed_fire``
    on the job holds the fire that was reported, and ``last_run`` does not
    change before the next run, so without it each startup until then would
    repeat the notice.

    A stored job that cannot be read is left out and logged: it never stops
    the notice for the other jobs.
    """
    from server.cron_scheduler import _mutate_jobs, _utc_now_iso
    from server.infrastructure.config import load_config

    grace = int(load_config().get("cron_misfire_grace_sec", 3600))
    now = datetime.now(UTC)
    lines: list[str] = []
    one_shots: list[str] = []
    reported_fires: dict[str, str] = {}
    for job in jobs:
        try:
            missed = _missed_run(job, now, grace)
        except Exception as e:
            label = job.get("name") or job.get("id") if isinstance(job, dict) else None
            log.warning("cron: missed-run check skipped for stored job %r: %s", label, e)
            continue
        if missed is None:
            continue
        line, fire_iso = missed
        lines.append(line)
        if fire_iso is None:
            one_shots.append(job.get("id", ""))
        else:
            reported_fires[job.get("id", "")] = fire_iso
    if not lines:
        return
    from server.notifications import record_notification

    # The notice first: a job is marked as reported only when the notice was
    # written, so a failed write is retried at the next startup. A marker
    # that fails to save after the notice can repeat the notice once.
    row = record_notification(
        source="cron",
        title=MISSED_NOTICE_TITLE,
        message="While Whisper Studio was closed:\n" + "\n".join(f"- {ln}" for ln in lines),
        status="warning",
    )
    if row is None:
        return
    stamp = _utc_now_iso()

    def _mark(stored):
        for j in stored:
            if j.get("id") in one_shots:
                j["missed_noticed_at"] = stamp
            elif j.get("id") in reported_fires:
                j["missed_noticed_fire"] = reported_fires[j["id"]]

    _mutate_jobs(_mark)

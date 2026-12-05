"""The startup notice for scheduled runs missed while the app was closed.

server/cron_scheduler.py calls report_missed_runs once at boot, before it
arms the jobs. A missed run is never handled in silence: the notice says,
for each job, whether it runs late on its own or waits for the user.
"""

from __future__ import annotations

from datetime import UTC, datetime

from server.cron_schedule import _parse_dt, _zone, missed_fire

MISSED_NOTICE_TITLE = "Missed scheduled runs"


def _when(moment: datetime, tz: str | None) -> str:
    """A fire time as the user reads it: the job's own time zone."""
    return moment.astimezone(_zone(tz)).strftime("%Y-%m-%d %H:%M %Z").strip()


def report_missed_runs(jobs: list[dict]) -> None:
    """At startup, one bell notice that lists the runs missed while the app
    was closed, and what happens to each:

    - a one-shot whose time passed does not run: the user starts it (Run in
      Scheduled tasks) or deletes it. It is listed once; ``missed_noticed_at``
      on the job keeps the next startup quiet;
    - an interval job makes its missed run up once, shortly after startup;
    - a cron job makes it up only inside the catch-up window
      (``cron_misfire_grace_sec``), and an older missed run is skipped.
    """
    from server.cron_scheduler import _has_schedule, _mutate_jobs, _utc_now_iso
    from server.infrastructure.config import load_config

    grace = int(load_config().get("cron_misfire_grace_sec", 3600))
    now = datetime.now(UTC)
    lines: list[str] = []
    one_shots: list[str] = []
    for job in jobs:
        if not job.get("enabled", True) or not _has_schedule(job):
            continue
        sch = job["schedule"]
        name = job.get("name") or job.get("id") or "(unnamed)"
        if sch.get("type") == "at":
            if job.get("fired_at") or job.get("missed_noticed_at"):
                continue
            try:
                run_at = _parse_dt(sch["run_at"])
                if run_at.tzinfo is None:
                    run_at = run_at.replace(tzinfo=_zone(sch.get("tz")))
            except Exception:
                continue
            if run_at > now:
                continue
            lines.append(
                f"'{name}' was due {_when(run_at, sch.get('tz'))} and did not run. "
                "A one-shot never runs late on its own: click 'Run now' in Settings, "
                "Scheduled tasks, to run it, or delete it."
            )
            one_shots.append(job.get("id", ""))
            continue
        fire = missed_fire(sch, job.get("last_run"), now)
        if fire is None:
            continue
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
        lines.append(f"'{name}' missed its run at {when}. {outcome}")
    if one_shots:
        stamp = _utc_now_iso()

        def _mark(stored):
            for j in stored:
                if j.get("id") in one_shots:
                    j["missed_noticed_at"] = stamp

        _mutate_jobs(_mark)
    if lines:
        from server.notifications import record_notification

        record_notification(
            source="cron",
            title=MISSED_NOTICE_TITLE,
            message="While Whisper Studio was closed:\n" + "\n".join(f"- {ln}" for ln in lines),
            status="warning",
        )

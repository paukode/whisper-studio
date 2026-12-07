"""Runs missed while the app was closed are reported at startup.

Before this, a one-shot whose time passed during downtime was dropped in
silence, and a recurring job made its run up in silence. These tests boot
the real scheduler on a real cron_jobs.json: the jobs file, the trigger
arming, the catch-up fire, the runner that stamps the job and the bell
notice are the app's own. Only the model run at the end of a fire
(``_execute_cron_prompt``) records the call in place of a model turn.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest

import server.cron_scheduler as C
from server import notifications
from server.cron_missed import MISSED_NOTICE_TITLE


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture
def boot(tmp_path, monkeypatch):
    """Boot the scheduler on the jobs given, as a restart does; return the
    job ids whose prompt ran. Each boot shuts its scheduler down."""
    monkeypatch.setattr(C, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(C, "CRON_PATH", str(tmp_path / "cron_jobs.json"))
    ran: list[str] = []

    async def _model_run(job_id: str) -> None:
        ran.append(job_id)

    monkeypatch.setattr(C, "_execute_cron_prompt", _model_run)

    def _boot(settle: float = 0.3) -> list[str]:
        async def _run() -> None:
            await C.init_scheduler()
            # The catch-up fire and the run it starts are tasks on this loop.
            await asyncio.sleep(settle)
            C._scheduler.shutdown(wait=False)

        asyncio.run(_run())
        return ran

    yield _boot
    C._scheduler = None
    C._server_loop = None


def _write_jobs(jobs: list[dict]) -> None:
    with open(C.CRON_PATH, "w") as f:
        json.dump({"jobs": jobs}, f)


def _jobs() -> dict[str, dict]:
    with open(C.CRON_PATH) as f:
        return {j["id"]: j for j in json.load(f)["jobs"]}


def _notices() -> list[dict]:
    return [
        n for n in notifications.list_notifications(limit=50) if n["title"] == MISSED_NOTICE_TITLE
    ]


def _job(job_id: str, name: str, schedule: dict, **extra) -> dict:
    return {
        "id": job_id,
        "name": name,
        "prompt": f"Do the {name.lower()}.",
        "schedule": schedule,
        "session_id": "",
        "enabled": True,
        "created_at": _iso(datetime.now(UTC) - timedelta(days=10)),
        **extra,
    }


def test_a_restart_reports_each_missed_run_and_what_happens_to_it(boot):
    now = datetime.now(UTC)
    three_hours_ago = now - timedelta(hours=3)
    _write_jobs(
        [
            # A one-shot due yesterday: it must not run late on its own.
            _job(
                "oneshot",
                "Quarterly report reminder",
                {"type": "at", "run_at": _iso(now - timedelta(days=1)), "tz": "UTC"},
            ),
            # Every 30 minutes, last run 50 minutes ago: its last fire is
            # inside the catch-up window, so it runs once at boot.
            _job(
                "halfhourly",
                "Inbox sweep",
                {"type": "cron", "minute": "*/30", "hour": "*", "tz": "UTC"},
                last_run=_iso(now - timedelta(minutes=50)),
            ),
            # Daily at the minute three hours ago, last run two days ago: the
            # missed fire is older than the one-hour window, so it waits.
            _job(
                "daily",
                "Standup notes",
                {
                    "type": "cron",
                    "minute": three_hours_ago.minute,
                    "hour": three_hours_ago.hour,
                    "tz": "UTC",
                },
                last_run=_iso(now - timedelta(days=2)),
            ),
            # Every hour, last run five hours ago: it makes the run up once,
            # shortly after startup.
            _job(
                "hourly",
                "Price check",
                {"type": "interval", "seconds": 3600},
                last_run=_iso(now - timedelta(hours=5)),
            ),
            # Ran ten minutes ago, next run in twenty: nothing was missed.
            _job(
                "ontime",
                "Backup check",
                {"type": "interval", "seconds": 1800},
                last_run=_iso(now - timedelta(minutes=10)),
            ),
        ]
    )

    ran = boot()

    notices = _notices()
    assert len(notices) == 1
    text = notices[0]["message"]
    assert "'Quarterly report reminder' was due" in text
    assert "never runs late on its own" in text
    assert "'Inbox sweep' missed its run" in text and "It runs once now" in text
    assert "'Standup notes' missed its run" in text and "is not made up" in text
    assert "'Price check' missed its run" in text and "shortly after startup" in text
    assert "Backup check" not in text

    # What the notice says is what the scheduler did.
    assert ran == ["halfhourly"]
    jobs = _jobs()
    assert jobs["halfhourly"]["run_count"] == 1
    assert "fired_at" not in jobs["oneshot"]
    assert jobs["oneshot"]["enabled"] is True
    assert jobs["oneshot"]["missed_noticed_at"]
    assert "run_count" not in jobs["daily"]


def test_a_missed_one_shot_is_reported_once(boot):
    now = datetime.now(UTC)
    _write_jobs(
        [
            _job(
                "oneshot",
                "Renew the domain",
                {"type": "at", "run_at": _iso(now - timedelta(hours=6)), "tz": "UTC"},
            )
        ]
    )

    assert boot() == []
    assert len(_notices()) == 1

    # The next restart: the user did not act on it yet, and the bell is not
    # filled with the same notice again.
    assert boot() == []
    assert len(_notices()) == 1


def test_a_restart_with_nothing_missed_says_nothing(boot):
    now = datetime.now(UTC)
    _write_jobs(
        [
            _job(
                "later",
                "Send the invoice",
                {"type": "at", "run_at": _iso(now + timedelta(days=1)), "tz": "UTC"},
            ),
            _job(
                "fired",
                "Old reminder",
                {"type": "at", "run_at": _iso(now - timedelta(days=3)), "tz": "UTC"},
                enabled=False,
                fired_at=_iso(now - timedelta(days=3)),
            ),
        ]
    )

    assert boot() == []
    assert _notices() == []


def test_a_weekly_job_missed_three_days_ago_is_reported(boot):
    now = datetime.now(UTC)
    slot = now - timedelta(days=3)
    weekday = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")[slot.weekday()]
    _write_jobs(
        [
            _job(
                "weekly",
                "Weekly digest",
                {
                    "type": "cron",
                    "minute": slot.minute,
                    "hour": slot.hour,
                    "day_of_week": weekday,
                    "tz": "UTC",
                },
                last_run=_iso(now - timedelta(days=10)),
            )
        ]
    )

    # The fire is far outside the catch-up window: it is not run, and the
    # notice still names it.
    assert boot() == []
    notices = _notices()
    assert len(notices) == 1
    text = notices[0]["message"]
    assert "'Weekly digest' missed its run at " + slot.strftime("%Y-%m-%d %H:%M") in text
    assert "is not made up" in text


def test_a_missed_recurring_run_is_reported_once(boot, monkeypatch):
    # The bell joins equal notices of a short time into one row, so this
    # counts the notices the startup records, not the rows.
    recorded: list[str] = []
    real = notifications.record_notification

    def _record(**kwargs):
        recorded.append(kwargs["message"])
        return real(**kwargs)

    monkeypatch.setattr(notifications, "record_notification", _record)
    now = datetime.now(UTC)
    slot = (now - timedelta(days=3)).replace(second=0, microsecond=0)
    weekday = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")[slot.weekday()]
    schedule = {
        "type": "cron",
        "minute": slot.minute,
        "hour": slot.hour,
        "day_of_week": weekday,
        "tz": "UTC",
    }
    _write_jobs(
        [_job("weekly", "Weekly digest", schedule, last_run=_iso(now - timedelta(days=10)))]
    )

    assert boot() == []
    assert len(recorded) == 1
    assert _jobs()["weekly"]["missed_noticed_fire"] == slot.isoformat()

    # The run is not made up, so last_run stays. Each later start of that
    # week must not fill the bell with the same notice.
    assert boot() == []
    assert len(recorded) == 1

    # The fire of the week after is a new fact: it is reported. Here the
    # stored mark is the fire of the week before.
    stored = _jobs()["weekly"]
    stored["missed_noticed_fire"] = (slot - timedelta(days=7)).isoformat()
    _write_jobs([stored])
    assert boot() == []
    assert len(recorded) == 2
    assert _jobs()["weekly"]["missed_noticed_fire"] == slot.isoformat()


def _half_hourly(now: datetime) -> dict:
    """A healthy job whose last fire is inside the catch-up window."""
    return _job(
        "halfhourly",
        "Inbox sweep",
        {"type": "cron", "minute": "*/30", "hour": "*", "tz": "UTC"},
        last_run=_iso(now - timedelta(minutes=50)),
    )


def test_a_stored_job_with_a_bad_time_zone_does_not_stop_the_other_jobs(boot):
    now = datetime.now(UTC)
    overdue = (now - timedelta(hours=2)).isoformat()
    _write_jobs(
        [
            # Stored before the zone of a timestamp with an offset was checked.
            _job("badzone", "Call the bank", {"type": "at", "run_at": overdue, "tz": "Not/AZone"}),
            _job(
                "badcron",
                "Water the plants",
                {"type": "cron", "minute": 0, "hour": 9, "tz": "Not/AZone"},
                last_run=_iso(now - timedelta(days=3)),
            ),
            _half_hourly(now),
        ]
    )

    assert boot() == ["halfhourly"]
    notices = _notices()
    assert len(notices) == 1
    assert "'Inbox sweep' missed its run" in notices[0]["message"]


def test_a_failed_notice_does_not_stop_the_scheduler(boot, monkeypatch):
    now = datetime.now(UTC)
    _write_jobs([_half_hourly(now)])

    def _broken(**_kwargs):
        raise OSError("the notification store is not writable")

    monkeypatch.setattr(notifications, "record_notification", _broken)

    assert boot() == ["halfhourly"]

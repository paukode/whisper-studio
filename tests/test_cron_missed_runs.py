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
    armed: list[str] = []

    async def _model_run(job_id: str) -> None:
        ran.append(job_id)

    monkeypatch.setattr(C, "_execute_cron_prompt", _model_run)

    def _boot(settle: float = 0.3) -> list[str]:
        async def _run() -> None:
            await C.init_scheduler()
            # The catch-up fire and the run it starts are tasks on this loop.
            await asyncio.sleep(settle)
            armed[:] = [j.id for j in C._scheduler.get_jobs()]
            C._scheduler.shutdown(wait=False)

        asyncio.run(_run())
        return ran

    _boot.armed = armed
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


def _weekly_two_minutes(now: datetime) -> tuple[dict, datetime]:
    """A job at two minutes in a row, three days ago, whose first run started
    59.5 s late. Returns the job and the second fire, which it missed."""
    slot = (now - timedelta(days=3)).replace(second=0, microsecond=0)
    if slot.minute == 59:
        slot -= timedelta(minutes=1)
    weekday = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")[slot.weekday()]
    schedule = {
        "type": "cron",
        "minute": f"{slot.minute},{slot.minute + 1}",
        "hour": slot.hour,
        "day_of_week": weekday,
        "tz": "UTC",
    }
    late = (slot + timedelta(seconds=59, microseconds=500_000)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return _job("weekly", "Weekly digest", schedule, last_run=late), slot + timedelta(minutes=1)


def test_the_fire_a_minute_after_a_late_run_is_reported_and_not_replayed(boot):
    job, second = _weekly_two_minutes(datetime.now(UTC))
    _write_jobs([job])

    assert boot() == []
    assert len(_notices()) == 1
    assert _jobs()["weekly"]["missed_noticed_fire"] == second.isoformat()


def test_a_notice_that_was_not_written_is_retried_at_the_next_start(boot, monkeypatch):
    recorded: list[str] = []
    real = notifications.record_notification
    fail = {"on": True}

    def _record(**kwargs):
        if fail["on"]:
            return None
        recorded.append(kwargs["message"])
        return real(**kwargs)

    monkeypatch.setattr(notifications, "record_notification", _record)
    now = datetime.now(UTC)
    job, second = _weekly_two_minutes(now)
    oneshot = _job(
        "oneshot", "Renew the domain", {"type": "at", "run_at": _iso(now - timedelta(hours=6))}
    )
    _write_jobs([job, oneshot])

    assert boot() == []
    jobs = _jobs()
    assert "missed_noticed_fire" not in jobs["weekly"]
    assert "missed_noticed_at" not in jobs["oneshot"]

    fail["on"] = False
    assert boot() == []
    assert len(recorded) == 1
    jobs = _jobs()
    assert jobs["weekly"]["missed_noticed_fire"] == second.isoformat()
    assert jobs["oneshot"]["missed_noticed_at"]

    assert boot() == []
    assert len(recorded) == 1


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


def _raw_entries() -> list:
    with open(C.CRON_PATH) as f:
        return json.load(f)["jobs"]


def test_startup_goes_on_past_entries_it_cannot_read(boot, caplog):
    now = datetime.now(UTC)
    bad_zone = _job(
        "badzone",
        "Water the plants",
        {"type": "cron", "minute": 0, "hour": 9, "tz": "Not/AZone"},
        last_run=_iso(now - timedelta(days=3)),
    )
    missed = _job(
        "oneshot",
        "Renew the domain",
        {"type": "at", "run_at": _iso(now - timedelta(hours=6)), "tz": "UTC"},
    )
    future = _job(
        "future",
        "Send the invoice",
        {"type": "at", "run_at": _iso(now + timedelta(days=1)), "tz": "UTC"},
    )
    _write_jobs([None, bad_zone, missed, future])

    with caplog.at_level("WARNING", logger="whisper-studio"):
        assert boot() == []

    # The healthy future job is armed once, and nothing else is.
    assert boot.armed == ["future"]
    notices = _notices()
    assert len(notices) == 1
    assert "'Renew the domain' was due" in notices[0]["message"]
    assert "Water the plants" not in notices[0]["message"]
    # The notice mark was written, and the two bad entries are as they were,
    # in their places.
    stored = _raw_entries()
    assert stored[0] is None
    assert stored[1] == bad_zone
    assert stored[2]["missed_noticed_at"]
    assert stored[3] == future
    # Each skipped entry is named in the log.
    assert "entry 1 " in caplog.text and "is not an object" in caplog.text
    assert "'Water the plants'" in caplog.text and "Not/AZone" in caplog.text


@pytest.mark.parametrize(
    "entry",
    [
        None,
        "0 9 * * *",
        42,
        ["id", "name"],
        {"id": 7, "name": "Numbered", "schedule": {"type": "interval", "seconds": 600}},
        {"id": ["a"], "name": "Listed", "schedule": {"type": "interval", "seconds": 600}},
        {"id": "x", "name": {"en": "Named"}, "schedule": {"type": "interval", "seconds": 600}},
    ],
)
def test_an_entry_that_is_not_a_job_is_kept_on_disk_and_never_read(boot, entry):
    now = datetime.now(UTC)
    missed = _job(
        "oneshot",
        "Renew the domain",
        {"type": "at", "run_at": _iso(now - timedelta(hours=6)), "tz": "UTC"},
    )
    _write_jobs([entry, missed, entry])

    assert boot() == []
    assert boot.armed == []
    assert len(_notices()) == 1
    stored = _raw_entries()
    assert stored[0] == entry and stored[2] == entry
    assert stored[1]["missed_noticed_at"]
    # The job list that the app works with has the job only.
    assert [j["id"] for j in C.load_cron_jobs()] == ["oneshot"]


@pytest.mark.parametrize(
    "damage",
    [
        {"schedule": "every day at nine"},
        {"schedule": {"type": "sometimes"}},
        {"schedule": {"type": "interval", "seconds": "often"}},
        {"schedule": {"type": "interval"}},
        {"schedule": {"type": "cron", "hour": 25, "minute": 0, "tz": "UTC"}},
        {"schedule": {"type": "cron", "hour": 9, "minute": 0, "tz": 5}},
        {"schedule": {"type": "at", "run_at": 1767258000, "tz": "UTC"}},
        {"schedule": {"type": "at", "run_at": "next Tuesday", "tz": "UTC"}},
        {"enabled": "no"},
        {"last_run": 1767258000},
        {"last_run": []},
        {"last_run": "not-a-timestamp"},
        {"last_run": ""},
        {"run_count": "three"},
        {"id": None},
    ],
)
def test_a_job_with_a_field_of_the_wrong_kind_is_not_armed(boot, damage, caplog):
    now = datetime.now(UTC)
    damaged = _job("damaged", "Call the bank", {"type": "interval", "seconds": 600}) | damage
    if damage.get("id", "") is None:
        del damaged["id"]
    future = _job(
        "future",
        "Send the invoice",
        {"type": "at", "run_at": _iso(now + timedelta(days=1)), "tz": "UTC"},
    )
    _write_jobs([damaged, _half_hourly(now), future])
    with open(C.CRON_PATH, "rb") as f:
        before = json.load(f)["jobs"][0]

    with caplog.at_level("WARNING", logger="whisper-studio"):
        assert boot() == ["halfhourly"]

    assert sorted(boot.armed) == ["future", "halfhourly"]
    assert _raw_entries()[0] == before
    assert "'Call the bank'" in caplog.text
    notices = _notices()
    assert len(notices) == 1 and "Call the bank" not in notices[0]["message"]
    # A damaged job is not an old-format job: it gets no old-format notice.
    assert not [
        n
        for n in notifications.list_notifications(limit=50)
        if n["title"] == C.OLD_JOB_NOTICE_TITLE
    ]


def test_an_old_format_job_keeps_its_notice_next_to_a_bad_entry(boot):
    old = {"id": "old", "name": "Morning digest", "prompt": "Digest.", "interval_minutes": 30}
    _write_jobs([None, old])
    notifications._old_format_seen.clear()

    assert boot() == []
    assert boot.armed == []
    old_notices = [
        n
        for n in notifications.list_notifications(limit=50)
        if n["title"] == C.OLD_JOB_NOTICE_TITLE
    ]
    assert len(old_notices) == 1 and "'Morning digest'" in old_notices[0]["message"]
    assert _raw_entries() == [None, old]


def test_a_run_and_a_delete_keep_the_entries_that_are_not_jobs(boot):
    """Each write of the job file after startup keeps them too."""
    _write_jobs([None, _job("keep", "Backup check", {"type": "interval", "seconds": 600}), "x"])

    C._mutate_jobs(lambda jobs: jobs.append(_job("new", "Price check", {"type": "interval"})))
    assert [e["id"] if isinstance(e, dict) else e for e in _raw_entries()] == [
        None,
        "keep",
        "x",
        "new",
    ]

    def _drop(jobs):
        jobs[:] = [j for j in jobs if j["id"] != "keep"]

    C._mutate_jobs(_drop)
    # Each of them keeps its place in the file.
    assert [e["id"] if isinstance(e, dict) else e for e in _raw_entries()] == [None, "new", "x"]


def test_a_job_the_app_cannot_read_is_not_armed_after_startup_either(monkeypatch):
    """The Settings toggle and an update arm a job through the same function
    as startup: a job with a bad zone never gets a timer there."""

    class _Scheduler:
        def __init__(self):
            self.added = []

        def add_job(self, *args, **kwargs):
            self.added.append(kwargs.get("id"))

        def get_job(self, job_id):
            return None

    scheduler = _Scheduler()
    monkeypatch.setattr(C, "_scheduler", scheduler)
    healthy = {
        "id": "ok",
        "name": "ok",
        "prompt": "p",
        "enabled": True,
        "schedule": {"type": "cron", "hour": 9, "minute": 0, "tz": "UTC"},
    }
    damaged = {**healthy, "id": "bad", "schedule": {**healthy["schedule"], "tz": "No/Zone"}}

    C._add_job_to_scheduler(damaged)
    C._add_job_to_scheduler(healthy)

    assert scheduler.added == ["ok"]

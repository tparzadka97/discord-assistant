from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from bot.scheduler import Job, is_due

TZ = ZoneInfo("America/New_York")


async def noop():
    pass


def at(h, m, day=8):
    return datetime(2026, 11, day, h, m, tzinfo=TZ)  # 2026-11-08 is a Sunday


def test_daily_due_once():
    j = Job("x", noop, at="06:45", grace=timedelta(hours=2))
    assert not is_due(j, at(6, 44), None)
    assert is_due(j, at(6, 45), None)
    assert not is_due(j, at(6, 50), at(6, 45))         # already ran
    assert is_due(j, at(6, 45), at(6, 45, day=7))      # ran yesterday


def test_catch_up_after_sleep_within_grace():
    j = Job("x", noop, at="06:45", grace=timedelta(hours=2))
    assert is_due(j, at(8, 30), at(6, 45, day=7))      # Mac woke up late
    assert not is_due(j, at(9, 0), at(6, 45, day=7))   # too late, skip


def test_weekly():
    j = Job("w", noop, at="19:00", weekday=6, grace=timedelta(hours=12))
    assert is_due(j, at(19, 0), None)
    assert not is_due(j, at(19, 0, day=9), None)       # Monday


def test_interval():
    j = Job("i", noop, every_minutes=30)
    assert is_due(j, at(10, 0), None)
    assert not is_due(j, at(10, 0), at(9, 45))
    assert is_due(j, at(10, 15), at(9, 45))


def test_parse_and_format_time():
    from bot.scheduler import fmt_time, parse_time
    assert parse_time("6:45 AM") == (6, 45)
    assert parse_time("12:00 AM") == (0, 0)
    assert parse_time("12:30 pm") == (12, 30)
    assert parse_time("9pm") == (21, 0)
    assert parse_time("21:30") == (21, 30)
    assert fmt_time("22:00") == "10:00 PM"
    assert fmt_time("6:45 AM") == "6:45 AM"
    j = Job("x", noop, at="6:45 AM", grace=timedelta(hours=2))
    assert is_due(j, at(6, 45), None)


async def test_job_still_running_is_not_started_again(db):
    """A run frozen by a Mac sleep must not get a second copy started alongside it on wake."""
    import asyncio
    from bot.scheduler import Scheduler

    started, release = [], asyncio.Event()

    async def slow():
        started.append(1)
        await release.wait()

    s = Scheduler(db, TZ)
    s.add(Job("poll", slow, every_minutes=30))
    await s.tick()
    await asyncio.sleep(0)
    db.run("DELETE FROM job_runs")          # as if the 30 minutes had passed
    await s.tick()
    await s.run_job(s.jobs["poll"])         # /test-job while it's running
    await asyncio.sleep(0)
    assert len(started) == 1

    release.set()
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    await s.tick()                          # previous run finished, so it may run again
    await asyncio.sleep(0)
    assert len(started) == 2

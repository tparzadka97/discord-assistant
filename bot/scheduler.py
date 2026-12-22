"""Tiny wall-clock scheduler.

Why not APScheduler/cron-style timers: on a Mac, asyncio timers use a monotonic clock that
pauses while the machine sleeps, so a timer set at 10pm for 6:45am fires hours late after a
night of sleep. Instead we wake every 30 s, compare against the real clock, and record each
run in SQLite. That also gives catch-up for free: a job missed while the Mac was asleep or
the bot was down still runs if we're within its grace window. A run that fails (typically because
the Mac woke up before its Wi-Fi did) is tried again the same way.
"""
from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Awaitable, Callable

from .db import DB

log = logging.getLogger(__name__)

STUCK_AFTER = timedelta(hours=6)
# Waits between tries after a failure. Then it's left until the job's next scheduled time.
RETRY_MINUTES = (1, 2, 5, 10, 20, 30, 30, 30, 30, 30)

WEEKDAYS = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}


@dataclass
class Job:
    name: str
    func: Callable[[], Awaitable[None]]
    at: str | None = None               # "HH:MM" for daily/weekly jobs
    weekday: int | None = None          # 0=Mon, for weekly jobs
    every_minutes: int | None = None    # for interval jobs
    grace: timedelta = timedelta(minutes=60)


def occurrence(job: Job, now: datetime) -> datetime | None:
    """The scheduled time this job should have run most recently on 'now's day, if any."""
    if job.at is None:
        return None
    if job.weekday is not None and now.weekday() != job.weekday:
        return None
    h, m = parse_time(job.at)
    return now.replace(hour=h, minute=m, second=0, microsecond=0)


def parse_time(s: str) -> tuple[int, int]:
    """Accepts "6:45 AM", "9pm", "21:30" or "06:45" -> (hour, minute) on a 24h clock."""
    m = re.fullmatch(r"\s*(\d{1,2})(?::(\d{2}))?\s*([ap]\.?m\.?)?\s*", s, re.I)
    if not m:
        raise ValueError(f"Can't read time {s!r}; use e.g. \"6:45 AM\"")
    h, mi, ampm = int(m.group(1)), int(m.group(2) or 0), (m.group(3) or "").lower()
    if ampm:
        h = h % 12 + (12 if ampm.startswith("p") else 0)
    if not (0 <= h < 24 and 0 <= mi < 60):
        raise ValueError(f"Invalid time {s!r}")
    return h, mi


def fmt_time(t: datetime | str) -> str:
    """12-hour display, e.g. 9:30 PM."""
    if isinstance(t, str):
        h, m = parse_time(t)
        t = datetime(2000, 1, 1, h, m)
    return t.strftime("%I:%M %p").lstrip("0")


def is_due(job: Job, now: datetime, last_run: datetime | None) -> bool:
    if job.every_minutes is not None:
        return last_run is None or now - last_run >= timedelta(minutes=job.every_minutes)
    occ = occurrence(job, now)
    if occ is None or now < occ or now - occ > job.grace:
        return False
    return last_run is None or last_run < occ


class Scheduler:
    def __init__(self, db: DB, tz, on_error: Callable[[str, Exception], Awaitable[None]] | None = None):
        self.db, self.tz, self.on_error = db, tz, on_error
        self.jobs: dict[str, Job] = {}
        self.running: dict[str, datetime] = {}   # job name -> when its current run started
        self.failures: dict[str, int] = {}       # job name -> failed tries in a row
        self.retry_at: dict[str, datetime] = {}  # job name -> don't try again before this

    def add(self, job: Job) -> None:
        self.jobs[job.name] = job

    def is_running(self, job: Job, now: datetime) -> bool:
        """True while an earlier run of this job hasn't finished. A run can be frozen for hours when the
        Mac sleeps mid-job; starting another on wake makes both do the same work (duplicate posts).
        A run older than STUCK_AFTER is assumed hung so one bad run can't stop the job for good."""
        started = self.running.get(job.name)
        return started is not None and now - started < STUCK_AFTER

    async def _report(self, name: str, e: Exception) -> None:
        if self.on_error:
            try:
                await self.on_error(name, e)
            except Exception as err:  # usually the same outage that made the job fail
                log.warning("couldn't report the %s failure: %s", name, err)

    async def run_job(self, job: Job, report: bool = True) -> bool:
        """Returns False if the job failed."""
        now = datetime.now(self.tz)
        if self.is_running(job, now):
            log.info("job %s is still running; not starting another", job.name)
            return True
        self.running[job.name] = now
        try:
            await job.func()
            return True
        except Exception as e:
            log.exception("job %s failed", job.name)
            if report:
                await self._report(job.name, e)
            return False
        finally:
            if self.running.get(job.name) == now:
                del self.running[job.name]

    async def _run_scheduled(self, job: Job, previous_run: str | None) -> None:
        """Run a due job. If it fails, make it due again after a wait; is_due still applies the grace
        window, so a morning check-in won't turn up in the afternoon."""
        occ = occurrence(job, datetime.now(self.tz))
        if occ and self.retry_at.get(job.name, occ) < occ:  # those failures were for an earlier day
            self.failures.pop(job.name, None)
        tries = self.failures.get(job.name, 0)
        if await self.run_job(job, report=tries == 0):  # don't repeat the same error in #bot-logs
            self.failures.pop(job.name, None)
            self.retry_at.pop(job.name, None)
            return
        if tries >= len(RETRY_MINUTES):
            self.failures.pop(job.name, None)
            self.retry_at.pop(job.name, None)
            await self._report(job.name, RuntimeError(f"gave up after {tries + 1} tries"))
            return
        self.failures[job.name] = tries + 1
        self.retry_at[job.name] = datetime.now(self.tz) + timedelta(minutes=RETRY_MINUTES[tries])
        self.db.restore_last_run(job.name, previous_run)
        log.info("job %s: trying again in %d min", job.name, RETRY_MINUTES[tries])

    async def tick(self) -> None:
        now = datetime.now(self.tz)
        for job in self.jobs.values():
            if self.is_running(job, now):
                continue  # not marked as run, so it's picked up once the current run ends
            if job.name in self.retry_at and now < self.retry_at[job.name]:
                continue
            last = self.db.last_run(job.name)
            if is_due(job, now, datetime.fromisoformat(last) if last else None):
                self.db.mark_run(job.name, now.isoformat())
                asyncio.create_task(self._run_scheduled(job, last))

    async def loop(self) -> None:
        while True:
            try:
                await self.tick()
            except Exception:
                log.exception("scheduler tick failed")
            await asyncio.sleep(30)

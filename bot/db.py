"""SQLite storage. One file, no server. All dates are local (ET) ISO strings."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS workouts (
    id INTEGER PRIMARY KEY,
    date TEXT NOT NULL UNIQUE,
    split TEXT,
    notes TEXT
);
CREATE TABLE IF NOT EXISTS sets (
    id INTEGER PRIMARY KEY,
    workout_id INTEGER NOT NULL REFERENCES workouts(id) ON DELETE CASCADE,
    exercise TEXT NOT NULL,
    muscle_group TEXT,
    reps INTEGER NOT NULL,
    weight REAL NOT NULL DEFAULT 0,
    unit TEXT NOT NULL DEFAULT 'lb',
    logged_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS sets_exercise ON sets(exercise);

CREATE TABLE IF NOT EXISTS meals (
    id INTEGER PRIMARY KEY,
    date TEXT NOT NULL,
    logged_at TEXT NOT NULL,
    name TEXT NOT NULL,
    calories REAL NOT NULL,
    protein REAL NOT NULL DEFAULT 0,
    carbs REAL NOT NULL DEFAULT 0,
    fat REAL NOT NULL DEFAULT 0,
    source TEXT NOT NULL DEFAULT 'text'
);
CREATE INDEX IF NOT EXISTS meals_date ON meals(date);
CREATE TABLE IF NOT EXISTS saved_meals (
    name TEXT PRIMARY KEY,
    items TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS weights (
    date TEXT PRIMARY KEY,
    weight REAL NOT NULL,
    unit TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS yt_channels (
    channel_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    description TEXT,
    is_finance INTEGER NOT NULL DEFAULT 0,
    finance_reviewed INTEGER NOT NULL DEFAULT 0,
    active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS yt_videos (
    video_id TEXT PRIMARY KEY,
    channel_id TEXT NOT NULL,
    title TEXT NOT NULL,
    url TEXT NOT NULL,
    published_at TEXT NOT NULL,
    discovered_at TEXT NOT NULL,
    posted INTEGER NOT NULL DEFAULT 0,
    analysis TEXT,
    analysis_error TEXT
);

CREATE TABLE IF NOT EXISTS briefs (date TEXT PRIMARY KEY, content TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS chat_history (
    id INTEGER PRIMARY KEY,
    channel_id INTEGER NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS job_runs (job TEXT PRIMARY KEY, last_run TEXT NOT NULL);
"""


class DB:
    def __init__(self, path: Path | str):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.executescript(SCHEMA)
        self._migrate()
        self.conn.commit()

    def _migrate(self) -> None:
        cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(sets)")}
        if "is_warmup" not in cols:
            self.conn.execute("ALTER TABLE sets ADD COLUMN is_warmup INTEGER NOT NULL DEFAULT 0")
        cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(yt_videos)")}
        if "message_id" not in cols:
            self.conn.execute("ALTER TABLE yt_videos ADD COLUMN message_id INTEGER")
        if "summary_pending" not in cols:
            self.conn.execute("ALTER TABLE yt_videos ADD COLUMN summary_pending INTEGER NOT NULL DEFAULT 0")
        if "skipped" not in cols:  # livestreams: left out of the feed, the summaries and the brief
            self.conn.execute("ALTER TABLE yt_videos ADD COLUMN skipped INTEGER NOT NULL DEFAULT 0")

    # -- generic helpers -------------------------------------------------
    def q(self, sql: str, params: tuple | dict = ()) -> list[sqlite3.Row]:
        return self.conn.execute(sql, params).fetchall()

    def one(self, sql: str, params: tuple | dict = ()) -> sqlite3.Row | None:
        return self.conn.execute(sql, params).fetchone()

    def run(self, sql: str, params: tuple | dict = ()) -> int:
        cur = self.conn.execute(sql, params)
        self.conn.commit()
        return cur.lastrowid

    def claim_video_for_posting(self, video_id: str) -> bool:
        """Mark a video posted; False if it already was. Check-and-set in one statement, so when two
        poll runs overlap only one of them posts the video."""
        cur = self.conn.execute("UPDATE yt_videos SET posted = 1 WHERE video_id = ? AND posted = 0", (video_id,))
        self.conn.commit()
        return cur.rowcount == 1

    # -- settings --------------------------------------------------------
    def get_setting(self, key: str, default: Any = None) -> Any:
        row = self.one("SELECT value FROM settings WHERE key = ?", (key,))
        return json.loads(row["value"]) if row else default

    def set_setting(self, key: str, value: Any) -> None:
        self.run(
            "INSERT INTO settings(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, json.dumps(value)),
        )

    # -- job bookkeeping (for catching up after sleep/restart) ----------
    def last_run(self, job: str) -> str | None:
        row = self.one("SELECT last_run FROM job_runs WHERE job = ?", (job,))
        return row["last_run"] if row else None

    def restore_last_run(self, job: str, when_iso: str | None) -> None:
        """Undo mark_run after a failed run, so the job counts as due again."""
        if when_iso is None:
            self.run("DELETE FROM job_runs WHERE job = ?", (job,))
        else:
            self.mark_run(job, when_iso)

    def mark_run(self, job: str, when_iso: str) -> None:
        self.run(
            "INSERT INTO job_runs(job, last_run) VALUES(?, ?) "
            "ON CONFLICT(job) DO UPDATE SET last_run = excluded.last_run",
            (job, when_iso),
        )

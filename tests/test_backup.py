import sqlite3
from datetime import date, timedelta

import pytest

from bot import backup
from bot.db import DB


def test_snapshot_and_copy(tmp_path):
    db = DB(tmp_path / "assistant.db")
    db.set_setting("goal_weight", 180)
    (tmp_path / "cloud").mkdir()
    (tmp_path / "backups").mkdir()
    (tmp_path / "backups" / "mine.db").write_text("not ours to delete")
    for i in range(4):
        day = date(2026, 12, 1) + timedelta(days=i)
        snap = backup.snapshot(tmp_path / "assistant.db", tmp_path / "backups", day, keep=2)
        copy = backup.copy_offsite(snap, tmp_path / "cloud" / "Bot", keep=2)
    for folder in (snap.parent, copy.parent):
        assert sorted(p.name for p in folder.iterdir() if p.name != "mine.db") == [
            "assistant-2026-12-03.db", "assistant-2026-12-04.db"]
    assert (tmp_path / "backups" / "mine.db").exists()
    assert sqlite3.connect(copy).execute("SELECT value FROM settings").fetchone() == ("180",)


def test_missing_cloud_folder_is_an_error(tmp_path):
    DB(tmp_path / "a.db")
    snap = backup.snapshot(tmp_path / "a.db", tmp_path / "backups", date(2026, 12, 1))
    with pytest.raises(FileNotFoundError):
        backup.copy_offsite(snap, tmp_path / "no-icloud" / "Bot")
    assert not (tmp_path / "no-icloud").exists()

"""Nightly copy of the database: one next to it, one somewhere off this Mac (iCloud Drive by default)."""
from __future__ import annotations

import os
import re
import shutil
import sqlite3
from datetime import date
from pathlib import Path

NAME = re.compile(r"assistant-\d{4}-\d\d-\d\d\.db")


def _prune(folder: Path, keep: int) -> None:
    dated = sorted(p for p in folder.iterdir() if NAME.fullmatch(p.name))
    for old in dated[:-keep]:
        old.unlink()


def snapshot(db_path: Path, folder: Path, today: date, keep: int = 14) -> Path:
    """Consistent copy of a database that's in use, checked before it replaces anything."""
    folder.mkdir(parents=True, exist_ok=True)
    out = folder / f"assistant-{today.isoformat()}.db"
    tmp = out.with_suffix(".tmp")
    src, dst = sqlite3.connect(db_path), sqlite3.connect(tmp)
    try:
        src.backup(dst)
        if (status := dst.execute("PRAGMA integrity_check").fetchone()[0]) != "ok":
            raise RuntimeError(f"backup failed its check: {status}")
    finally:
        src.close()
        dst.close()
    os.replace(tmp, out)
    _prune(folder, keep)
    return out


def copy_offsite(snap: Path, folder: Path, keep: int = 14) -> Path:
    """The parent must exist already, so a missing iCloud Drive is an error instead of a plain local folder."""
    folder = folder.expanduser()
    if not folder.parent.is_dir():
        raise FileNotFoundError(f"{folder.parent} doesn't exist")
    folder.mkdir(exist_ok=True)
    tmp, out = folder / (snap.stem + ".tmp"), folder / snap.name
    shutil.copyfile(snap, tmp)
    os.replace(tmp, out)
    _prune(folder, keep)
    return out

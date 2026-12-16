"""Workout logging, PRs, progression suggestions, morning check-in."""
from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta

from .db import DB

LOWER_BODY = {"legs", "quads", "hamstrings", "glutes", "calves"}


def norm_exercise(name: str) -> str:
    return " ".join(name.lower().strip().split())


def e1rm(weight: float, reps: int) -> float:
    """Epley estimated one-rep max. Bodyweight sets (weight 0) return 0."""
    if weight <= 0 or reps <= 0:
        return 0.0
    if reps == 1:
        return float(weight)
    return round(weight * (1 + reps / 30), 1)


def get_or_create_workout(db: DB, day: str, split: str | None = None) -> int:
    row = db.one("SELECT id, split FROM workouts WHERE date = ?", (day,))
    if row:
        if split and not row["split"]:
            db.run("UPDATE workouts SET split = ? WHERE id = ?", (split, row["id"]))
        return row["id"]
    return db.run("INSERT INTO workouts(date, split) VALUES(?, ?)", (day, split))


def _bests(db: DB, exercise: str) -> tuple[float, float]:
    rows = db.q("SELECT weight, reps FROM sets WHERE exercise = ? AND is_warmup = 0", (exercise,))
    best_e1rm = max((e1rm(r["weight"], r["reps"]) for r in rows), default=0.0)
    best_weight = max((r["weight"] for r in rows), default=0.0)
    return best_e1rm, best_weight


def log_workout(
    db: DB,
    day: str,
    now_iso: str,
    exercises: list[dict],
    split: str | None = None,
    default_unit: str = "lb",
) -> dict:
    """exercises: [{name, muscle_group?, sets: [{reps, weight?, unit?, warmup?}]}]
    Warm-up sets are stored but excluded from PRs, progression, volume and charts."""
    workout_id = get_or_create_workout(db, day, split)
    logged, prs = [], []
    for ex in exercises:
        name = norm_exercise(ex["name"])
        prev_e1rm, prev_weight = _bests(db, name)
        had_history = prev_e1rm > 0 or prev_weight > 0
        top_e1rm, top_weight = 0.0, 0.0
        for s in ex.get("sets", []):
            reps, weight = int(s["reps"]), float(s.get("weight") or 0)
            unit = s.get("unit") or default_unit
            warmup = bool(s.get("warmup"))
            set_id = db.run(
                "INSERT INTO sets(workout_id, exercise, muscle_group, reps, weight, unit, logged_at, is_warmup) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                (workout_id, name, ex.get("muscle_group"), reps, weight, unit, now_iso, int(warmup)),
            )
            logged.append({"id": set_id, "exercise": name, "reps": reps, "weight": weight, "unit": unit,
                           "warmup": warmup})
            if warmup:
                continue
            top_e1rm = max(top_e1rm, e1rm(weight, reps))
            top_weight = max(top_weight, weight)
        if had_history:
            if top_weight > prev_weight:
                prs.append(f"{name}: heaviest ever {top_weight:g} (prev {prev_weight:g})")
            elif top_e1rm > prev_e1rm:
                prs.append(f"{name}: new est. 1RM {top_e1rm:g} (prev {prev_e1rm:g})")
    return {"workout_id": workout_id, "date": day, "sets_logged": logged, "personal_records": prs}


def delete_sets(db: DB, set_ids: list[int]) -> int:
    n = 0
    for sid in set_ids:
        n += db.conn.execute("DELETE FROM sets WHERE id = ?", (sid,)).rowcount
    db.conn.commit()
    db.run("DELETE FROM workouts WHERE id NOT IN (SELECT DISTINCT workout_id FROM sets)")
    return n


def exercise_history(db: DB, exercise: str, sessions: int = 6) -> list[dict]:
    name = norm_exercise(exercise)
    rows = db.q(
        "SELECT w.date, s.reps, s.weight, s.unit, s.is_warmup FROM sets s JOIN workouts w ON w.id = s.workout_id "
        "WHERE s.exercise LIKE ? ORDER BY w.date DESC, s.id",
        (f"%{name}%",),
    )
    by_date: dict[str, list] = {}
    for r in rows:
        by_date.setdefault(r["date"], []).append(r)
    out = []
    for d, rs in list(by_date.items())[:sessions]:
        out.append({
            "date": d,
            "sets": [f"{r['weight']:g}{r['unit']} x {r['reps']}" + (" (warm-up)" if r["is_warmup"] else "") for r in rs],
            "best_e1rm": max((e1rm(r["weight"], r["reps"]) for r in rs if not r["is_warmup"]), default=0),
        })
    return out


def recent_workouts(db: DB, today: date, days: int = 14) -> list[dict]:
    since = (today - timedelta(days=days)).isoformat()
    out = []
    for w in db.q("SELECT * FROM workouts WHERE date >= ? ORDER BY date DESC", (since,)):
        sets = db.q("SELECT id, exercise, reps, weight, unit, is_warmup FROM sets WHERE workout_id = ? ORDER BY id", (w["id"],))
        out.append({
            "date": w["date"],
            "split": w["split"],
            "sets": [dict(s) for s in sets],
        })
    return out


def next_split(rotation: list[str], last_split: str | None) -> str | None:
    if not rotation:
        return None
    if not last_split or last_split.lower() not in [r.lower() for r in rotation]:
        return rotation[0]
    idx = [r.lower() for r in rotation].index(last_split.lower())
    return rotation[(idx + 1) % len(rotation)]


def suggest_progression(sets: list[dict], rep_target: int, lower_body: bool) -> str:
    """sets: [{reps, weight}] from last session of one exercise."""
    if not sets:
        return ""
    top_weight = max(s["weight"] for s in sets)
    working = [s for s in sets if s["weight"] == top_weight]
    if top_weight <= 0:
        return "add a rep per set"
    if all(s["reps"] >= rep_target for s in working):
        bump = 10 if lower_body else 5
        return f"try {top_weight + bump:g} (+{bump})"
    return f"stay at {top_weight:g}, aim for {rep_target} reps on every set"


def morning_checkin(db: DB, today: date, rotation: list[str], rep_target: int, weighed_in: bool) -> str:
    last = db.one("SELECT split FROM workouts WHERE date < ? ORDER BY date DESC LIMIT 1", (today.isoformat(),))
    split = next_split(rotation, last["split"] if last else None)
    lines = [f"**Good morning! Gym day.** Up next: **{split or 'your choice'}**"]
    prev = None
    if split:
        prev = db.one(
            "SELECT id, date FROM workouts WHERE lower(split) = lower(?) AND date < ? ORDER BY date DESC LIMIT 1",
            (split, today.isoformat()),
        )
    if prev:
        lines.append(f"Last {split} day ({prev['date']}):")
        rows = db.q("SELECT exercise, muscle_group, reps, weight FROM sets WHERE workout_id = ? AND is_warmup = 0 ORDER BY id", (prev["id"],))
        by_ex: dict[str, list] = defaultdict(list)
        groups: dict[str, str] = {}
        for r in rows:
            by_ex[r["exercise"]].append(dict(r))
            groups[r["exercise"]] = (r["muscle_group"] or "").lower()
        for ex, sets in by_ex.items():
            summary = ", ".join(f"{s['weight']:g}x{s['reps']}" for s in sets)
            tip = suggest_progression(sets, rep_target, groups[ex] in LOWER_BODY or split.lower() == "legs")
            lines.append(f"• {ex}: {summary} → {tip}")
    else:
        lines.append("No previous session for this split yet. Log what you do and I'll track it from here.")
    if not weighed_in:
        lines.append("\n⚖️ Don't forget to weigh in (after the bathroom, before eating) and send me the number.")
    return "\n".join(lines)


def weekly_volume(db: DB, start: date, end: date) -> dict[str, int]:
    rows = db.q(
        "SELECT coalesce(s.muscle_group, 'other') AS g, count(*) AS n FROM sets s JOIN workouts w ON w.id = s.workout_id "
        "WHERE w.date BETWEEN ? AND ? AND s.is_warmup = 0 GROUP BY g ORDER BY n DESC",
        (start.isoformat(), end.isoformat()),
    )
    return {r["g"]: r["n"] for r in rows}


def top_lifts(db: DB, n: int = 3) -> list[str]:
    rows = db.q("SELECT exercise, count(*) AS c FROM sets WHERE weight > 0 AND is_warmup = 0 "
                "GROUP BY exercise ORDER BY c DESC LIMIT ?", (n,))
    return [r["exercise"] for r in rows]


def e1rm_series(db: DB, exercise: str, since: date) -> list[tuple[str, float]]:
    rows = db.q(
        "SELECT w.date, s.weight, s.reps FROM sets s JOIN workouts w ON w.id = s.workout_id "
        "WHERE s.exercise = ? AND w.date >= ? AND s.is_warmup = 0 ORDER BY w.date",
        (exercise, since.isoformat()),
    )
    best: dict[str, float] = {}
    for r in rows:
        best[r["date"]] = max(best.get(r["date"], 0), e1rm(r["weight"], r["reps"]))
    return sorted(best.items())

"""What goes in the Sunday report. cards.weekly_card lays it out."""
from __future__ import annotations

from datetime import date, timedelta

from . import fitness, nutrition
from .db import DB

LIFT_WEEKS = 8


def _lifts(db: DB, start: date) -> list[dict]:
    """Each main lift's estimated max now, at its first session since start, and the change in %, best first."""
    rows = []
    for lift in fitness.main_lifts(db, start):
        series = fitness.e1rm_series(db, lift, start)
        if len(series) < 2 or not series[0][1]:
            continue
        (day, first), (_, now) = series[0], series[-1]
        rows.append({"name": fitness.pretty_name(fitness.short_name(lift)), "now": round(now), "first": round(first),
                     "since": date.fromisoformat(day), "change": round(100 * (now - first) / first)})
    return sorted(rows, key=lambda r: -r["change"])


def _weight(t: dict) -> tuple[str, str, list[str]]:
    if not t["latest"]:
        return "Weight", "–", ["no weigh-ins yet"]
    unit, ago = t["unit"], t["days_since_weigh_in"]
    pace = []
    if t["change_per_week"] is not None:
        rough = t["change_based_on"] != "7-day averages"
        pace = [f"about {t['change_per_week']:+.1f} {unit}/week, from only {t['change_based_on'].split(' from ')[0]}" if rough else f"{t['change_per_week']:+g} {unit}/week"]
    if t["avg_7d"]:
        return "7-day weight", f"{t['avg_7d']:g} {unit}", pace
    return "Last weigh-in", f"{t['latest'][1]:g} {unit}", [f"{ago} day{'s' * (ago != 1)} ago", *pace]


def facts(db: DB, today: date, defaults: dict) -> dict:
    start = today - timedelta(days=6)

    def workouts(a: date, b: date) -> int:
        return db.one("SELECT count(*) n FROM workouts WHERE date BETWEEN ? AND ?", (a.isoformat(), b.isoformat()))["n"]

    goals = nutrition.goals(db, defaults)
    intake, days, partial = nutrition.avg_calories(db, today + timedelta(days=1), defaults, days=7)
    trend = nutrition.weight_trend(db, today, defaults)
    logged = [f"from {days} fully logged day{'s' * (days != 1)}"] if intake else [f"{partial} partly logged"] if partial else ["nothing logged"]
    goal = [f"goal {goals['calorie_goal']:,}"] if goals["calorie_goal"] else []
    notes = [trend["warning"] and f"⚠️ {trend['warning']}", trend["insight"],
             "Weigh in a few mornings this week so I can track it properly." if trend["latest"] and trend["days_since_weigh_in"] >= 7 else None]
    return {
        "dates": f"{start:%b %-d} to {today:%b %-d}",
        "numbers": [("Workouts", str(workouts(start, today)), [f"{workouts(start - timedelta(days=7), start - timedelta(days=1))} the week before"]),
                    ("Avg calories", f"{round(intake):,}" if intake else "–", goal + logged),
                    _weight(trend)],
        "notes": [n for n in notes if n],
        "lifts": _lifts(db, today - timedelta(weeks=LIFT_WEEKS)),
        "unit": goals["weight_unit"],
        "sets": fitness.weekly_volume(db, start, today),
    }


"""Calories, protein, saved meals, body weight trend."""
from __future__ import annotations

import json
from datetime import date, timedelta

from .db import DB

CAL_PER_LB = 3500
CAL_PER_KG = 7700


# ---------------------------------------------------------------- goals
def goals(db: DB, defaults: dict) -> dict:
    return {
        "calorie_goal": db.get_setting("calorie_goal", defaults.get("calorie_goal")),
        "protein_goal": db.get_setting("protein_goal", defaults.get("protein_goal")),
        "goal_weight": db.get_setting("goal_weight"),
        "weight_direction": db.get_setting("weight_direction"),  # cut / maintain / bulk
        "weight_unit": db.get_setting("weight_unit", defaults.get("weight_unit", "lb")),
    }


# ---------------------------------------------------------------- meals
def log_food(db: DB, day: str, now_iso: str, items: list[dict], source: str = "text") -> dict:
    ids = []
    for it in items:
        ids.append(db.run(
            "INSERT INTO meals(date, logged_at, name, calories, protein, carbs, fat, source) VALUES(?,?,?,?,?,?,?,?)",
            (day, now_iso, it["name"], float(it["calories"]), float(it.get("protein") or 0),
             float(it.get("carbs") or 0), float(it.get("fat") or 0), source),
        ))
    return {"logged_entry_ids": ids}


def delete_food(db: DB, ids: list[int]) -> int:
    n = sum(db.conn.execute("DELETE FROM meals WHERE id = ?", (i,)).rowcount for i in ids)
    db.conn.commit()
    return n


def day_totals(db: DB, day: str) -> dict:
    row = db.one(
        "SELECT coalesce(sum(calories),0) c, coalesce(sum(protein),0) p, coalesce(sum(carbs),0) cb, "
        "coalesce(sum(fat),0) f, count(*) n FROM meals WHERE date = ?",
        (day,),
    )
    return {"calories": round(row["c"]), "protein": round(row["p"]), "carbs": round(row["cb"]),
            "fat": round(row["f"]), "entries": row["n"]}


def day_summary(db: DB, day: str, defaults: dict) -> dict:
    g = goals(db, defaults)
    t = day_totals(db, day)
    entries = [dict(r) for r in db.q(
        "SELECT id, name, calories, protein, source FROM meals WHERE date = ? ORDER BY id", (day,))]
    return {
        "date": day,
        "totals": t,
        "calorie_goal": g["calorie_goal"],
        "protein_goal": g["protein_goal"],
        "calories_remaining": round(g["calorie_goal"] - t["calories"]) if g["calorie_goal"] else None,
        "protein_remaining": round(g["protein_goal"] - t["protein"]) if g["protein_goal"] else None,
        "entries": entries,
    }


def save_meal(db: DB, name: str, items: list[dict]) -> None:
    db.run(
        "INSERT INTO saved_meals(name, items) VALUES(?, ?) ON CONFLICT(name) DO UPDATE SET items = excluded.items",
        (name.lower().strip(), json.dumps(items)),
    )


def get_saved_meal(db: DB, name: str) -> list[dict] | None:
    row = db.one("SELECT items FROM saved_meals WHERE name = ?", (name.lower().strip(),))
    if not row:
        row = db.one("SELECT items FROM saved_meals WHERE name LIKE ?", (f"%{name.lower().strip()}%",))
    return json.loads(row["items"]) if row else None


def list_saved_meals(db: DB) -> list[dict]:
    out = []
    for r in db.q("SELECT name, items FROM saved_meals ORDER BY name"):
        items = json.loads(r["items"])
        out.append({"name": r["name"], "calories": round(sum(i["calories"] for i in items)), "items": items})
    return out


def reminder_text(summary: dict, bedtime: str) -> str | None:
    """Returns None when there's nothing worth nagging about."""
    t = summary["totals"]
    cal_left, pro_left = summary["calories_remaining"], summary["protein_remaining"]
    if t["entries"] == 0:
        return f"🍽️ Nothing logged today yet. What did you eat? (Goal: {summary['calorie_goal']} cal)"
    if cal_left is None:
        return None
    if cal_left <= 0 and (pro_left is None or pro_left <= 0):
        return None
    parts = []
    if cal_left > 0:
        parts.append(f"**{cal_left} cal**")
    if pro_left and pro_left > 0:
        parts.append(f"**{pro_left}g protein**")
    msg = f"⏰ You have {' and '.join(parts)} left before bed ({bedtime})."
    if cal_left <= 0 < (pro_left or 0):
        msg = f"⏰ Calories are done ({-cal_left} over), but you're still {pro_left}g short on protein. A lean option: shake, Greek yogurt, egg whites."
    return msg + f"\nSo far: {t['calories']} cal / {t['protein']}g protein."


# ---------------------------------------------------------------- weight
def log_weight(db: DB, day: str, weight: float, unit: str) -> dict:
    db.run(
        "INSERT INTO weights(date, weight, unit) VALUES(?,?,?) "
        "ON CONFLICT(date) DO UPDATE SET weight = excluded.weight, unit = excluded.unit",
        (day, float(weight), unit),
    )
    return {"date": day, "weight": weight, "unit": unit}


def weighed_in(db: DB, day: str) -> bool:
    return db.one("SELECT 1 FROM weights WHERE date = ?", (day,)) is not None


def moving_average(points: list[tuple[str, float]], end: date, window: int = 7) -> float | None:
    start = end - timedelta(days=window - 1)
    vals = [w for d, w in points if start.isoformat() <= d <= end.isoformat()]
    return round(sum(vals) / len(vals), 1) if vals else None


def weight_trend(db: DB, today: date, defaults: dict, days: int = 28) -> dict:
    unit = goals(db, defaults)["weight_unit"]
    since = (today - timedelta(days=days)).isoformat()
    pts = [(r["date"], r["weight"]) for r in db.q(
        "SELECT date, weight FROM weights WHERE date >= ? ORDER BY date", (since,))]
    avg_now = moving_average(pts, today)
    avg_week_ago = moving_average(pts, today - timedelta(days=7))
    rate = round(avg_now - avg_week_ago, 2) if avg_now is not None and avg_week_ago is not None else None
    g = goals(db, defaults)
    return {
        "unit": unit,
        "latest": pts[-1] if pts else None,
        "avg_7d": avg_now,
        "change_per_week": rate,
        "goal_weight": g["goal_weight"],
        "direction": g["weight_direction"],
        "entries": len(pts),
        "insight": energy_balance_insight(db, today, defaults, rate),
    }


def avg_calories(db: DB, today: date, days: int = 14) -> tuple[float | None, int]:
    """Average intake over fully-logged past days (excludes today)."""
    since = (today - timedelta(days=days)).isoformat()
    rows = db.q(
        "SELECT date, sum(calories) c FROM meals WHERE date >= ? AND date < ? GROUP BY date",
        (since, today.isoformat()),
    )
    if not rows:
        return None, 0
    return sum(r["c"] for r in rows) / len(rows), len(rows)


def estimate_maintenance(avg_intake: float, change_per_week: float, unit: str) -> int:
    per_unit = CAL_PER_KG if unit == "kg" else CAL_PER_LB
    return round(avg_intake - change_per_week * per_unit / 7)


def energy_balance_insight(db: DB, today: date, defaults: dict, rate: float | None) -> str | None:
    g = goals(db, defaults)
    intake, logged_days = avg_calories(db, today)
    if rate is None or intake is None or logged_days < 10:
        return None
    unit = g["weight_unit"]
    maint = estimate_maintenance(intake, rate, unit)
    direction = g["weight_direction"]
    flat = 0.25 if unit == "lb" else 0.1
    base = f"Avg intake {round(intake)} cal over {logged_days} days, weight trend {rate:+g} {unit}/week → estimated maintenance ≈ {maint} cal."
    if direction == "cut" and rate > -flat:
        return base + f" You're not losing yet; try ~{maint - 500} cal/day for ~1 {unit}/week."
    if direction == "bulk" and rate < flat:
        return base + f" You're not gaining yet; try ~{maint + 300} cal/day for a lean bulk."
    if direction == "maintain" and abs(rate) > 2 * flat:
        return base + f" Drifting; aim for ~{maint} cal/day to hold steady."
    return base

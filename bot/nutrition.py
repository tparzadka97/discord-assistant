"""Calories, protein, saved meals, body weight trend."""
from __future__ import annotations

import json
import re
from collections import defaultdict
from datetime import date, datetime, timedelta

from .db import DB

CAL_PER_LB = 3500
CAL_PER_KG = 7700
FULL_DAY = 0.5      # a past day under half the calorie goal was only partly logged
USUAL_DAYS = 60     # how far back to look for foods the user keeps having
TREND_DAYS = 60     # how far back to look when weigh-ins are too sparse for 7-day averages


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
             float(it.get("carbs") or 0), float(it.get("fat") or 0), "web" if it.get("looked_up") else source),
        ))
    return {"logged_entry_ids": ids}


def looked_up_foods(db: DB, n: int = 40) -> list[str]:
    """Foods whose numbers came from a web page, newest first, so they needn't be searched for again."""
    rows = db.q("SELECT name, calories, protein, carbs, fat FROM meals WHERE id IN "
                "(SELECT max(id) FROM meals WHERE source = 'web' GROUP BY lower(name)) ORDER BY id DESC LIMIT ?", (n,))
    return [f"{r['name']} {r['calories']:g} cal {r['protein']:g}P/{r['carbs']:g}C/{r['fat']:g}F" for r in rows]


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


def _plain_name(name: str) -> str:
    """Without the amounts in brackets, so "protein shake (1 scoop)" and "(2 scoops)" count as one food."""
    return " ".join(re.sub(r"\([^)]*\)", " ", name).split())


def usual_foods(db: DB, now: datetime, n: int = 20) -> list[dict]:
    """Saved meals, plus foods eaten on two or more days: [{kind, name, label, calories, protein, today}].
    Best first: the most often and most recently eaten, with a nudge up for things logged around this hour.
    kind and name are what log_usual needs to log it again."""
    today = now.date()
    rows = [dict(r) for r in db.q("SELECT id, date, logged_at, name, calories, protein FROM meals "
                                  "WHERE date > ? AND date <= ? ORDER BY id",
                                  ((today - timedelta(days=USUAL_DAYS)).isoformat(), today.isoformat()))]
    foods = []
    in_a_meal = set()
    for meal in list_saved_meals(db):
        parts = {i["name"].lower() for i in meal["items"]}
        in_a_meal |= parts
        by_day: dict[str, dict] = defaultdict(dict)
        for r in rows:
            if r["name"].lower() in parts:
                by_day[r["date"]][r["name"].lower()] = r
        foods.append({"kind": "meal", "name": meal["name"], "label": meal["name"], "calories": meal["calories"],
                      "protein": round(sum(i.get("protein") or 0 for i in meal["items"])),
                      "eaten": {d: next(iter(got.values())) for d, got in by_day.items() if len(got) == len(parts)}})
    singles: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        if r["name"].lower() not in in_a_meal:
            singles[_plain_name(r["name"]).lower()].append(r)
    for same in singles.values():
        eaten = {r["date"]: r for r in same}
        if len(eaten) > 1:
            last = same[-1]
            foods.append({"kind": "food", "name": last["name"], "label": _plain_name(last["name"]) or last["name"],
                          "calories": round(last["calories"]), "protein": round(last["protein"]), "eaten": eaten})

    def score(food: dict) -> float:
        total = 0.0
        for day, r in food["eaten"].items():
            this_hour = abs(datetime.fromisoformat(r["logged_at"]).hour - now.hour) <= 2
            total += 0.5 ** ((today - date.fromisoformat(day)).days / 30) * (1.5 if this_hour else 1)
        return total

    foods.sort(key=score, reverse=True)
    return [{**{k: f[k] for k in ("kind", "name", "label", "calories", "protein")},
             "today": today.isoformat() in f["eaten"]} for f in foods[:n]]


def log_usual(db: DB, day: str, now_iso: str, kind: str, name: str) -> list[int]:
    """Log a saved meal, or a food with the numbers it had last time. Returns the new entry ids."""
    if kind == "meal":
        row = db.one("SELECT items FROM saved_meals WHERE name = ?", (name.lower(),))
        items = json.loads(row["items"]) if row else []
    else:
        items = [dict(r) for r in db.q("SELECT name, calories, protein, carbs, fat FROM meals WHERE name = ? "
                                       "ORDER BY id DESC LIMIT 1", (name,))]
    if not items:
        raise LookupError(f"I can't find {name} any more")
    return log_food(db, day, now_iso, items, "manual")["logged_entry_ids"]


def half_logged(summary: dict) -> bool:
    return summary["totals"]["calories"] < FULL_DAY * (summary["calorie_goal"] or 0)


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
    if half_logged(summary):
        return (f"🍽️ Today looks only partly logged: {t['calories']:,} of {summary['calorie_goal']:,} cal. "
                "What else did you eat?")
    if cal_left <= 0 and (pro_left is None or pro_left <= 0):
        return None
    parts = []
    if cal_left > 0:
        parts.append(f"**{cal_left:,} cal**")
    if pro_left and pro_left > 0:
        parts.append(f"**{pro_left} g protein**")
    msg = f"⏰ {' and '.join(parts)} left before bed ({bedtime})."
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


def parse_weight(text: str, unit: str, last: float | None) -> float:
    """A typed weight as a number. Raises ValueError with what to tell the user."""
    m = re.fullmatch(r"\s*(\d+(?:[.,]\d+)?)\s*(lb|lbs|kg)?\.?\s*", text, re.I)
    if not m:
        raise ValueError(f"I couldn't read \"{text}\" as a weight. Just the number is enough, like 150.5.")
    if m[2] and m[2].lower().rstrip("s") != unit:
        raise ValueError(f"I track your weight in {unit}, so send it in {unit}.")
    weight = float(m[1].replace(",", "."))
    if last and abs(weight - last) > 0.15 * last:
        raise ValueError(f"{weight:g} {unit} is a long way from your last weigh-in ({last:g}), so I didn't log it. "
                         "If it's right, tell me in a message.")
    return weight


def weighed_in(db: DB, day: str) -> bool:
    return db.one("SELECT 1 FROM weights WHERE date = ?", (day,)) is not None


def moving_average(points: list[tuple[str, float]], end: date, window: int = 7) -> float | None:
    start = end - timedelta(days=window - 1)
    vals = [w for d, w in points if start.isoformat() <= d <= end.isoformat()]
    return round(sum(vals) / len(vals), 1) if vals else None


def slope_per_week(points: list[tuple[str, float]]) -> float | None:
    """Best-fit change per week, for weigh-ins at least a week apart from first to last."""
    if len(points) < 2:
        return None
    xs = [date.fromisoformat(d).toordinal() for d, _ in points]
    if xs[-1] - xs[0] < 7:
        return None
    mx, my = sum(xs) / len(xs), sum(w for _, w in points) / len(points)
    num = sum((x - mx) * (w - my) for x, (_, w) in zip(xs, points))
    return round(7 * num / sum((x - mx) ** 2 for x in xs), 2)


def weight_trend(db: DB, today: date, defaults: dict, days: int = 28) -> dict:
    unit = goals(db, defaults)["weight_unit"]
    since = (today - timedelta(days=days)).isoformat()
    recent = [(r["date"], r["weight"]) for r in db.q(
        "SELECT date, weight FROM weights WHERE date >= ? AND date <= ? ORDER BY date",
        ((today - timedelta(days=max(days, TREND_DAYS))).isoformat(), today.isoformat()))]
    pts = [p for p in recent if p[0] >= since]
    avg_now = moving_average(pts, today)
    avg_week_ago = moving_average(pts, today - timedelta(days=7))
    rate = round(avg_now - avg_week_ago, 2) if avg_now is not None and avg_week_ago is not None else None
    g = goals(db, defaults)
    change, based_on = rate, "7-day averages"
    if rate is None:
        change = slope_per_week(recent)
        based_on = f"{len(recent)} weigh-ins from {recent[0][0]} to {recent[-1][0]}" if change is not None else None
    return {
        "unit": unit,
        "latest": recent[-1] if recent else None,
        "days_since_weigh_in": (today - date.fromisoformat(recent[-1][0])).days if recent else None,
        "avg_7d": avg_now,
        "change_per_week": change,
        "change_based_on": based_on,
        "warning": direction_warning(g["weight_direction"], change, unit),
        "goal_weight": g["goal_weight"],
        "direction": g["weight_direction"],
        "entries": len(pts),
        "insight": energy_balance_insight(db, today, defaults, rate),
    }


def direction_warning(direction: str | None, change: float | None, unit: str) -> str | None:
    flat = 0.25 if unit == "lb" else 0.1
    if change is None:
        return None
    if direction == "bulk" and change <= -flat:
        return "You're trying to bulk, but your weight is going down."
    if direction == "cut" and change >= flat:
        return "You're trying to cut, but your weight is going up."
    return None


def avg_calories(db: DB, today: date, defaults: dict, days: int = 14) -> tuple[float | None, int, int]:
    """(average, full days, partly logged days) over past days, excluding today. Partly logged days
    are left out of the average, since one snack on its own would drag it down."""
    since = (today - timedelta(days=days)).isoformat()
    rows = db.q(
        "SELECT date, sum(calories) c FROM meals WHERE date >= ? AND date < ? GROUP BY date",
        (since, today.isoformat()),
    )
    floor = FULL_DAY * (goals(db, defaults)["calorie_goal"] or 0)
    full = [r["c"] for r in rows if r["c"] >= floor]
    return (sum(full) / len(full) if full else None), len(full), len(rows) - len(full)


def estimate_maintenance(avg_intake: float, change_per_week: float, unit: str) -> int:
    per_unit = CAL_PER_KG if unit == "kg" else CAL_PER_LB
    return round(avg_intake - change_per_week * per_unit / 7)


def energy_balance_insight(db: DB, today: date, defaults: dict, rate: float | None) -> str | None:
    g = goals(db, defaults)
    intake, logged_days, _ = avg_calories(db, today, defaults)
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

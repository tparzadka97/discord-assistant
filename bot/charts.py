"""Weekly report charts (PNG bytes)."""
from __future__ import annotations

import io
from datetime import date, timedelta

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

from . import fitness, nutrition  # noqa: E402
from .db import DB  # noqa: E402


def weekly_chart(db: DB, today: date, defaults: dict) -> bytes | None:
    since = today - timedelta(days=56)
    lifts = fitness.top_lifts(db)
    weights = [(r["date"], r["weight"]) for r in db.q(
        "SELECT date, weight FROM weights WHERE date >= ? ORDER BY date", (since.isoformat(),))]
    cals = [(r["date"], r["c"]) for r in db.q(
        "SELECT date, sum(calories) c FROM meals WHERE date >= ? AND date < ? GROUP BY date ORDER BY date",
        ((today - timedelta(days=28)).isoformat(), today.isoformat()))]
    if not (lifts or weights or cals):
        return None

    g = nutrition.goals(db, defaults)
    fig, axes = plt.subplots(3, 1, figsize=(8, 10))
    ax = axes[0]
    for lift in lifts:
        s = fitness.e1rm_series(db, lift, since)
        if s:
            ax.plot([date.fromisoformat(d) for d, _ in s], [v for _, v in s], marker="o", label=lift)
    ax.set_title("Estimated 1RM, top lifts (8 weeks)")
    if lifts:
        ax.legend(fontsize=8)

    ax = axes[1]
    if weights:
        xs = [date.fromisoformat(d) for d, _ in weights]
        ax.scatter(xs, [w for _, w in weights], s=12, alpha=0.4, label="daily")
        avg = [nutrition.moving_average(weights, x) for x in xs]
        ax.plot(xs, avg, linewidth=2, label="7-day avg")
        if g["goal_weight"]:
            ax.axhline(g["goal_weight"], linestyle="--", linewidth=1, label="goal")
        ax.legend(fontsize=8)
    ax.set_title(f"Body weight ({g['weight_unit']})")

    ax = axes[2]
    if cals:
        ax.bar([date.fromisoformat(d) for d, _ in cals], [c for _, c in cals])
        if g["calorie_goal"]:
            ax.axhline(g["calorie_goal"], linestyle="--", linewidth=1, color="black", label="goal")
            ax.legend(fontsize=8)
    ax.set_title("Daily calories (4 weeks)")

    for ax in axes:
        ax.tick_params(axis="x", labelrotation=30, labelsize=8)
    fig.tight_layout()
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=110)
    plt.close(fig)
    return buf.getvalue()


def weekly_text(db: DB, today: date, defaults: dict) -> str:
    start = today - timedelta(days=6)
    n_workouts = db.one("SELECT count(*) n FROM workouts WHERE date BETWEEN ? AND ?",
                        (start.isoformat(), today.isoformat()))["n"]
    vol = fitness.weekly_volume(db, start, today)
    intake, days = nutrition.avg_calories(db, today + timedelta(days=1), days=7)
    trend = nutrition.weight_trend(db, today, defaults)
    lines = [f"**Weekly report ({start:%b %d} – {today:%b %d})**",
             f"🏋️ {n_workouts} workouts · sets by muscle: " + (", ".join(f"{k} {v}" for k, v in vol.items()) or "none")]
    if intake:
        lines.append(f"🍽️ Avg {round(intake)} cal/day over {days} logged days (goal {nutrition.goals(db, defaults)['calorie_goal']})")
    if trend["avg_7d"]:
        rate = f", {trend['change_per_week']:+g} {trend['unit']}/week" if trend["change_per_week"] is not None else ""
        lines.append(f"⚖️ 7-day avg {trend['avg_7d']} {trend['unit']}{rate}")
    if trend["insight"]:
        lines.append(f"💡 {trend['insight']}")
    return "\n".join(lines)

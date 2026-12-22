"""Weekly report charts (PNG bytes)."""
from __future__ import annotations

import io
import textwrap
from datetime import date, timedelta

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.dates import AutoDateLocator, DateFormatter  # noqa: E402
from matplotlib.patches import FancyBboxPatch  # noqa: E402
from matplotlib.ticker import MaxNLocator  # noqa: E402

from . import fitness, nutrition  # noqa: E402
from .db import DB  # noqa: E402


# One dark look that sits well on Discord's cards. Every panel is a single series, so one blue does it all.
SURFACE, INK, MUTED, GRID, LINE = "#242429", "#efefef", "#a6a6ab", "#3d3d44", "#338ced"
STYLE = {
    "font.family": ["Helvetica Neue", "Arial", "DejaVu Sans"], "font.size": 11,
    "figure.facecolor": SURFACE, "axes.facecolor": SURFACE, "savefig.facecolor": SURFACE,
    "text.color": INK, "axes.labelcolor": MUTED, "xtick.color": MUTED, "ytick.color": MUTED,
    "axes.edgecolor": GRID, "axes.spines.top": False, "axes.spines.right": False, "axes.spines.left": False,
    "xtick.major.size": 0, "ytick.major.size": 0, "xtick.labelsize": 10, "ytick.labelsize": 10,
}
LIFT_WEEKS, CALORIE_DAYS = 8, 28


def _strength_rows(db: DB, since: date) -> list[dict]:
    """Each main lift's estimated max as % change since its first session in the window."""
    rows = []
    for lift in fitness.main_lifts(db, since):
        series = fitness.e1rm_series(db, lift, since)
        if len(series) < 2:
            continue
        first = series[0][1]
        rows.append({"lift": lift, "days": [date.fromisoformat(d) for d, _ in series],
                     "pct": [100 * (v - first) / first for _, v in series], "now": series[-1][1]})
    return rows


def _draw_strength(axes, rows: list[dict], first: date, last: date, unit: str) -> None:
    # one scale for every row, so a 4% gain never looks as big as a 20% one
    top = max(10, *(max(r["pct"]) for r in rows))
    low = min(-10, *(min(r["pct"]) for r in rows))
    pad = (top - low) * 0.12
    for ax, r in zip(axes, rows):
        ax.axis("off")
        ax.set_xlim(first, last)
        ax.set_ylim(low - pad, top + pad)
        ax.axhline(0, color=GRID, linewidth=1)
        ax.plot(r["days"], r["pct"], color=LINE, linewidth=2, solid_capstyle="round", clip_on=False)
        ax.plot(r["days"][-1:], r["pct"][-1:], "o", color=LINE, markersize=7, markeredgecolor=SURFACE,
                markeredgewidth=1.5, clip_on=False)
        name = fitness.pretty_name(fitness.short_name(r["lift"]))
        ax.text(-0.04, 0.5, textwrap.fill(name, 20), transform=ax.transAxes, ha="right", va="center", linespacing=1.15)
        change = round(r["pct"][-1])
        ax.text(1.04, 0.68, f"{change:+d}%" if change else "0%", transform=ax.transAxes, va="center", fontsize=12)
        ax.text(1.04, 0.24, f"{r['now']:g} {unit}", transform=ax.transAxes, va="center", fontsize=10, color=MUTED)


def _goal_line(ax, value: float, text: str) -> None:
    ax.axhline(value, color=MUTED, linewidth=1, linestyle=(0, (4, 3)))
    ax.annotate(text, (0, value), xycoords=("axes fraction", "data"), xytext=(0, 4), textcoords="offset points",
                color=MUTED, fontsize=10, bbox={"facecolor": SURFACE, "edgecolor": "none", "pad": 1})


def _draw_weight(ax, weights: list[tuple], goal: float | None, unit: str, today: date) -> None:
    days = [date.fromisoformat(d) for d, _ in weights]
    if len(weights) > 6:  # enough to smooth; with a few weigh-ins the average is just the same dots moved
        ax.plot(days, [w for _, w in weights], "o", color=MUTED, markersize=4)
        ax.plot(days, [nutrition.moving_average(weights, d) for d in days], color=LINE, linewidth=2)
    else:
        ax.plot(days, [w for _, w in weights], "o-", color=LINE, linewidth=2, markersize=7,
                markeredgecolor=SURFACE, markeredgewidth=1.5)
    values = [w for _, w in weights] + ([goal] if goal else [])
    room = max(2.0, (max(values) - min(values)) * 0.25)
    ax.set_ylim(min(values) - room, max(values) + room)
    ax.set_xlim(days[0] - timedelta(days=2), max(today, days[-1] + timedelta(days=6)))  # a gap since the last one shows
    ax.annotate(f"{weights[-1][1]:g} {unit}", (days[-1], weights[-1][1]), xytext=(9, 0),
                textcoords="offset points", va="center")
    if goal:
        _goal_line(ax, goal, f"Goal {goal:g}")


def _draw_calories(ax, cals: list[tuple], goal: float | None, today: date) -> bool:
    """Returns whether any day is drawn hollow, for the title to explain."""
    hollow = False
    for d, c in cals:
        partial = bool(goal) and c < nutrition.FULL_DAY * goal
        hollow |= partial
        ax.bar(date.fromisoformat(d), c, width=0.8, facecolor=SURFACE if partial else LINE, edgecolor=LINE, linewidth=1.2)
    ax.set_xlim(today - timedelta(days=CALORIE_DAYS + 0.5), today)
    ax.set_ylim(0, max([c for _, c in cals] + [goal or 0]) * 1.2)
    ax.yaxis.set_major_locator(MaxNLocator(3))
    ax.yaxis.set_major_formatter(lambda v, _: f"{v:,.0f}")
    if goal:
        _goal_line(ax, goal, f"Goal {goal:,.0f}")
    return hollow


def weekly_chart(db: DB, today: date, defaults: dict) -> bytes | None:
    """Only the panels there's data for; None if there's none at all."""
    since = today - timedelta(weeks=LIFT_WEEKS)
    lifts = _strength_rows(db, since)
    weights = [(r["date"], r["weight"]) for r in db.q(
        "SELECT date, weight FROM weights WHERE date >= ? ORDER BY date", (since.isoformat(),))]
    cals = [(r["date"], r["c"]) for r in db.q(
        "SELECT date, sum(calories) c FROM meals WHERE date >= ? AND date < ? GROUP BY date ORDER BY date",
        ((today - timedelta(days=CALORIE_DAYS)).isoformat(), today.isoformat()))]
    g = nutrition.goals(db, defaults)
    panels = [("lifts", 0.55 * len(lifts) + 0.35)] * bool(lifts) + [("weight", 1.9)] * bool(weights) + \
             [("calories", 1.9)] * bool(cals)
    if not panels:
        return None

    with plt.rc_context(STYLE):
        # 5 inches wide keeps the text readable when Discord shrinks the picture on a phone
        fig = plt.figure(figsize=(5, sum(h for _, h in panels) + 0.55 * len(panels)))
        height = fig.get_figheight()
        y = height
        for kind, h in panels:
            y -= 0.5
            title = lambda text: fig.text(0.05, (y + 0.14) / height, text, fontsize=13, va="center")  # noqa: E731, B023
            if kind == "lifts":
                title("Strength (est. 1RM)")
                axes = [fig.add_axes((0.40, (y - 0.55 * (i + 1) + 0.04) / height, 0.40, 0.47 / height))
                        for i in range(len(lifts))]
                first, last = min(r["days"][0] for r in lifts), max(r["days"][-1] for r in lifts)
                _draw_strength(axes, lifts, first, last, g["weight_unit"])
                y -= 0.55 * len(lifts)
                fig.text(0.40, (y - 0.08) / height, f"{first:%b %-d}", color=MUTED, fontsize=10,
                         va="center")
                fig.text(0.80, (y - 0.08) / height, f"{last:%b %-d}", color=MUTED, fontsize=10,
                         va="center", ha="right")
                y -= h - 0.55 * len(lifts) + 0.05
                continue
            ax = fig.add_axes((0.13, (y - h + 0.35) / height, 0.82, (h - 0.35) / height))
            ax.grid(axis="y", color=GRID, linewidth=0.6)
            ax.set_axisbelow(True)
            if kind == "weight":
                title("Body weight")
                _draw_weight(ax, weights, g["goal_weight"], g["weight_unit"], today)
                ax.yaxis.set_major_locator(MaxNLocator(4, integer=True))
            else:
                hollow = _draw_calories(ax, cals, g["calorie_goal"], today)
                title("Calories per day" + (" (hollow: partly logged)" if hollow else ""))
            ax.xaxis.set_major_locator(AutoDateLocator(minticks=3, maxticks=5))
            ax.xaxis.set_major_formatter(DateFormatter("%b %-d"))
            y -= h + 0.05
        buf = io.BytesIO()
        fig.savefig(buf, format="png", dpi=220)
        plt.close(fig)
    return buf.getvalue()


def weekly_text(db: DB, today: date, defaults: dict) -> str:
    start = today - timedelta(days=6)
    n_workouts = db.one("SELECT count(*) n FROM workouts WHERE date BETWEEN ? AND ?",
                        (start.isoformat(), today.isoformat()))["n"]
    vol = fitness.weekly_volume(db, start, today)
    intake, days, partial = nutrition.avg_calories(db, today + timedelta(days=1), defaults, days=7)
    trend = nutrition.weight_trend(db, today, defaults)
    lines = [f"🏋️ {n_workouts} workout{'s' if n_workouts != 1 else ''}"
             + (" · sets: " + ", ".join(f"{k} {v}" for k, v in vol.items()) if vol else "")]
    skipped = f"{partial} partly logged day{'s' if partial != 1 else ''}"
    if intake:
        lines.append(f"🍽️ Avg {round(intake)} cal/day over {days} full day{'s' if days != 1 else ''} "
                     f"(goal {nutrition.goals(db, defaults)['calorie_goal']})" + (f", leaving out {skipped}" if partial else ""))
    elif partial:
        lines.append(f"🍽️ No full days of food logged this week, just {skipped}")
    if trend["latest"]:
        day, weight = trend["latest"]
        ago = trend["days_since_weigh_in"]
        line = (f"⚖️ 7-day avg {trend['avg_7d']} {trend['unit']}" if trend["avg_7d"] else
                f"⚖️ Last weigh-in {weight:g} {trend['unit']} on {date.fromisoformat(day):%b %d} ({ago} days ago)")
        if trend["change_per_week"] is not None:
            line += f", {trend['change_per_week']:+g} {trend['unit']}/week"
            if trend["change_based_on"] != "7-day averages":
                line += f" (rough, from {trend['change_based_on'].split(' from ')[0]})"
        lines.append(line)
        if trend["warning"]:
            lines.append(f"⚠️ {trend['warning']}")
        if ago >= 7:
            lines.append("Weigh in a few mornings this week so I can track it properly.")
    if trend["insight"]:
        lines.append(f"💡 {trend['insight']}")
    return "\n".join(lines)


# ------------------------------------------------------------ market brief
STANCES = [("bullish", "▲", "Bullish", "#3ba55c"), ("mixed", "◆", "Split", "#d9a02b"),
           ("bearish", "▼", "Bearish", "#e5534b"), ("neutral", "●", "Neutral", "#a6a6ab")]
BRIEF_WIDTH, BRIEF_ROW, BRIEF_HEAD, BRIEF_GAP = 396, 34, 26, 12  # points


def _fit(ax, x: float, y: float, text: str, width: float, size: float = 14, **style) -> None:
    """Write text in at most this many points, smaller if it has to be, cut short only as a last resort.
    parse_math is off because two prices in one line ("$40K to $46K") would be read as a formula."""
    t = ax.text(x, y, text, va="center", fontsize=size, parse_math=False, **style)
    wide = lambda: t.get_window_extent().width * 72 / ax.figure.dpi
    if wide() > width:
        t.set_fontsize(max(10.5, size * width / wide()))
    while wide() > width and len(text) > 1:
        text = text[:-1].rstrip()
        t.set_text(text + "…")


def brief_picture(tickers: list[dict]) -> bytes | None:
    """The tickers people are talking about, grouped by which way, with the reason in a few words."""
    groups = [(mark, label, color, rows) for stance, mark, label, color in STANCES
              if (rows := [t for t in tickers if t["stance"] == stance])]
    if not groups:
        return None
    height = 24 + sum(BRIEF_HEAD + BRIEF_ROW * len(g[3]) for g in groups) + BRIEF_GAP * (len(groups) - 1)
    with plt.rc_context(STYLE):
        fig = plt.figure(figsize=(BRIEF_WIDTH / 72, height / 72))
        ax = fig.add_axes((0, 0, 1, 1))
        ax.axis("off")
        ax.set_xlim(0, BRIEF_WIDTH)
        ax.set_ylim(height, 0)
        y = 12
        for mark, label, color, rows in groups:
            ax.text(16, y + 9, mark, color=color, fontsize=12, va="center")
            ax.text(33, y + 9, label, color=MUTED, fontsize=13, va="center")
            y += BRIEF_HEAD
            for t in rows:
                mid = y + BRIEF_ROW / 2 - 3
                ax.add_patch(FancyBboxPatch((16, mid - 12), 78, 24, boxstyle="round,pad=0,rounding_size=6",
                                            facecolor=color, alpha=0.22, edgecolor="none"))
                _fit(ax, 55, mid + 0.5, t["symbol"], 68, ha="center", fontweight="bold")
                many = len(t["creators"]) > 1
                _fit(ax, 106, mid + 0.5, t["short"], BRIEF_WIDTH - 106 - (76 if many else 16))
                if many:
                    ax.text(BRIEF_WIDTH - 16, mid + 0.5, f"{len(t['creators'])} creators", ha="right", va="center", fontsize=11, color=MUTED)
                y += BRIEF_ROW
            y += BRIEF_GAP
        buf = io.BytesIO()
        fig.savefig(buf, format="png", dpi=200)
        plt.close(fig)
    return buf.getvalue()

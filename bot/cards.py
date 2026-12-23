"""What messages look like in Discord: cards (embeds) and the buttons under them.

A button's whole state is in its custom_id ("coach:undo:s264-266"), so it still works after a restart.
AssistantBot.on_button decides what each one does."""
from __future__ import annotations

import re
from datetime import date, datetime

import discord

from . import fitness, market, nutrition
from .db import DB

BLUE, GREEN, RED, AMBER, GRAY = 0x338CED, 0x0AAC23, 0xDC3C3D, 0xFBB315, 0x808080
STANCE_COLOR = {"bullish": GREEN, "bearish": RED, "mixed": AMBER, "neutral": GRAY}
MAX_LABEL, MAX_ID, MAX_DESC, MAX_FIELD, MAX_BUTTONS = 80, 100, 4096, 1024, 25


# ------------------------------------------------------------ buttons
class ActionButton(discord.ui.DynamicItem[discord.ui.Button], template=r"coach:(?P<action>[a-z]+):(?P<arg>.+)"):
    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(item)

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.client.on_button(interaction, self.custom_id, self.item.label or "")


def button(label: str, action: str, arg: str, primary: bool = False) -> ActionButton | None:
    """None if Discord wouldn't take the id, so one odd meal name can't break the whole message."""
    custom_id = f"coach:{action}:{arg}"
    if len(custom_id) > MAX_ID or "\n" in custom_id:
        return None
    if len(label) > MAX_LABEL:
        label = label[:MAX_LABEL - 1] + "…"
    style = discord.ButtonStyle.primary if primary else discord.ButtonStyle.secondary
    return ActionButton(discord.ui.Button(label=label, custom_id=custom_id, style=style))


class FoodPicker(discord.ui.DynamicItem[discord.ui.Select], template=r"coachfood:(?P<day>\d{4}-\d\d-\d\d)"):
    """A menu of usual foods. Pick any number and they're logged together, on the day in the id."""
    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(item)

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.client.on_foods_picked(interaction, self.custom_id.split(":")[1], interaction.data["values"])


def food_picker(foods: list[dict], day: str) -> FoodPicker | None:
    options = [discord.SelectOption(label=_upper_first(f["label"])[:100], value=f"{f['kind']}:{f['name']}",
                                    description=f"{f['calories']:,} cal, {f['protein']} g protein")
               for f in foods if len(f["name"]) < 90][:25]
    if not options:
        return None
    return FoodPicker(discord.ui.Select(custom_id=f"coachfood:{day}", placeholder="Pick everything you had",
                                        min_values=1, max_values=len(options), options=options))


class WeightModal(discord.ui.Modal, title="Today's weight"):
    def __init__(self, unit: str, last: float | None):
        super().__init__()
        self.weight = discord.ui.TextInput(label=f"Weight in {unit}", placeholder=f"{last:g}" if last else None, max_length=12)
        self.add_item(self.weight)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.client.on_weight(interaction, self.weight.value)


def view_of(buttons: list) -> discord.ui.View | None:
    buttons = [b for b in buttons if b is not None][:MAX_BUTTONS]
    if not buttons:
        return None
    view = discord.ui.View(timeout=None)
    for b in buttons:
        view.add_item(b)
    return view


def view_without(message: discord.Message, used: set[str]) -> discord.ui.View | None:
    """The message's buttons minus the ones already used. "Same" and "Did" for one exercise go together."""
    done = {_exercise_key(cid) for cid in used} - {None}
    kept = []
    for child in discord.ui.View.from_message(message).children:
        if getattr(child, "url", None):
            kept.append(discord.ui.Button(label=child.label, url=child.url))
        elif isinstance(child, discord.ui.Button) and child.custom_id not in used and _exercise_key(child.custom_id) not in done:
            kept.append(ActionButton(discord.ui.Button(label=child.label, custom_id=child.custom_id, style=child.style)))
    return view_of(kept)


def _exercise_key(custom_id: str) -> str | None:
    _, action, arg = custom_id.split(":", 2)
    return arg.partition("@")[0] if action in ("same", "did") else None


def pack_ids(ids: list[int]) -> str:
    """[4, 5, 6, 9] -> "4-6,9" """
    runs: list[list[int]] = []
    for i in sorted(set(ids)):
        if runs and i == runs[-1][1] + 1:
            runs[-1][1] = i
        else:
            runs.append([i, i])
    return ",".join(str(a) if a == b else f"{a}-{b}" for a, b in runs)


def unpack_ids(text: str) -> list[int]:
    out: list[int] = []
    for part in text.split(","):
        a, _, b = part.partition("-")
        out += range(int(a), int(b or a) + 1)
    return out


def undo_button(kind: str, ids: list[int], now: datetime) -> ActionButton | None:
    """kind: s(ets) or f(ood). SQLite hands a deleted row's id to the next one, so the time is there
    to keep an old button from removing something logged since."""
    return button("Undo", "undo", f"{kind}{pack_ids(ids)}@{int(now.timestamp())}")


def parse_undo(db: DB, arg: str) -> tuple[str, list[int]]:
    kind, (ids, _, stamp) = arg[0], arg[1:].partition("@")
    table = {"s": "sets", "f": "meals"}[kind]
    rows = ((i, db.one(f"SELECT logged_at FROM {table} WHERE id = ?", (i,))) for i in unpack_ids(ids))
    return kind, [i for i, r in rows if r and datetime.fromisoformat(r["logged_at"]).timestamp() <= int(stamp)]


# ------------------------------------------------------------ pieces
def bar(value: float, goal: float, width: int = 10) -> str:
    """Only full once the goal is reached."""
    filled = max(0, min(width, int(width * value / goal))) if goal else 0
    return "▰" * filled + "▱" * (width - filled)


def _upper_first(text: str) -> str:
    return text[:1].upper() + text[1:]


def plain(embeds: list[discord.Embed]) -> str:
    """The same information as text, for when Discord won't take the card."""
    parts = []
    for e in embeds:
        parts += [f"**{e.title}**" if e.title else "", e.description or ""]
        parts += [f"{f.name}: {f.value}" for f in e.fields]
    return "\n".join(p for p in parts if p)


# ------------------------------------------------------------ workouts
def pack_sets(sets: list[dict]) -> str:
    """[185 x 15, 185 x 12] -> "185x15,185x12" """
    return ",".join(f"{s['weight']:g}x{s['reps']}" for s in sets)


def unpack_sets(text: str) -> list[dict]:
    return [{"weight": float(w), "reps": int(r)} for w, r in (part.split("x") for part in text.split(","))]


def exercise_buttons(db: DB, session: dict | None, rep_target: int | None) -> list:
    """For when an exercise is done: the same sets as last time, or the ones that were suggested."""
    if not session:
        return []
    last = [{"weight": s["weight"], "reps": s["reps"]} for s in session["sets"]]
    _, goal = fitness.next_sets(db, session["exercise"], session["date"], rep_target)
    return [button(f"Same: {fitness.fmt_sets(last)}", "same", str(session["set_id"])),
            button(f"Did {fitness.fmt_sets(goal)}", "did", f"{session['set_id']}@{pack_sets(goal)}")
            if goal and goal != last else None]


def add_plan(embed: discord.Embed, db: DB, plan: dict, rep_target: int | None) -> None:
    """How far through the day it is, and what's next. Goes last, below the numbers for what was just done."""
    done, total = len(plan["done"]), len(plan["done"]) + len(plan["left"])
    value = bar(done, total, total if total <= 12 else 10)
    if plan["left"]:
        s = plan["left"][0]
        tip = fitness.next_time(db, s["exercise"], s["date"], rep_target)
        value += f"\n**Next: {fitness.short_name(s['exercise'])}**\n{fitness.fmt_sets(s['sets'])} → {tip}"
    embed.add_field(name=f"{done} of {total} done" if plan["left"] else f"All {total} done", value=value, inline=False)


def next_card(db: DB, day: str, plan: dict, rep_target: int | None) -> tuple[discord.Embed, list]:
    """The start of a workout. After that, each logged exercise's card says what's next."""
    embed = discord.Embed(title=f"{plan['split'].capitalize()} day", color=BLUE)
    add_plan(embed, db, plan, rep_target)
    embed.set_footer(text="Tap once you've done them, or type your sets")
    return embed, exercise_buttons(db, plan["left"][0], rep_target) + [button("What's left", "left", day)]


def workout_card(db: DB, day: str, set_ids: list[int], rep_target: int | None, now: datetime) -> tuple[discord.Embed, list]:
    names = fitness.exercises_of(db, set_ids)
    stats = [fitness.exercise_day(db, day, n, rep_target) for n in names]
    records = [s for s in stats if s["record"]]
    embed = discord.Embed(color=GREEN if records else BLUE)
    if len(stats) == 1:
        s = stats[0]
        embed.title = ("🏆 New record: " if s["record"] else "") + fitness.pretty_name(s["exercise"])
        lines = [fitness.fmt_sets(s["sets"])]
        for name, value in s["facts"]:
            embed.add_field(name=name, value=_upper_first(value))
    else:
        embed.title = f"{len(stats)} exercises logged"
        lines = [f"{'🏆 ' if s['record'] else ''}**{fitness.pretty_name(s['exercise'])}**\n{fitness.fmt_sets(s['sets'])}"
                 for s in stats]
    plan = fitness.day_plan(db, day)
    if plan:
        add_plan(embed, db, plan, rep_target)
    embed.description = "\n".join(lines)[:MAX_DESC]
    # buttons log to today, so an earlier day's card only gets Undo
    left = plan["left"] if plan and day == now.date().isoformat() else []
    return embed, [
        *exercise_buttons(db, left[0] if left else None, rep_target),
        button("What's left", "left", day) if len(left) > 1 else None,
        undo_button("s", set_ids, now),
    ]


def left_card(db: DB, day: str, plan: dict | None, rep_target: int | None) -> tuple[discord.Embed, list]:
    if not plan or not plan["left"]:
        return discord.Embed(title="That's everything you usually do", color=GREEN), []
    lines = []
    for s in plan["left"]:
        tip = fitness.next_time(db, s["exercise"], s["date"], rep_target)
        lines.append(f"**{fitness.pretty_name(s['exercise'])}**\n{fitness.fmt_sets(s['sets'])}" + (f" → {tip}" if tip else ""))
    embed = discord.Embed(title=f"Left on {plan['split']} day", description="\n".join(lines)[:MAX_DESC], color=BLUE)
    embed.set_footer(text="Buttons log the same sets as last time")
    buttons = [button(fitness.pretty_name(fitness.short_name(s["exercise"])), "same", str(s["set_id"]))
               for s in plan["left"][:MAX_BUTTONS - 1]]
    if len(plan["left"]) > 1:
        buttons.append(button(f"All {len(plan['left'])}, same as last time", "rest", day))
    return embed, buttons


def checkin_card(text: str, can_start: bool, weighed_in: bool) -> tuple[discord.Embed, list]:
    title, _, body = text.partition("\n")
    embed = discord.Embed(title=title.replace("**", ""), description=body.strip()[:MAX_DESC] or None, color=BLUE)
    return embed, [button("Start workout", "start", "today", primary=True) if can_start else None,
                   None if weighed_in else weigh_button()]


# ------------------------------------------------------------ weight
NOT_WEIGHED = "Not yet today"


def weigh_button(label: str = "Log weight") -> ActionButton | None:
    return button(label, "weigh", "today")


def weight_card(db: DB, today: date, defaults: dict) -> tuple[discord.Embed, list]:
    """For just after weighing in."""
    t = nutrition.weight_trend(db, today, defaults)
    weight, unit = t["latest"][1], t["unit"]
    lines = []
    prev = db.one("SELECT date, weight FROM weights WHERE date < ? ORDER BY date DESC LIMIT 1", (today.isoformat(),))
    if prev:
        change = round(weight - prev["weight"], 1)
        lines.append(f"{f'{change:+g} {unit}' if change else 'No change'} since {date.fromisoformat(prev['date']):%b %-d}")
    if t["goal_weight"]:
        to_go = round(abs(t["goal_weight"] - weight), 1)
        lines.append(f"{to_go:g} {unit} to your goal of {t['goal_weight']:g}" if to_go else "That's your goal weight 🎉")
    if t["warning"]:
        lines.append(f"⚠️ {t['warning']}")
    return discord.Embed(title=f"⚖️ {weight:g} {unit}", description="\n".join(lines) or None, color=BLUE), \
        [weigh_button("Change it")]


def after_weigh_in(embed: discord.Embed, weight: str) -> discord.Embed:
    """The check-in or /today card, once its question about weight has been answered."""
    if embed.description:
        embed.description = embed.description.replace(fitness.WEIGH_IN_LINE, f"⚖️ {weight}").replace(NOT_WEIGHED, weight)
    return embed


# ------------------------------------------------------------ food
def food_buttons(db: DB, now: datetime, n: int = 3) -> list:
    """The usual foods not had yet today, and a menu for the rest."""
    foods = nutrition.usual_foods(db, now)
    top = [f for f in foods if not f["today"]][:n]
    return [button(f"{_upper_first(f['label'])} ({f['calories']:,} cal)", f["kind"], f["name"]) for f in top] + [
        button("More foods", "more", "today") if len(foods) > len(top) else None]


def food_card(db: DB, day: str, now: datetime, defaults: dict, meal_ids: list[int] = ()) -> tuple[discord.Embed, list]:
    today = now.date().isoformat()
    s = nutrition.day_summary(db, day, defaults)
    t = s["totals"]
    lines = []
    added = [e for e in s["entries"] if e["id"] in set(meal_ids)]
    if added:
        lines += [f"Added {_upper_first(e['name'])}: {round(e['calories']):,} cal, {round(e['protein'])} g"
                  + (" (looked up)" if e["source"] == "web" else "") for e in added] + [""]
    left = []
    if s["calorie_goal"]:
        lines += ["**Calories**", f"{bar(t['calories'], s['calorie_goal'])} {t['calories']:,} of {s['calorie_goal']:,}"]
        over = -s["calories_remaining"]
        left.append(f"{over:,} cal over" if over > 0 else f"{-over:,} cal left")
    if s["protein_goal"]:
        lines += ["**Protein**", f"{bar(t['protein'], s['protein_goal'])} {t['protein']} of {s['protein_goal']} g"]
        left.append("protein goal reached" if s["protein_remaining"] <= 0 else f"{s['protein_remaining']} g protein left")
    reached = bool(s["protein_goal"]) and s["protein_remaining"] <= 0
    title = "Today so far" if day == today else f"{date.fromisoformat(day):%A, %b %-d}"
    embed = discord.Embed(title=title, description="\n".join(lines)[:MAX_DESC], color=GREEN if reached else BLUE)
    if left:
        embed.set_footer(text=" · ".join(left))
    # saved meals are logged for today, so don't offer them under another day's card
    buttons = food_buttons(db, now) if day == today else []
    if meal_ids:
        buttons.append(undo_button("f", list(meal_ids), now))
    return embed, buttons


# ------------------------------------------------------------ videos, brief, weekly report
def _add_lines(embed: discord.Embed, name: str, lines: list[str]) -> None:
    """A full-width section with one line each, carried on in another section when Discord's limit is reached."""
    while lines:
        n = len(lines)
        while len("\n".join(lines[:n])) > MAX_FIELD:
            n -= 1
        embed.add_field(name=name, value="\n".join(lines[:n]), inline=False)
        name, lines = "\u200b", lines[n:]


def video_card(video: dict, analysis: dict | None, summary_coming: bool = False) -> tuple[discord.Embed, list]:
    embed = discord.Embed(title=video["title"][:256], url=video["url"], color=GRAY)
    embed.set_author(name=video["channel"][:256])
    embed.set_thumbnail(url=f"https://i.ytimg.com/vi/{video['video_id']}/mqdefault.jpg")
    watch = discord.ui.Button(label="Watch", url=video["url"])
    if not analysis:
        embed.description = market.SUMMARY_COMING if summary_coming else market.NO_SUMMARY
        return embed, [watch]
    embed.description = (analysis.get("one_liner") or analysis.get("summary") or "")[:MAX_DESC]
    if analysis.get("is_market_content"):
        mood = (analysis.get("overall_stance") or "").lower()
        embed.color = STANCE_COLOR.get(mood, GRAY)
        groups: dict[str, dict[str, str]] = {"bullish": {}, "bearish": {}, "mixed": {}}  # mixed: no clear side
        for t in analysis.get("tickers", []):
            group = groups.get(t["stance"].lower(), groups["mixed"])
            group.setdefault(t["ticker"].upper().lstrip("$"), (t.get("why") or "").strip())
        for stance, stocks in groups.items():
            _add_lines(embed, f"{market.STANCE_EMOJI[stance]} {stance.capitalize()}",
                       [f"- **{sym}** {why}".strip()[:MAX_FIELD] for sym, why in stocks.items()])
        if mood:
            embed.set_footer(text=f"Mood: {mood}")
    return embed, [button("Full summary", "full", video["video_id"]), watch]


def brief_card(brief: dict | str, day: datetime, has_picture: bool = False) -> tuple[discord.Embed, list]:
    title = f"Market brief · {day:%a, %b %-d}"
    if isinstance(brief, str):
        return discord.Embed(title=title, description=brief, color=GRAY), []
    embed = discord.Embed(title=title, color=STANCE_COLOR[brief["mood"]])
    lines = [f"{market.STANCE_EMOJI[brief['mood']]} **{brief['mood'].capitalize()}** · {brief['headline']}"]
    lines += [f"**{p['lead'].rstrip('.:')}**\n{p['text']}" for p in brief["points"]]
    embed.description = "\n\n".join(lines)[:MAX_DESC]
    if brief["coming_up"]:
        embed.add_field(name="Coming up", value="\n".join(f"`{e['when']}` {e['what']}" for e in brief["coming_up"])[:1024], inline=False)
    if has_picture:
        embed.set_image(url="attachment://brief.png")
    else:
        for stance in market.STANCE_EMOJI:
            if syms := [t["symbol"] for t in brief["tickers"] if t["stance"] == stance]:
                embed.add_field(name=f"{market.STANCE_EMOJI[stance]} {stance.capitalize()}", value=", ".join(syms)[:1024])
    creators = list(dict.fromkeys(v["channel"] for v in brief["videos"]))
    n = len(brief["videos"])
    embed.set_footer(text=f"{n} video{'s' * (n != 1)} from {', '.join(creators)} · Not financial advice"[:2048])
    return embed, [button("Full brief", "brief", brief["date"])]


def full_brief_card(text: str, day: date) -> discord.Embed:
    text = re.sub(r"\]\(<([^>\s]+)>\)", r"](\1)", text)  # cards don't unfurl links, so no need for <>
    if len(text) > MAX_DESC:
        text = text[:MAX_DESC].rsplit("\n", 1)[0]
    return discord.Embed(title=f"Full brief · {day:%a, %b %-d}", description=text, color=GRAY)


def weekly_card(title: str, text: str, has_chart: bool) -> discord.Embed:
    embed = discord.Embed(title=title, description=text[:MAX_DESC], color=BLUE)
    if has_chart:
        embed.set_image(url="attachment://weekly.png")
    return embed

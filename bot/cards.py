"""What messages say in Discord: cards of real text, each with its own buttons.

A Post is one message: a line of text, then its cards. A card is sections with a line between them. read() turns a
message back into a Post, which is how it gets changed after a tap.

A button's whole state is in its custom_id ("coach:undo:s264-266"), so it still works after a restart.
AssistantBot.on_button decides what each one does."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime

import discord

from . import fitness, market, nutrition
from .db import DB

BLUE, GREEN, RED, AMBER, GRAY = 0x338CED, 0x0AAC23, 0xDC3C3D, 0xFBB315, 0x808080
STANCE_COLOR = {"bullish": GREEN, "bearish": RED, "mixed": AMBER, "neutral": GRAY}
MAX_LABEL, MAX_ID, MAX_BUTTONS = 80, 100, 25
MAX_TEXT, MAX_PARTS = 4000, 40           # in one message with cards: characters, and parts of any kind
ALL = 10_000


# ------------------------------------------------------------ messages
@dataclass
class Card:
    color: int
    sections: list[list[str]]            # each text gets a little space around it, each section a line
    buttons: list = field(default_factory=list)
    picture: str = ""                    # url of one to put on top

    def __post_init__(self):
        self.sections = [kept for s in self.sections if (kept := [text for text in s if text])]
        self.buttons = [b for b in self.buttons if b is not None][:MAX_BUTTONS]

    def parts(self) -> int:
        """How many Discord counts, with a part for every text."""
        rows = len(_rows(self.buttons))
        lines = len(self.sections) - 1 + bool(rows)
        return 1 + bool(self.picture) + sum(map(len, self.sections)) + lines + rows + len(self.buttons)

    def draw(self, apart: bool, longest: int) -> discord.ui.Container:
        box = discord.ui.Container(accent_colour=self.color)
        if self.picture:
            box.add_item(discord.ui.MediaGallery(discord.MediaGalleryItem(self.picture)))
        for i, section in enumerate(self.sections):
            if i:
                box.add_item(discord.ui.Separator())
            texts = [_cut(text, longest) for text in section]
            for text in texts if apart else ["\n".join(texts)]:
                box.add_item(discord.ui.TextDisplay(text))
        for i, row in enumerate(_rows(self.buttons)):
            if not i:
                box.add_item(discord.ui.Separator())
            box.add_item(row)
        return box


@dataclass
class Post:
    text: str = ""
    cards: list[Card] = field(default_factory=list)
    buttons: list = field(default_factory=list)      # for the text, when there's no card

    def layout(self) -> discord.ui.LayoutView:
        """What to send. Over Discord's limits, texts lose their spacing or their ends, but none is left out."""
        rows = _rows(self.buttons)
        parts = bool(self.text) + sum(c.parts() for c in self.cards) + len(rows) + len(self.buttons)
        texts = [text for c in self.cards for s in c.sections for text in s]
        room = MAX_TEXT - len(self.text)
        longest = next((n for n in (ALL, 1500, 1000, 600, 300, 200, 140, 100, 60)
                        if sum(len(_cut(text, n)) + 1 for text in texts) <= room), 30)
        view = discord.ui.LayoutView(timeout=None)
        if self.text:
            view.add_item(discord.ui.TextDisplay(_open_links(self.text)))
        for item in [*rows, *(c.draw(parts <= MAX_PARTS, longest) for c in self.cards)]:
            view.add_item(item)
        return view

    def words(self) -> str:
        """The same as a plain message, for when Discord won't take the cards."""
        return "\n".join(filter(None, [self.text, *(text for c in self.cards for s in c.sections for text in s)]))

    def notice(self) -> str:
        """The same without links or formatting, for a phone's notification."""
        text = re.sub(r"(?m)^(#+|-#) ", "", re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", self.words()))
        text = re.sub(r"\*\*|(?<!\\)`|(?<!\w)_(?=\()|(?<=\))_(?!\w)", "", text)
        return re.sub(r"\\([^\w\s])", r"\1", text)

    def after(self, used: dict[str, str]) -> Post:
        """Once some buttons have been used: {custom_id: what it undid, if anything}. A card that was undone only
        says so. "Same" and "Did" for one exercise go together."""
        done = {_exercise_key(cid) for cid in used} - {None}
        for i, card in enumerate(self.cards):
            for b in card.buttons:
                if note := used.get(_id(b)):
                    self.cards[i] = Card(GRAY, [[f"## {note}"]])
        for owner in (self, *self.cards):
            owner.buttons = [b for b in owner.buttons if _id(b) is None or (_id(b) not in used and _exercise_key(_id(b)) not in done)]
        return self

    def weighed(self, weight: str) -> Post:
        """The check-in or /today, once its question about weight has been answered."""
        for card in self.cards:
            card.sections = [[text.replace(fitness.WEIGH_IN_LINE, f"⚖️ {weight}").replace(NOT_WEIGHED, f"⚖️ {weight}")
                              for text in s] for s in card.sections]
        return self


def read(message: discord.Message) -> Post:
    """A message the bot sent, as the Post it was sent from."""
    if not message.flags.components_v2:              # no cards, or the kind the bot sent until December 22, 2026
        post = Post(message.content, [
            Card(e.color.value if e.color else GRAY, [[f"## {e.title}" if e.title else "", e.description or "",
                                                       *(f"**{f.name}**\n{f.value}" for f in e.fields)]])
            for e in message.embeds if e.type == "rich"])
        for row in message.components:
            for b in row.children:                   # they were all in one place, below both cards
                owner = post if not post.cards else post.cards[0 if (b.custom_id or "").startswith("coach:undo:s") else -1]
                owner.buttons.append(_again(b))
        return post
    post, kind = Post(), discord.ComponentType
    for item in message.components:
        if item.type is kind.text_display:
            post.text = item.content
        elif item.type is kind.action_row:
            post.buttons += [_again(b) for b in item.children]
        elif item.type is kind.container:
            card = Card(item.accent_colour.value if item.accent_colour else GRAY, [])
            card.sections = [[]]
            for part in item.children:
                if part.type is kind.text_display:
                    card.sections[-1].append(part.content)
                elif part.type is kind.separator:
                    card.sections.append([])
                elif part.type is kind.media_gallery:
                    card.picture = part.items[0].media.url
                elif part.type is kind.action_row:
                    card.buttons += [_again(b) for b in part.children]
            post.cards.append(Card(card.color, card.sections, card.buttons, card.picture))
    return post


def _cut(text: str, longest: int) -> str:
    """Headings are never cut. Of several lines, whole ones go."""
    if len(text) <= longest or text.startswith("#"):
        return text
    text = text[:longest - 1]
    return (text.rsplit("\n", 1)[0] if "\n" in text else text.rstrip()) + "…"


def _escape(text: str) -> str:
    return discord.utils.escape_markdown(text)


def _open_links(text: str) -> str:
    """Cards never unfurl links, so they don't need the <> that stops it."""
    return re.sub(r"\]\(<([^>\s]+)>\)", r"](\1)", text)


def _title_link(title: str, url: str) -> str:
    """Discord shows the raw code of a link with an emoji in it, so those stay between links."""
    title = _escape(title.translate(str.maketrans("[]", "()")))
    word = r"[\w\x21-\x7e‘’“”–—…•€£]+"
    return re.sub(rf"{word}(?:\s+{word})*", lambda m: f"[{m[0]}]({url})", title)


def _symbol(symbol: str) -> str:
    """Some have a note after them: "ANTHROPIC (PRIVATE, NO TICKER)"."""
    return symbol if len(symbol) <= 20 else (symbol.split(" (")[0] or symbol)[:20]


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
    """For a menu under a plain message."""
    view = discord.ui.View(timeout=None)
    for b in buttons:
        if b is not None:
            view.add_item(b)
    return view if view.children else None


def _rows(buttons: list) -> list[discord.ui.ActionRow]:
    buttons = [b for b in buttons if b is not None]
    return [discord.ui.ActionRow(*buttons[i:i + 5]) for i in range(0, len(buttons), 5)]


def _id(b) -> str | None:
    """None for a link."""
    return getattr(b, "custom_id", None)


def _again(b: discord.Button) -> ActionButton | discord.ui.Button:
    if b.url:
        return discord.ui.Button(label=b.label, url=b.url)
    return ActionButton(discord.ui.Button(label=b.label, custom_id=b.custom_id, style=b.style))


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


def names_of(db: DB, kind: str, ids: list[int]) -> str:
    """What an undo is about to remove."""
    rows = [db.one(f"SELECT * FROM {'sets' if kind == 's' else 'meals'} WHERE id = ?", (i,)) for i in ids]
    if kind == "f":
        names = [_upper_first(r["name"]) for r in rows]
    else:
        names = [f"{fitness.pretty_name(fitness.short_name(name))} {fitness.fmt_sets([dict(r) for r in rows if r['exercise'] == name])}"
                 for name in dict.fromkeys(r["exercise"] for r in rows)]
    return _cut(", ".join(names), 300)


# ------------------------------------------------------------ pieces
def bar(value: float, goal: float, full: str = "🟦", width: int = 10) -> str:
    """Only full once the goal is reached."""
    filled = width if value >= goal else max(0, min(width - 1, round(width * value / goal)))
    return full * filled + "⬛" * (width - filled)


def day_name(split: str) -> str:
    return ("Leg" if split.lower() == "legs" else split.capitalize()) + " day"


def _upper_first(text: str) -> str:
    return text[:1].upper() + text[1:]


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


def lift_text(x: dict) -> str:
    """What to lift, from fitness.plan_lifts."""
    why = f"{x['step']} from last time ({x['last']})" if x["step"] else f"{_upper_first(x['tip'])} (last time {x['last']})"
    return f"`{x['goal']}` **{x['name']}**\n-# {why}"


def _plan_section(db: DB, plan: dict, rep_target: int | None) -> list[str]:
    """How far through the day it is, and what's next."""
    done, total = len(plan["done"]), len(plan["done"]) + len(plan["left"])
    if not plan["left"]:
        return [f"### All {total} done"]
    return [f"### Next up\n-# {done} of {total} done", lift_text(fitness.plan_lifts(db, plan, rep_target)[0])]


def next_card(db: DB, day: str, plan: dict, rep_target: int | None) -> Card:
    """The start of a workout. After that, each logged exercise's card says what's next."""
    return Card(BLUE, [[f"## {day_name(plan['split'])}"], _plan_section(db, plan, rep_target),
                       ["-# Tap once you've done them, or type your sets."]],
                exercise_buttons(db, plan["left"][0], rep_target) + [button("What's left", "left", day)])


def workout_card(db: DB, day: str, set_ids: list[int], rep_target: int | None, now: datetime) -> Card:
    stats = [fitness.exercise_day(db, day, n, rep_target) for n in fitness.exercises_of(db, set_ids)]
    if len(stats) == 1:
        s, facts = stats[0], dict(stats[0]["facts"])
        tip = facts.pop("Next time", None)
        top = [f"## {'🏆 New record: ' if s['record'] else ''}{fitness.pretty_name(s['exercise'])}", f"`{fitness.fmt_sets(s['sets'])}`",
               " · ".join(f"{name} **{value}**" for name, value in facts.items()), f"Next time: **{tip}**" if tip else ""]
    else:
        top = [f"## {len(stats)} exercises logged"] + [
            f"`{fitness.fmt_sets(s['sets'])}` **{fitness.pretty_name(s['exercise'])}**{' 🏆' if s['record'] else ''}" for s in stats]
    plan = fitness.day_plan(db, day)
    # buttons log to today, so an earlier day's card only gets Undo
    left = plan["left"] if plan and day == now.date().isoformat() else []
    return Card(GREEN if any(s["record"] for s in stats) else BLUE,
                [top, _plan_section(db, plan, rep_target) if plan else []],
                [*exercise_buttons(db, left[0] if left else None, rep_target),
                 button("What's left", "left", day) if len(left) > 1 else None,
                 undo_button("s", set_ids, now)])


def left_card(db: DB, day: str, plan: dict | None, rep_target: int | None) -> Card:
    if not plan or not plan["left"]:
        return Card(GREEN, [["## That's everything you usually do"]])
    buttons = [button(f"{fitness.pretty_name(fitness.short_name(s['exercise']))}: {fitness.fmt_sets(s['sets'])}", "same", str(s["set_id"]))
               for s in plan["left"][:MAX_BUTTONS - 1]]
    if len(plan["left"]) > 1:
        buttons.append(button(f"All {len(plan['left'])}, same as last time", "rest", day))
    return Card(BLUE, [[f"## Left on {day_name(plan['split']).lower()}"], [lift_text(x) for x in fitness.plan_lifts(db, plan, rep_target)],
                       ["-# The buttons log last time's sets, not the weights above. If you did something else, type it."]], buttons)


def checkin_card(split: str | None, plan: dict | None, lifts: list[dict], weighed_in: bool) -> Card:
    """plan is the last workout of the split that's up next, if there is one."""
    title = "## Good morning!" + (f" {day_name(split)}" if split else "")
    if lifts:
        title += f"\n-# Last one was {date.fromisoformat(plan['last_day']):%A, %b %-d}. Try these today:"
        middle = [lift_text(x) for x in lifts]
    elif plan:
        middle = ["You've already done everything you usually do."]
    else:
        middle = ["Log what you do and I'll track it from here."]
    return Card(BLUE, [[title], middle, [] if weighed_in else [fitness.WEIGH_IN_LINE]],
                [button("Start workout", "start", "today", primary=True) if lifts else None, None if weighed_in else weigh_button()])


# ------------------------------------------------------------ weight
NOT_WEIGHED = "⚖️ No weigh-in yet today"


def weigh_button(label: str = "Log weight") -> ActionButton | None:
    return button(label, "weigh", "today")


def weight_card(db: DB, today: date, defaults: dict) -> Card:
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
    return Card(BLUE, [[f"## ⚖️ {weight:g} {unit}", "\n".join(lines)]], [weigh_button("Change it")])


def is_weight_card(card: Card) -> bool:
    return any(text.startswith("## ⚖️") for s in card.sections for text in s)


# ------------------------------------------------------------ food
def food_buttons(db: DB, now: datetime, n: int = 3) -> list:
    """The usual foods not had yet today, and a menu for the rest."""
    foods = nutrition.usual_foods(db, now)
    top = [f for f in foods if not f["today"]][:n]

    def short(f: dict) -> str:
        return f["label"].split(" with ")[0]
    names = [short(f).lower() for f in foods]

    def label(f: dict) -> str:  # a shake with water isn't the one with milk, even if that one's only in the menu
        return _upper_first(short(f) if names.count(short(f).lower()) == 1 else f"{f['label']}, {f['calories']:,} cal")
    return [button(label(f), f["kind"], f["name"]) for f in top] + [
        button("More", "more", "today") if len(foods) > len(top) else None]


def food_card(db: DB, day: str, now: datetime, defaults: dict, meal_ids: list[int] = ()) -> Card:
    today = now.date().isoformat()
    s = nutrition.day_summary(db, day, defaults)
    calories, protein, left, short = s["totals"]["calories"], s["totals"]["protein"], s["calories_remaining"], s["protein_remaining"]
    added = [f"`{round(e['calories']):,} cal · {round(e['protein'])} g protein` {_upper_first(e['name'])}" + (" (looked up)" if e["source"] == "web" else "")
             for e in s["entries"] if e["id"] in set(meal_ids)]
    title = "## Today so far" if day == today else f"## {date.fromisoformat(day):%A, %b %-d}"
    totals = [(f"### {-left:,} cal over" if left < 0 else f"### {left:,} cal left")
              + f"\n{bar(calories, s['calorie_goal'])}\n-# {calories:,} of {s['calorie_goal']:,}" if s["calorie_goal"] else f"### {calories:,} cal",
              (f"### {short} g protein left" if short > 0 else "### Protein goal reached")
              + f"\n{bar(protein, s['protein_goal'], '🟩')}\n-# {protein:,} of {s['protein_goal']} g" if s["protein_goal"] else f"### {protein:,} g protein"]
    # saved meals are logged for today, so don't offer them under another day's card
    return Card(GREEN if s["protein_goal"] and short <= 0 else BLUE,
                [[title, *totals], ["### Just added", *added] if added else []],
                (food_buttons(db, now) if day == today else []) + ([undo_button("f", list(meal_ids), now)] if meal_ids else []))


# ------------------------------------------------------------ videos, brief, weekly report
def _heading(stance: str) -> str:
    return f"### {market.STANCE_EMOJI[stance]} {stance.capitalize()}"


def video_card(video: dict, analysis: dict | None, note: str = market.NO_SUMMARY, picture: str = "") -> Card:
    """The big thumbnail, then every stock with its reason under bullish, bearish or mixed. note is what to say
    when there's no summary."""
    analysis = analysis or {}
    mood = (analysis.get("overall_stance") or "").lower() if analysis.get("is_market_content") else ""
    head = f"## {_title_link(video['title'][:200], video['url'])}\n-# {_escape(video['channel'][:100])}" + (f" · Mood: {mood}" if mood else "")
    return Card(STANCE_COLOR.get(mood, GRAY), [
        [head, (analysis.get("one_liner") or analysis.get("summary") or note)[:600]],
        *([_heading(stance), *(f"`{_symbol(t['symbol'])}` {t['why']}".strip() for t in stocks)]
          for stance, stocks in market.by_stance(analysis).items()),
    ], [button("Full summary", "full", video["video_id"]) if analysis else None, discord.ui.Button(label="Watch", url=video["url"])], picture)


def full_summary_card(video: dict, analysis: dict) -> Card:
    """Behind the video card's button: what isn't on it already."""
    mood = (analysis.get("overall_stance") or "").lower() if analysis.get("is_market_content") else ""
    points = "\n".join(f"- {p}" for p in analysis.get("key_points") or [])
    return Card(STANCE_COLOR.get(mood, GRAY), [
        [f"## Full summary\n-# {_escape(video['channel'])} · {_escape(video['title'])}", analysis.get("summary") or analysis.get("one_liner") or ""],
        ["### Main points", points] if points else []])


def brief_card(brief: dict | str, day: datetime) -> Card:
    """brief is what market.build_brief returns."""
    title = f"## Market brief\n-# {day:%A, %b %-d}"
    if isinstance(brief, str):
        return Card(GRAY, [[title, brief]])
    creators = list(dict.fromkeys(v["channel"] for v in brief["videos"]))
    n = len(brief["videos"])

    def row(t: dict) -> str:
        return f"`{_symbol(t['symbol'])}` {t['reason']}" + (f" _({len(t['creators'])} creators)_" if len(t["creators"]) > 1 else "")
    groups = {stance: [row(t) for t in brief["tickers"] if t["stance"] == stance] for stance in ("bullish", "bearish", "mixed", "neutral")}
    return Card(STANCE_COLOR[brief["mood"]], [
        [f"{title} · Mood: {brief['mood']}", brief["headline"]],
        [f"**{p['lead'].rstrip('.:')}**\n{p['text']}" for p in brief["points"]],
        *([_heading(stance), *rows] for stance, rows in groups.items() if rows),
        ["### Coming up", *(f"`{e['when']}` {e['what']}" for e in brief["coming_up"])] if brief["coming_up"] else [],
        [f"-# From {n} video{'s' * (n != 1)} by {_escape(', '.join(creators))}. Not financial advice."],
    ], [button("Who said what", "who", brief["date"])])


def who_said_what_card(text: str, day: date) -> Card:
    """Behind the brief's button: what isn't on the card already, out of the text from market.brief_text."""
    parts = dict(p.strip().split("\n", 1) for p in _open_links(text).split("\n\n") if p.startswith("**") and "\n" in p)
    said = re.findall(r"(?m)^\S+ \*\*(.+?)\*\* .*_\((.+)\)_$", parts.get("**Why, stock by stock**", ""))
    disagree, videos = parts.get("**Where they disagree**"), parts.get("**Videos**")
    return Card(GRAY, [[f"## Who said what\n-# {day:%A, %b %-d}", "\n".join(f"`{_symbol(symbol)}` {names}" for symbol, names in said)],
                       ["### Where they disagree", disagree] if disagree else [], ["### Videos", videos] if videos else []])


def full_brief_card(text: str, day: date) -> Card:
    """For the button on briefs from before December 22, 2026, which didn't have the reasons on the card."""
    parts = [p.strip() for p in _open_links(text).split("\n\n")]
    return Card(GRAY, [[f"## Full brief\n-# {day:%A, %b %-d}"], *([[p] for p in parts] if len(parts) <= 10 else [parts])])


def weekly_card(w: dict) -> Card:
    """w is weekly.facts."""
    def lift(x: dict) -> str:
        change = f"{'🟢' if x['change'] > 0 else '🔴'} `{x['change']:+d}%`" if x["change"] else "⚪"
        return (f"{change} **{x['name']}**\n-# " + (f"{x['first']:,} to {x['now']:,} {w['unit']}" if x["change"] else f"Still {x['now']:,} {w['unit']}")
                + f" since {x['since']:%b %-d}")
    return Card(BLUE, [
        [f"## Your week\n-# {w['dates']}"],
        [f"`{big}` **{label}**" + (f"\n-# {_upper_first(', '.join(small))}" if small else "") for label, big, small in w["numbers"]],
        w["notes"],
        ["### Main lifts\n-# Estimated one-rep max, not the weight on the bar", *map(lift, w["lifts"])] if w["lifts"] else [],
        ["### Sets by muscle", " · ".join(f"{_upper_first(k)} **{v}**" for k, v in w["sets"].items())] if w["sets"] else [],
    ])

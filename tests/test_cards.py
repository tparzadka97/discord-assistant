"""Cards, and what their buttons do."""
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import discord
import pytest
from discord.http import handle_message_parameters

from bot import cards, fitness, main, nutrition, weekly
from bot.agent import Reply
from bot.config import load_config
from bot.db import DB
from bot.main import AssistantBot

TODAY = "2026-12-21"


def log(db, day, name, sets, split="pull", at=None):
    res = fitness.log_workout(db, day, at or f"{day}T18:00:00-05:00", [
        {"name": name, "muscle_group": "back", "sets": [{"reps": r, "weight": w} for w, r in sets]}], split)
    return [s["id"] for s in res["sets_logged"]]


@pytest.fixture
def bot(monkeypatch):
    monkeypatch.setattr(main, "DB", lambda path: DB(":memory:"))
    b = AssistantBot(load_config())
    b.cfg.owner_id = 7
    b.now = lambda: datetime(2026, 12, 21, 18, 30, tzinfo=b.cfg.tz)
    for i, name in enumerate(("lat pulldown", "cable row", "rear delt machine")):
        log(b.db, "2026-12-16", name, [(100 + i, 12), (100 + i, 10)])
    return b


def sent_message(view, message_id=1):
    """The message Discord hands back for a layout the bot sent."""
    return SimpleNamespace(id=message_id, content="", embeds=[], attachments=[], flags=SimpleNamespace(components_v2=True),
                           components=[discord.components._component_factory(c) for c in view.to_components()])


def old_message(embeds=(), buttons=(), content="", message_id=1):
    """One from before cards were layouts, with all its buttons in one place."""
    view = cards.view_of(list(buttons))
    return SimpleNamespace(id=message_id, content=content, embeds=list(embeds), attachments=[], flags=SimpleNamespace(components_v2=False),
                           components=[discord.components._component_factory(c) for c in view.to_components()] if view else [])


def buttons_of(view):
    return [c for c in view.walk_children() if isinstance(getattr(c, "item", c), discord.ui.Button)]


def labels(view):
    return [getattr(b, "item", b).label for b in buttons_of(view)]


def texts(view):
    return [c.content for c in view.walk_children() if isinstance(c, discord.ui.TextDisplay)]


def shown(view):
    return "\n".join(texts(view))


def view_of(*made):
    return cards.Post(cards=list(made)).layout()


class Tap:
    """An interaction on a message, recording what the bot does with it."""
    def __init__(self, bot, message=None, user=7):
        self.sent, self.edits, self.private, self.modals = [], [], [], []
        self.bot, self.user, self.channel_id = bot, SimpleNamespace(id=user), 5
        self.message = sent_message(message) if isinstance(message, discord.ui.LayoutView) else message or old_message()

        async def send(content=None, view=None): self.sent.append(view if view else content)
        async def edit(content="?", view=None, **kw):
            assert view is None or not isinstance(view, discord.ui.LayoutView) or (content, kw) == (None, {"embeds": [], "attachments": []})
            self.edits.append(view if view else content)
        async def private(text=None, view=None, ephemeral=False): self.private.append(view if view else text)
        async def defer(): pass
        async def modal(m): self.modals.append(m)
        self.channel = SimpleNamespace(send=send)
        self.response = SimpleNamespace(send_message=private, defer=defer, send_modal=modal)
        self.followup = SimpleNamespace(send=private)
        self.edit_original_response = edit

    async def __call__(self, label, nth=0):
        """Tap the button that says this."""
        kids = [k for c in self.message.components for r in [c, *getattr(c, "children", [])] for k in getattr(r, "children", [])]
        b = [k for k in kids if getattr(k, "label", None) == label][nth]
        await self.bot.on_button(self, b.custom_id, b.label)


def sets_on(db, day=TODAY):
    return [(r["exercise"], r["weight"], r["reps"]) for r in db.q(
        "SELECT exercise, weight, reps FROM sets s JOIN workouts w ON w.id = s.workout_id WHERE date = ? ORDER BY s.id", (day,))]


# ------------------------------------------------------------ the messages themselves
def test_a_message_reads_back_as_it_was_sent(bot):
    ids = log(bot.db, TODAY, "lat pulldown", [(110, 12), (110, 10)])
    sent = cards.Post("Nice.", [cards.workout_card(bot.db, TODAY, ids, None, bot.now()), cards.food_card(bot.db, TODAY, bot.now(), bot.cfg.defaults),
                                cards.video_card({"video_id": "abcdefghijk", "title": "t", "url": "https://youtu.be/x", "channel": "c"}, None, picture="https://i.ytimg.com/a.jpg")])
    again = cards.read(sent_message(sent.layout()))
    assert again.text == "Nice." and [(c.color, c.sections, c.picture) for c in again.cards] == [(c.color, c.sections, c.picture) for c in sent.cards]
    assert again.layout().to_components() == sent.layout().to_components()


@pytest.mark.parametrize("n,size,text", [(3, 20, ""), (30, 40, "x" * 1990), (50, 300, "hello"), (12, 900, "x" * 1990)])
def test_any_message_fits_discords_limits(n, size, text):
    card = cards.Card(cards.BLUE, [["## Title", *(f"`{i}` " + "w" * size for i in range(n))], ["one", ""], []],
                      [cards.button(str(i), "meal", str(i)) for i in range(30)])
    view = cards.Post(text, [card, cards.Card(cards.RED, [["## Other"]])]).layout()
    assert view.content_length() <= 4000 and view.total_children_count <= 40
    assert all(f"`{i}` w" in shown(view) for i in range(n)) and "## Title" in shown(view) and "## Other" in shown(view)
    assert all(len(r.children) <= 5 for r in view.walk_children() if isinstance(r, discord.ui.ActionRow))


def test_long_lists_lose_whole_lines():
    assert cards._cut("one line\nanother line", 15) == "one line…" and cards._cut("a single line", 9) == "a single…"
    assert cards._cut("## " + "h" * 50, 10) == "## " + "h" * 50


def test_ids_and_bar():
    assert cards.pack_ids([6, 4, 5, 9]) == "4-6,9" and cards.unpack_ids("4-6,9") == [4, 5, 6, 9]
    assert cards.bar(2799, 2800).count("🟦") == cards.bar(2500, 2800).count("🟦") == 9 and cards.bar(2800, 2800).count("🟦") == 10
    assert cards.bar(5000, 2800).count("🟦") == 10 and cards.bar(0, 2800) == "⬛" * 10
    assert cards.button("x", "meal", "n" * 100) is None


# ------------------------------------------------------------ workouts and food
def test_workout_card(bot):
    ids = log(bot.db, TODAY, "lat pulldown", [(110, 12), (110, 10)])
    card = cards.workout_card(bot.db, TODAY, ids, None, bot.now())
    assert card.color == cards.GREEN
    done, following = card.sections
    assert done[:3] == ["## 🏆 New record: Lat pulldown", "`110 × 12, 10`", "Heaviest **110 lb** · Was **100 lb**"]
    assert done[3].startswith("Next time: **") and following[0] == "### Next up\n-# 1 of 3 done"
    assert following[1].startswith("`101 lb` **Cable row**\n-# ") and following[1].endswith("(last time 101 × 12, 10)")
    assert labels(view_of(card)) == ["Same: 101 × 12, 10", "Did 101 × 11, 11", "What's left", "Undo"]


def test_several_exercises_on_one_card(bot):
    ids = log(bot.db, TODAY, "lat pulldown", [(110, 12)]) + log(bot.db, TODAY, "cable row", [(90, 12)]) + log(bot.db, TODAY, "rear delt machine", [(90, 8)])
    card = cards.workout_card(bot.db, TODAY, ids, None, bot.now())
    assert card.sections == [["## 3 exercises logged", "`110 × 12` **Lat pulldown** 🏆", "`90 × 12` **Cable row**", "`90 × 8` **Rear delt machine**"], ["### All 3 done"]]
    assert labels(view_of(card)) == ["Undo"]


def test_past_day_only_gets_undo(bot):
    ids = log(bot.db, "2026-12-20", "lat pulldown", [(100, 12)])
    assert labels(view_of(cards.workout_card(bot.db, "2026-12-20", ids, None, bot.now()))) == ["Undo"]


async def test_same_logs_last_sets_once(bot):
    ids = log(bot.db, TODAY, "lat pulldown", [(100, 12)])
    view = view_of(cards.workout_card(bot.db, TODAY, ids, None, bot.now()))
    tap = Tap(bot, view)
    await tap("Same: 101 × 12, 10")
    await tap("Same: 101 × 12, 10")  # double tap
    assert sets_on(bot.db)[1:] == [("cable row", 101, 12), ("cable row", 101, 10)]
    assert labels(tap.edits[0]) == ["What's left", "Undo"] and "## Lat pulldown" in shown(tap.edits[0])
    assert "## Cable row" in texts(tap.sent[0]) and "**Rear delt machine**" in shown(tap.sent[0])
    assert "cable row" in bot.db.q("SELECT content FROM chat_history ORDER BY id")[-1]["content"].lower()

    again = Tap(bot, sent_message(view, message_id=2))  # the same button on another message
    await again("Same: 101 × 12, 10")
    assert len(sets_on(bot.db)) == 3 and "already logged" in again.private[0]


async def test_whats_left_then_all(bot):
    log(bot.db, TODAY, "lat pulldown", [(100, 12)])
    tap = Tap(bot)
    await bot.on_button(tap, f"coach:left:{TODAY}", "What's left")
    left = tap.private[0]
    assert "## Left on pull day" in texts(left) and "**Cable row**" in shown(left) and "**Rear delt machine**" in shown(left)
    tap = Tap(bot, left)
    await tap("All 2, same as last time")
    assert [s[0] for s in sets_on(bot.db)] == ["lat pulldown"] + ["cable row"] * 2 + ["rear delt machine"] * 2


async def test_undo(bot):
    ids = log(bot.db, TODAY, "lat pulldown", [(100, 12), (100, 10)])
    tap = Tap(bot, cards.Post("Nice.", [cards.workout_card(bot.db, TODAY, ids, None, bot.now())]).layout())
    await tap("Undo")
    assert sets_on(bot.db) == [] and texts(tap.edits[0]) == ["Nice.", "## Removed 2 sets\n-# Lat pulldown 100 × 12, 10"] and labels(tap.edits[0]) == []
    assert tap.sent == []


async def test_old_undo_leaves_newer_sets_alone(bot):
    ids = log(bot.db, TODAY, "lat pulldown", [(100, 12)])
    view = view_of(cards.workout_card(bot.db, TODAY, ids, None, bot.now()))
    fitness.delete_sets(bot.db, ids)  # deleted by message, so the card still has its button
    later = (bot.now() + timedelta(minutes=5)).isoformat()
    assert log(bot.db, TODAY, "cable row", [(100, 12)], at=later) == ids  # the id is reused
    tap = Tap(bot, view)
    await tap("Undo")
    assert len(sets_on(bot.db)) == 1 and "already removed" in tap.private[0]
    assert "## Lat pulldown" in shown(tap.edits[0]) and "Undo" not in labels(tap.edits[0])


async def test_meal_button_and_undo(bot):
    nutrition.save_meal(bot.db, "protein bar", [{"name": "protein bar", "calories": 200, "protein": 20}])
    view = view_of(cards.food_card(bot.db, TODAY, bot.now(), bot.cfg.defaults))
    assert labels(view) == ["Protein bar"]
    tap = Tap(bot, view)
    await tap("Protein bar")
    assert nutrition.day_totals(bot.db, TODAY)["calories"] == 200 and labels(tap.edits[0]) == []
    logged = tap.sent[0]
    assert labels(logged) == ["More", "Undo"]  # it's been had today
    assert texts(logged)[0] == "## Today so far" and texts(logged)[-2:] == ["### Just added", "`200 cal · 20 g protein` Protein bar"]
    tap = Tap(bot, sent_message(logged, message_id=2))
    await tap("Undo")
    assert nutrition.day_totals(bot.db, TODAY)["entries"] == 0 and texts(tap.edits[0]) == ["## Removed 1 food item\n-# Protein bar"]


def test_food_card_totals(bot):
    card = lambda **goals: cards.food_card(bot.db, TODAY, bot.now(), {**bot.cfg.defaults, **goals})  # noqa: E731
    ids = nutrition.log_food(bot.db, TODAY, "t", [{"name": "feast", "calories": 1900, "protein": 150}])["logged_entry_ids"]
    under = card(calorie_goal=2000, protein_goal=180)
    assert under.color == cards.BLUE and under.sections == [["## Today so far",
        "### 100 cal left\n" + "🟦" * 9 + "⬛\n-# 1,900 of 2,000", "### 30 g protein left\n" + "🟩" * 8 + "⬛⬛\n-# 150 of 180 g"]]
    over = card(calorie_goal=1500, protein_goal=150)
    assert over.color == cards.GREEN and over.sections[0][1].startswith("### 400 cal over\n") and over.sections[0][2].startswith("### Protein goal reached\n")
    assert card(calorie_goal=None, protein_goal=None).sections == [["## Today so far", "### 1,900 cal", "### 150 g protein"]]
    earlier = cards.food_card(bot.db, TODAY, bot.now() + timedelta(days=1), bot.cfg.defaults, ids)
    assert earlier.sections[0][0].startswith("## Monday, Dec 21") and labels(view_of(earlier)) == ["Undo"]


async def test_two_days_in_one_message(bot):
    """Each day gets its own card, with its own undo."""
    sets = log(bot.db, "2026-12-20", "leg press", [(300, 10)]) + log(bot.db, TODAY, "lat pulldown", [(100, 12)])
    meals = [i for day, name in (("2026-12-20", "pizza"), (TODAY, "eggs"))
             for i in nutrition.log_food(bot.db, day, f"{TODAY}T18:00:00-05:00", [{"name": name, "calories": 500}])["logged_entry_ids"]]
    view = bot._post_for(Reply(set_ids=sets, food_day=TODAY, meal_ids=meals), 5).layout()
    assert [line for line in shown(view).split("\n") if line.startswith("## ")] == ["## Leg press", "## Lat pulldown", "## Sunday, Dec 20", "## Today so far"]
    assert all(food in shown(view) for food in ("Pizza", "Eggs")) and labels(view).count("Undo") == 4
    tap = Tap(bot, view)
    await tap("Undo", 2)
    assert "Removed 1 food item\n-# Pizza" in shown(tap.edits[0]) and "Eggs" in shown(tap.edits[0]) and len(sets_on(bot.db)) == 1


@pytest.mark.parametrize("first,second", [(0, 1), (1, 0)])
async def test_undo_with_both_cards(bot, first, second):
    """A workout and food in one message: undoing one leaves the other, with its buttons."""
    ids = log(bot.db, TODAY, "lat pulldown", [(100, 12)])
    meals = nutrition.log_food(bot.db, TODAY, f"{TODAY}T18:00:00-05:00", [{"name": "taco", "calories": 500}])["logged_entry_ids"]
    post = bot._post_for(Reply(set_ids=ids, food_day=TODAY, meal_ids=meals), 5)
    assert "`500 cal · 0 g protein` Taco" in post.words() and labels(post.layout()).count("Undo") == 2
    gone = ["## Removed 1 set\n-# Lat pulldown 100 × 12", "## Removed 1 food item\n-# Taco"]
    tap = Tap(bot, post.layout())
    await tap("Undo", first)
    edited = shown(tap.edits[0])
    assert gone[first] in edited and gone[second] not in edited and ("Taco" if first == 0 else "## Lat pulldown") in edited
    assert labels(tap.edits[0]).count("Undo") == 1 and ("What's left" in labels(tap.edits[0])) == (first == 1)
    await tap("Undo", second)                    # tapped before Discord showed the first change
    assert texts(tap.edits[1]) == gone and labels(tap.edits[1]) == []


async def test_cards_from_before_still_work(bot):
    ids = log(bot.db, TODAY, "lat pulldown", [(100, 12)])
    meals = nutrition.log_food(bot.db, TODAY, f"{TODAY}T18:00:00-05:00", [{"name": "taco", "calories": 500}])["logged_entry_ids"]
    embeds = [discord.Embed(title="Lat pulldown", description="100 × 12", color=cards.BLUE).add_field(name="Best", value="140 lb"),
              discord.Embed(title="Today so far", description="500 of 2,800")]
    buttons = [cards.button("What's left", "left", TODAY), cards.undo_button("s", ids, bot.now()), cards.undo_button("f", meals, bot.now())]
    tap = Tap(bot, old_message(embeds, buttons, content="Logged both."))
    await tap("Undo")
    assert sets_on(bot.db) == [] and texts(tap.edits[0]) == ["Logged both.", "## Removed 1 set\n-# Lat pulldown 100 × 12", "## Today so far", "500 of 2,800"]
    await tap("Undo", 1)
    assert texts(tap.edits[1]) == ["Logged both.", "## Removed 1 set\n-# Lat pulldown 100 × 12", "## Removed 1 food item\n-# Taco"] and labels(tap.edits[1]) == []


async def test_only_the_owner_can_tap(bot):
    ids = log(bot.db, TODAY, "lat pulldown", [(100, 12)])
    tap = Tap(bot, view_of(cards.workout_card(bot.db, TODAY, ids, None, bot.now())), user=8)
    await tap("Undo")
    assert len(sets_on(bot.db)) == 1 and tap.private == ["Not for you."]


async def test_failed_button_can_be_tapped_again(bot, monkeypatch):
    ids = log(bot.db, TODAY, "lat pulldown", [(100, 12)])
    tap = Tap(bot, view_of(cards.workout_card(bot.db, TODAY, ids, None, bot.now())))
    with monkeypatch.context() as m:
        m.setattr(fitness, "repeat_session", lambda *a: 1 / 0)
        await tap("Same: 101 × 12, 10")
    assert "didn't work" in tap.private[0]
    await tap("Same: 101 × 12, 10")
    assert len(sets_on(bot.db)) == 3


async def test_a_tap_is_answered_even_if_the_card_breaks(bot, monkeypatch):
    nutrition.save_meal(bot.db, "protein bar", [{"name": "protein bar", "calories": 200, "protein": 20}])
    tap = Tap(bot, view_of(cards.food_card(bot.db, TODAY, bot.now(), bot.cfg.defaults)))
    monkeypatch.setattr(cards, "food_card", lambda *a: 1 / 0)
    await tap("Protein bar")
    assert texts(tap.sent[0]) == ["Logged protein bar."]


# ------------------------------------------------------------ answers
class Typing:
    async def __aenter__(self): ...
    async def __aexit__(self, *a): ...


async def answer(bot, reply, refuse_cards=False):
    """What the bot sends for a message: [(how, text or view)]"""
    sent = []

    def sender(how):
        async def send(content=None, view=None, **kw):
            assert (content is None) != (view is None)
            if view and refuse_cards:
                raise discord.HTTPException(SimpleNamespace(status=400, reason="Bad Request"), "bad card")
            sent.append((how, view or content))
        return send

    async def handle(*a):
        return reply
    bot.agent.handle = handle
    await bot.handle_message(SimpleNamespace(id=1, content="x", attachments=(), reply=sender("reply"),
                                             channel=SimpleNamespace(id=5, name="workouts", typing=Typing, send=sender("send"))))
    return sent


async def test_an_answer_and_its_card_are_one_message(bot):
    ids = log(bot.db, TODAY, "lat pulldown", [(100, 12)])
    [(how, view)] = await answer(bot, Reply("Nice.", set_ids=ids))
    assert how == "reply" and texts(view)[:2] == ["Nice.", "## Lat pulldown"]


async def test_a_long_answer_gets_its_card_at_the_end(bot):
    ids = log(bot.db, TODAY, "lat pulldown", [(100, 12)])
    (how, first), (then, last) = await answer(bot, Reply("a" * 1500 + "\n" + "b" * 1500, set_ids=ids))
    assert (how, first, then) == ("reply", "a" * 1500, "send") and texts(last)[:2] == ["b" * 1500, "## Lat pulldown"]


async def test_reply_falls_back_to_text(bot):
    """If Discord rejects the card, the answer still arrives."""
    ids = log(bot.db, TODAY, "lat pulldown", [(100, 12)])
    [(how, text)] = await answer(bot, Reply("Nice.", set_ids=ids), refuse_cards=True)
    assert how == "reply" and text.startswith("Nice.\n## Lat pulldown") and text.count("Nice.") == 1 and "100 × 12" in text


async def test_looking_an_exercise_up_offers_it_as_a_button(bot):
    bot.ch["workouts"] = SimpleNamespace(id=5)
    [(_, view)] = await answer(bot, Reply("Last time: 101 × 12, 10.", looked_up=["cable row"]))
    assert texts(view) == ["Last time: 101 × 12, 10."] and labels(view) == ["Same: 101 × 12, 10", "Did 101 × 11, 11"]
    tap = Tap(bot, view)
    await tap("Did 101 × 11, 11")
    assert texts(tap.edits[0]) == ["Last time: 101 × 12, 10."] and labels(tap.edits[0]) == []
    assert "## Cable row" in texts(tap.sent[0])


class Channel:
    """Keeps what's sent to it, with every change to a message. fail: what Discord says to each edit, first to last."""
    def __init__(self, *fail):
        self.fail, self.messages = list(fail), []

    async def send(self, content=None, view=None):
        msg = SimpleNamespace(id=len(self.messages), was=[content or view])

        async def edit(content=None, view=None, **kw):
            if view and self.fail and (status := self.fail.pop(0)):
                raise discord.HTTPException(SimpleNamespace(status=status, reason="x"), "x")
            msg.was.append(content or view)
        msg.edit = edit
        self.messages.append(msg)
        return msg


@pytest.mark.parametrize("fail", [(), (500,), (500, 500, 500), (400,)])
async def test_a_scheduled_card_starts_as_words(bot, monkeypatch, fail):
    """So the phone's notification says something. Whatever goes wrong after that, it's posted once and can be read."""
    async def sleep(seconds): ...
    monkeypatch.setattr(main.asyncio, "sleep", sleep)
    bot.ch["workouts"] = ch = Channel(*fail)
    card = cards.Card(cards.BLUE, [["## Good morning! Leg day\n-# Try these:", "`185 lb` **Hip abduction**\n-# +10 from last time"],
                                   ["[A \\*big\\* video](https://youtu.be/x) _(2 creators)_"]], [cards.weigh_button()])
    msg = await bot.post("workouts", "Hi.", card)
    assert ch.messages == [msg]
    assert msg.was[0] == "Hi.\nGood morning! Leg day\nTry these:\n185 lb Hip abduction\n+10 from last time\nA *big* video (2 creators)"
    if fail == (400,):
        assert msg.was[1:] == [cards.Post("Hi.", [card]).words()]
    elif len(fail) == 3:
        assert len(msg.was) == 1
    else:
        assert texts(msg.was[1])[:2] == ["Hi.", "## Good morning! Leg day\n-# Try these:"] and labels(msg.was[1]) == ["Log weight"]


def test_nothing_the_bot_sends_can_ping(bot):
    assert bot.allowed_mentions.to_dict() == {"parse": []}


# ------------------------------------------------------------ reports
def test_who_said_what():
    text = ("🟡 **Mixed.** Hm.\n\n**A point.** Text.\n\n**Why, stock by stock**\n🟢 **BTC** It's up (a lot). _(Ann, Bob)_\n🔴 **BRK.B** Down. _(Cy)_\n\n"
            "**Where they disagree**\nOn everything.\n\n**Coming up**\nWed: x\n\n**Videos**\n[A](<https://x.com/a>) · Ann\n\n_Not advice._")
    assert cards.who_said_what_card(text, date(2026, 12, 22)).sections == [
        ["## Who said what\n-# Tuesday, Dec 22", "`BTC` Ann, Bob\n`BRK.B` Cy"], ["### Where they disagree", "On everything."],
        ["### Videos", "[A](https://x.com/a) · Ann"]]
    assert cards.who_said_what_card("Nothing today.", date(2026, 12, 22)).sections == [["## Who said what\n-# Tuesday, Dec 22"]]


def test_full_brief_card():
    day = date(2026, 12, 21)
    card = cards.full_brief_card("🟡 **Mixed.** Hm.\n\n**Videos**\n• [A](<https://x.com/a>)\n\n_Not advice._", day)
    assert card.sections == [["## Full brief\n-# Monday, Dec 21"], ["🟡 **Mixed.** Hm."], ["**Videos**\n• [A](https://x.com/a)"], ["_Not advice._"]]
    long = view_of(cards.full_brief_card("a line of text\n" * 400, day))
    assert long.content_length() <= 4000 and shown(long).endswith("a line of text…")
    many = view_of(cards.full_brief_card("\n\n".join(["a paragraph"] * 60), day))
    assert many.total_children_count <= 40 and shown(many).count("a paragraph") == 60


@pytest.mark.parametrize("what", ["lifts", "weights", "food", "nothing"])
def test_weekly_report_with_partial_data(bot, what):
    db, day = DB(":memory:"), bot.now().date()
    if what == "lifts":
        for d, weight in (("2026-12-10", 100), ("2026-12-17", 110)):
            log(db, d, "bench press", [(weight, 10)])
            log(db, d, "cable row", [(210 - weight, 10)])
            log(db, d, "leg press", [(200, 10)])
    elif what == "weights":
        db.run("INSERT INTO weights(date, weight, unit) VALUES('2026-12-20', 170, 'lb')")
    elif what == "food":
        nutrition.log_food(db, "2026-12-20", "t", [{"name": "x", "calories": 900}])
    card = cards.weekly_card(weekly.facts(db, day, bot.cfg.defaults))
    words = cards.Post(cards=[card]).words()
    assert card.sections[0] == ["## Your week\n-# Dec 15 to Dec 21"] and len(card.sections[1]) == 3 and view_of(card).to_components()
    assert ("`170 lb` **Last weigh-in**" in words or "`170 lb` **7-day weight**" in words) == (what == "weights")
    assert ("**10 lb**" not in words) and ("### Sets by muscle" in words) == (what == "lifts")
    if what == "lifts":
        assert card.sections[2] == ["### Main lifts\n-# Estimated one-rep max, not the weight on the bar",
                                    "🟢 `+10%` **Bench press**\n-# 133 to 147 lb since Dec 10", "⚪ **Leg press**\n-# Still 267 lb since Dec 10",
                                    "🔴 `-9%` **Cable row**\n-# 147 to 133 lb since Dec 10"]


@pytest.fixture
def losing(bot):
    """Trying to bulk to 180, but going down."""
    for name, value in (("weight_direction", "bulk"), ("goal_weight", 180), ("calorie_goal", 2400)):
        bot.db.set_setting(name, value)
    for i in range(14):
        nutrition.log_weight(bot.db, (bot.now().date() - timedelta(days=26 - 2 * i)).isoformat(), 173 - i / 4, "lb")
    return bot


async def test_the_sunday_report_is_posted(losing):
    posts = []

    async def post(key, text="", card=None):
        posts.append((key, cards.Post(text, [card]).words()))
    losing.post = post
    nutrition.log_food(losing.db, "2026-12-20", "t", [{"name": "x", "calories": 2300}])
    await losing.job_weekly_report()
    [(key, words)] = posts
    assert key == "assistant" and "⚠️ You're trying to bulk" in words and "Goal 2,400, from 1 fully logged day" in words


def test_weight_card_says_how_far_and_which_way(losing):
    words = cards.Post(cards=[cards.weight_card(losing.db, losing.now().date(), losing.cfg.defaults)]).words()
    assert "lb to your goal of 180" in words and "⚠️ You're trying to bulk" in words


async def test_payloads_serialize(bot):
    """discord.py accepts the cards and buttons, and they're inside Discord's limits."""
    ids = log(bot.db, TODAY, "lat pulldown", [(100, 12), (100, 10)])
    plan = bot._plan(TODAY)
    for card in (cards.workout_card(bot.db, TODAY, ids, None, bot.now()), cards.left_card(bot.db, TODAY, plan, None), cards.next_card(bot.db, TODAY, plan, None),
                 cards.food_card(bot.db, TODAY, bot.now(), bot.cfg.defaults)):
        with handle_message_parameters(content=None, embeds=[], attachments=[], view=view_of(card)) as p:
            assert p.payload["components"][0]["type"] == 17 and p.payload["flags"] & (1 << 15) and not p.payload["content"]
        for b in buttons_of(view_of(card)):
            assert len(b.item.label) <= 80 and len(b.custom_id) <= 100


def test_history_suggests_what_the_checkin_does(bot):
    tip = bot.agent.run_tool("get_exercise_history", {"exercise": "cable row"})["suggested_next"]
    lifts = fitness.plan_lifts(bot.db, fitness.day_plan(bot.db, TODAY, ["pull"]), None)
    assert tip and tip in [x["tip"] for x in lifts if x["name"] == "Cable row"]

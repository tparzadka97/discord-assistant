"""The check-in's buttons, the usual foods, and the evening nudge."""
import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace

import discord
import pytest

from bot import cards, fitness, nutrition
from bot.agent import Reply
from test_cards import TODAY, Tap, bot, labels, log, old_message, sent_message, sets_on, shown, texts, view_of  # noqa: F401  (bot is a fixture)


def eat(db, day, *foods, hour=20):
    return nutrition.log_food(db, day, f"{day}T{hour}:00:00-05:00",
                              [{"name": n, "calories": c, "protein": p} for n, c, p in foods])["logged_entry_ids"]


@pytest.fixture
def posts(bot):
    """What the bot posts on its own: a view if it has cards or buttons, else text."""
    sent = []

    async def send(content=None, view=None):
        msg = SimpleNamespace(text=content, view=view, notice=content)

        async def edit(content=None, view=None, **kw):
            msg.text, msg.view = content, view
        msg.edit = edit
        sent.append(msg)
        return msg
    bot.ch = {key: SimpleNamespace(send=send) for key in ("workouts", "nutrition")}
    return sent


# ------------------------------------------------------------ start workout
@pytest.fixture
def leg_day(bot):
    """Last workout was pull on Dec 16, so legs is next; twice at 175 means it's time for 185."""
    for day in ("2026-12-05", "2026-12-12"):
        log(bot.db, day, "life fitness hip abduction", [(175, 15), (175, 15)], split="legs")
        log(bot.db, day, "leg press", [(180, 10), (180, 8)], split="legs")
    return bot


async def test_start_then_did_then_same(leg_day, posts):
    bot = leg_day
    await bot.job_morning_checkin()
    checkin = posts[0].view
    assert labels(checkin) == ["Start workout", "Log weight"]
    assert texts(checkin) == ["## Good morning! Leg day\n-# Last one was Saturday, Dec 12. Try these today:",
                              "`185 lb` **Hip abduction**\n-# +10 from last time (175 × 15, 15)",
                              "`180 lb` **Leg press**\n-# Stay at 180, aim for 9 reps on every set (last time 180 × 10, 8)", fitness.WEIGH_IN_LINE]

    tap = Tap(bot, checkin)
    await tap("Start workout")
    assert labels(tap.edits[0]) == ["Log weight"] and "**Hip abduction**" in shown(tap.edits[0]) and sets_on(bot.db) == []
    start = tap.sent[0]
    assert texts(start)[:3] == ["## Leg day", "### Next up\n-# 0 of 2 done", "`185 lb` **Hip abduction**\n-# +10 from last time (175 × 15, 15)"]
    assert labels(start) == ["Same: 175 × 15, 15", "Did 185 × 15, 15", "What's left"]

    tap = Tap(bot, sent_message(start, message_id=2))
    await tap("Did 185 × 15, 15")
    assert sets_on(bot.db) == [("life fitness hip abduction", 185, 15)] * 2
    assert bot.db.one("SELECT split FROM workouts WHERE date = ?", (TODAY,))["split"] == "legs"
    assert labels(tap.edits[0]) == ["What's left"]           # "Same" went with it
    assert "New record" in shown(tap.sent[0]) and "**Leg press**" in shown(tap.sent[0])

    tap = Tap(bot, sent_message(tap.sent[0], message_id=3))
    await tap("Same: 180 × 10, 8")
    assert sets_on(bot.db)[2:] == [("leg press", 180, 10), ("leg press", 180, 8)]
    assert texts(tap.sent[0])[-1] == "### All 2 done" and labels(tap.sent[0]) == ["Undo"]


async def test_whats_left_before_anything_is_logged(leg_day):
    tap = Tap(leg_day)
    await leg_day.on_button(tap, f"coach:left:{TODAY}", "What's left")
    assert labels(tap.private[0]) == ["Hip abduction: 175 × 15, 15", "Leg press: 180 × 10, 8", "All 2, same as last time"] and "## Left on leg day" in texts(tap.private[0])


async def test_first_exercise_keeps_the_days_split(leg_day):
    """An exercise last done on another day's split still starts a legs workout."""
    log(leg_day.db, "2026-12-14", "leg press", [(180, 10)], split="push")
    log(leg_day.db, "2026-12-16", "lat pulldown", [(100, 10)], split="pull")
    set_id = fitness.last_session(leg_day.db, "leg press", TODAY)["set_id"]
    leg_day._do_action("same", str(set_id))
    assert leg_day.db.one("SELECT split FROM workouts WHERE date = ?", (TODAY,))["split"] == "legs"


async def test_start_with_no_history(bot, posts):
    await bot.job_morning_checkin()                          # legs is next, and there's no legs day yet
    assert labels(posts[0].view) == ["Log weight"] and texts(posts[0].view)[0] == "## Good morning! Leg day"
    assert bot._do_action("start", "today")[1] is None


async def test_checkin_after_an_early_workout(leg_day, posts):
    for name in ("life fitness hip abduction", "leg press"):
        log(leg_day.db, TODAY, name, [(180, 10)], split="legs")
    await leg_day.job_morning_checkin()
    assert "already done everything" in shown(posts[0].view) and labels(posts[0].view) == ["Log weight"]


def test_plan_lifts(leg_day):
    log(leg_day.db, "2026-12-12", "technogym hip abduction", [(0, 12)], split="legs")
    lifts = fitness.plan_lifts(leg_day.db, leg_day._plan(TODAY), None)
    assert [(x["name"], x["goal"], x["step"]) for x in lifts] == [
        ("Life Fitness hip abduction", "185 lb", "+10"), ("Leg press", "180 lb", ""), ("Technogym hip abduction", "13 reps", "")]
    assert lifts[1]["tip"].startswith("stay at 180") and lifts[1]["last"] == "180 × 10, 8"


def test_suggested_sets_match_the_advice():
    p = fitness.progression
    s = lambda w, *reps: [{"weight": w, "reps": r} for r in reps]  # noqa: E731
    assert p(s(75, 10, 10, 9), 10, False) == ("stay at 75, aim for 10 reps on every set", s(75, 10, 10, 10))
    assert p(s(185, 8, 8), 8, False) == ("try 190 (+5)", s(190, 8, 8))
    assert p(s(0, 11, 10), None, False) == ("add a rep per set", s(0, 12, 11))
    assert p(s(100, 10, 10), None, False)[1] == s(100, 10, 10)
    assert cards.unpack_sets(cards.pack_sets(s(122.5, 15, 12))) == s(122.5, 15, 12)


# ------------------------------------------------------------ weight
async def test_log_weight(leg_day, posts):
    bot = leg_day
    nutrition.log_weight(bot.db, "2026-12-04", 152, "lb")
    await bot.job_morning_checkin()
    tap = Tap(bot, posts[0].view)
    await tap("Log weight")
    assert tap.modals[0].weight.label == "Weight in lb" and tap.modals[0].weight.placeholder == "152"

    await bot.on_weight(tap, "banana")
    await bot.on_weight(tap, "17.1")
    assert not nutrition.weighed_in(bot.db, TODAY) and len(tap.private) == 2

    await bot.on_weight(tap, "152.8 lbs")
    assert bot.db.one("SELECT weight FROM weights WHERE date = ?", (TODAY,))["weight"] == 152.8
    checkin = tap.edits[-1]
    assert texts(checkin)[-1] == "⚖️ 152.8 lb" and "forget" not in shown(checkin) and labels(checkin) == ["Start workout"]
    weight = tap.sent[0]
    assert texts(weight)[0] == "## ⚖️ 152.8 lb" and "+0.8 lb since Dec 4" in shown(weight) and labels(weight) == ["Change it"]

    fix = Tap(bot, sent_message(weight, message_id=2))
    for typed in ("151.8", "151.6"):                         # it can be changed more than once
        await bot.on_weight(fix, typed)
        assert texts(fix.edits[-1])[0] == f"## ⚖️ {typed} lb" and labels(fix.edits[-1]) == ["Change it"] and fix.sent == []

    await bot.job_morning_checkin()                          # nothing to ask once it's done
    assert labels(posts[1].view) == ["Start workout"] and "weigh in" not in shown(posts[1].view)


async def test_a_tap_right_after_weighing_in_keeps_the_weight(leg_day, posts):
    """The second tap comes with the message as it was before the first."""
    await leg_day.job_morning_checkin()
    tap = Tap(leg_day, posts[0].view)
    await leg_day.on_weight(tap, "152.8")
    await tap("Start workout")
    assert texts(tap.edits[-1])[-1] == "⚖️ 152.8 lb" and labels(tap.edits[-1]) == []


async def test_a_short_name_never_stands_for_another_food(eater):
    for day in ("2026-12-17", "2026-12-18", "2026-12-19", "2026-12-20"):
        eat(eater.db, day, ("Protein shake with water (1 scoop)", 120, 24))
    for day in ("2026-11-24", "2026-11-25"):
        eat(eater.db, day, ("Protein shake (1 scoop + 1 cup milk)", 240, 32), ("(2 scoops)", 240, 48))
    names = labels(view_of(cards.food_card(eater.db, TODAY, eater.now(), eater.cfg.defaults)))
    assert names[:2] == ["Protein shake with water, 120 cal", "Protein shake, 240 cal"]
    assert [f["label"] for f in nutrition.usual_foods(eater.db, eater.now()) if f["calories"] == 240] == ["Protein shake", "(2 scoops)"]


async def test_weighing_in_from_a_checkin_sent_before(bot):
    embed = discord.Embed(title="Good morning!", description=f"Try 185\n\n{fitness.WEIGH_IN_LINE}")
    tap = Tap(bot, old_message([embed], [cards.button("Start workout", "start", "today", primary=True), cards.weigh_button()]))
    await bot.on_weight(tap, "152")
    assert texts(tap.edits[0]) == ["## Good morning!", "Try 185\n\n⚖️ 152 lb"] and labels(tap.edits[0]) == ["Start workout"]


async def test_today_command(eater):
    eat(eater.db, TODAY, ("Taco", 510, 26))
    tap = Tap(eater)
    await eater.tree.get_command("today").callback(tap)
    view = tap.private[0]
    assert texts(view)[-1] == cards.NOT_WEIGHED and "510 of" in shown(view) and labels(view)[-1] == "Log weight"
    tap = Tap(eater, view)
    await eater.on_weight(tap, "152")
    assert texts(tap.edits[0])[-1] == "⚖️ 152 lb" and "Log weight" not in labels(tap.edits[0])
    await eater.tree.get_command("today").callback(tap)
    assert texts(tap.private[0])[-1] == "⚖️ 152 lb" and "Log weight" not in labels(tap.private[0])


@pytest.mark.parametrize("text,ok", [("152.5", 152.5), (" 152,5 lb. ", 152.5), ("77 kg", None), ("", None), ("1520", None)])
def test_parse_weight(text, ok):
    if ok:
        assert nutrition.parse_weight(text, "lb", 152) == ok
    else:
        with pytest.raises(ValueError):
            nutrition.parse_weight(text, "lb", 152)


# ------------------------------------------------------------ usual foods
@pytest.fixture
def eater(bot):
    db = bot.db
    nutrition.save_meal(db, "yogurt bowl", [{"name": "Fage", "calories": 85, "protein": 16}, {"name": "Honey", "calories": 64}])
    for day in ("2026-12-10", "2026-12-15"):
        eat(db, day, ("Fage", 85, 16), ("Honey", 64, 0), ("Protein shake (2 scoops)", 240, 48))
    eat(db, "2026-12-16", ("Protein shake (1 scoop)", 120, 24), ("Honey", 64, 0))
    eat(db, "2026-12-18", ("Taco", 500, 20))
    return bot


def test_usual_foods(eater):
    foods = nutrition.usual_foods(eater.db, eater.now())
    # one-off foods and the parts of a saved meal stay out; the shake keeps its latest numbers
    assert [(f["label"], f["calories"]) for f in foods] == [("Protein shake", 120), ("yogurt bowl", 149)]
    eat(eater.db, TODAY, ("Protein shake (1 scoop)", 120, 24))
    assert labels(view_of(cards.food_card(eater.db, TODAY, eater.now(), eater.cfg.defaults))) == ["Yogurt bowl", "More"]


async def test_picked_foods_are_logged_together_once(eater):
    tap = Tap(eater)
    await eater.on_button(tap, "coach:more:today", "More")
    picker = tap.private[0].children[0]
    assert [o.label for o in picker.item.options] == ["Protein shake", "Yogurt bowl"] and picker.item.max_values == 2

    tap = Tap(eater)
    values = [o.value for o in picker.item.options]
    await asyncio.gather(*(eater.on_foods_picked(tap, TODAY, values) for _ in range(2)))
    assert nutrition.day_totals(eater.db, TODAY)["calories"] == 269
    assert len(tap.sent) == 1 and labels(tap.sent[0]) == ["More", "Undo"] and tap.edits == ["Logged Protein shake (1 scoop), yogurt bowl."]


async def test_picking_is_all_or_nothing(eater):
    tap = Tap(eater)
    await eater.on_foods_picked(tap, TODAY, ["meal:yogurt bowl", "food:gone"])
    assert nutrition.day_totals(eater.db, TODAY)["entries"] == 0 and "didn't work" in tap.private[0]


async def test_evening_nudge(eater, posts):
    await eater.job_calorie_reminder()
    assert "Nothing logged" in posts[0].text and posts[0].view.children[0].custom_id == f"coachfood:{TODAY}"

    eat(eater.db, TODAY, ("Taco", 510, 26))
    await eater.job_calorie_reminder()
    assert "only partly logged: 510 of" in posts[1].text and posts[1].view

    eat(eater.db, TODAY, ("Feast", 1000, 60))
    await eater.job_calorie_reminder()
    assert posts[2].text is None and "left before bed" in texts(posts[2].view)[0] and "-# 1,510 of" in shown(posts[2].view)
    assert "left before bed" in posts[2].notice.split("\n")[0] and "*" not in posts[2].notice


async def test_nudge_answered_after_midnight_counts_for_that_day(eater):
    late = eater.now() + timedelta(hours=8)
    eater.now = lambda: late
    tap = Tap(eater)
    await eater.on_foods_picked(tap, TODAY, ["meal:yogurt bowl"])
    assert nutrition.day_totals(eater.db, TODAY)["calories"] == 149
    assert labels(tap.sent[0]) == ["Undo"] and "## Monday, Dec 21" in shown(tap.sent[0])


# ------------------------------------------------------------ through discord.py itself
async def test_taps_reach_the_bot(eater, monkeypatch):
    """Raw events, as Discord sends them, to messages this process never sent (as after a restart)."""
    got = []

    async def on_button(inter, custom_id, label):
        got.append((custom_id, label, inter.message.id))
        if custom_id.startswith("coach:weigh"):
            eater._connection.store_view(cards.WeightModal("lb", None))

    async def on_foods_picked(inter, day, picked):
        got.append((day, picked, inter.message.id))

    async def on_weight(inter, text):
        got.append((text, inter.message.id))

    eater.on_button, eater.on_foods_picked, eater.on_weight = on_button, on_foods_picked, on_weight
    eater.add_dynamic_items(cards.ActionButton, cards.FoodPicker)
    user = {"id": "7", "username": "me", "discriminator": "0", "avatar": None}

    def event(kind, data, components, message_id):
        channel = {"id": "5", "type": 1}
        message = {"id": str(message_id), "channel_id": "5", "author": user, "content": "", "timestamp": "2026-12-21T18:00:00+00:00",
                   "edited_timestamp": None, "tts": False, "mention_everyone": False, "mentions": [], "mention_roles": [],
                   "attachments": [], "embeds": [], "pinned": False, "type": 0, "components": components}
        eater._connection.parse_interaction_create({
            "id": "1", "application_id": "2", "type": kind, "token": "t", "version": 1, "channel": channel, "channel_id": "5",
            "user": user, "message": message, "data": data, "locale": "en-US", "attachment_size_limit": 1, "entitlements": [],
            "authorizing_integration_owners": {}})

    weigh = cards.weigh_button()
    event(3, {"custom_id": weigh.custom_id, "component_type": 2}, cards.view_of([weigh]).to_components(), 11)
    picker = cards.food_picker(nutrition.usual_foods(eater.db, eater.now()), TODAY)
    event(3, {"custom_id": picker.custom_id, "component_type": 3, "values": ["meal:yogurt bowl"]},
          cards.view_of([picker]).to_components(), 12)
    await asyncio.sleep(0.05)
    assert got == [("coach:weigh:today", "Log weight", 11), (TODAY, ["meal:yogurt bowl"], 12)]

    modal = next(iter(eater._connection._view_store._modals.values()))
    event(5, {"custom_id": modal.custom_id, "components": [{"type": 1, "components": [
        {"type": 4, "custom_id": modal.weight.custom_id, "value": "152.5"}]}]}, [], 11)
    await asyncio.sleep(0.05)
    assert got[-1] == ("152.5", 11)

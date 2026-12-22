"""The check-in's buttons, the usual foods, and the evening nudge."""
import asyncio
from datetime import datetime, timedelta

import pytest

from bot import cards, fitness, nutrition
from bot.agent import Reply
from test_cards import TODAY, Tap, bot, labels, log, sets_on  # noqa: F401  (bot is a fixture)


def eat(db, day, *foods, hour=20):
    return nutrition.log_food(db, day, f"{day}T{hour}:00:00-05:00",
                              [{"name": n, "calories": c, "protein": p} for n, c, p in foods])["logged_entry_ids"]


@pytest.fixture
def posts(bot):
    sent = []

    async def post(key, text="", file=None, embed=None, buttons=()):
        sent.append({"key": key, "text": text, "embed": embed, "view": cards.view_of(list(buttons))})
    bot.post = post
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
    checkin = posts[0]
    assert labels(checkin) == ["Start workout", "Log weight"] and "175 × 15, 15 → try 185 (+10)" in checkin["embed"].description

    tap = Tap(bot, checkin["view"].children, [checkin["embed"]])
    await tap(checkin["view"].children[0])
    assert labels(tap.edits[0]) == ["Log weight"] and sets_on(bot.db) == []
    start = tap.sent[0]
    assert start["embeds"][0].title == "Legs day" and "**Next: hip abduction**" in start["embeds"][0].fields[0].value
    assert labels(start) == ["Same: 175 × 15, 15", "Did 185 × 15, 15", "What's left"]

    tap = Tap(bot, start["view"].children, start["embeds"], message_id=2)
    await tap(start["view"].children[1])
    assert sets_on(bot.db) == [("life fitness hip abduction", 185, 15)] * 2
    assert bot.db.one("SELECT split FROM workouts WHERE date = ?", (TODAY,))["split"] == "legs"
    assert labels(tap.edits[0]) == ["What's left"]           # "Same" went with it
    assert "New record" in tap.sent[0]["embeds"][0].title and "**Next: leg press**" in tap.sent[0]["embeds"][0].fields[-1].value

    tap = Tap(bot, tap.sent[0]["view"].children, tap.sent[0]["embeds"], message_id=3)
    await tap(tap.message_buttons[0])
    assert sets_on(bot.db)[2:] == [("leg press", 180, 10), ("leg press", 180, 8)]
    assert tap.sent[0]["embeds"][0].fields[-1].name == "All 2 done" and labels(tap.sent[0]) == ["Undo"]


async def test_whats_left_before_anything_is_logged(leg_day):
    tap = Tap(leg_day, [])
    await leg_day.on_button(tap, f"coach:left:{TODAY}", "What's left")
    assert labels(tap.private[0][1]) == ["Hip abduction", "Leg press", "All 2, same as last time"]


async def test_first_exercise_keeps_the_days_split(leg_day):
    """An exercise last done on another day's split still starts a legs workout."""
    log(leg_day.db, "2026-12-14", "leg press", [(180, 10)], split="push")
    log(leg_day.db, "2026-12-16", "lat pulldown", [(100, 10)], split="pull")
    set_id = fitness.last_session(leg_day.db, "leg press", TODAY)["set_id"]
    leg_day._do_action("same", str(set_id))
    assert leg_day.db.one("SELECT split FROM workouts WHERE date = ?", (TODAY,))["split"] == "legs"


async def test_start_with_no_history(bot, posts):
    await bot.job_morning_checkin()                          # legs is next, and there's no legs day yet
    assert labels(posts[0]) == ["Log weight"]
    assert bot._do_action("start", "today")[1] is None


def test_suggested_sets_match_the_advice():
    p = fitness.progression
    s = lambda w, *reps: [{"weight": w, "reps": r} for r in reps]  # noqa: E731
    assert p(s(75, 10, 10, 9), 10, False) == ("stay at 75, aim for 10 reps on every set", s(75, 10, 10, 10))
    assert p(s(185, 8, 8), 8, False) == ("try 190 (+5)", s(190, 8, 8))
    assert p(s(0, 11, 10), None, False) == ("add a rep per set", s(0, 12, 11))
    assert p(s(100, 10, 10), None, False)[1] == s(100, 10, 10)
    assert cards.unpack_sets(cards.pack_sets(s(122.5, 15, 12))) == s(122.5, 15, 12)


# ------------------------------------------------------------ weight
async def test_log_weight(bot, posts):
    nutrition.log_weight(bot.db, "2026-12-04", 152, "lb")
    await bot.job_morning_checkin()
    tap = Tap(bot, posts[0]["view"].children, [posts[0]["embed"]])
    await tap(posts[0]["view"].children[-1])
    assert tap.modals[0].weight.label == "Weight in lb" and tap.modals[0].weight.placeholder == "152"

    await bot.on_weight(tap, "banana")
    await bot.on_weight(tap, "17.1")
    assert not nutrition.weighed_in(bot.db, TODAY) and len(tap.private) == 2

    await bot.on_weight(tap, "152.8 lbs")
    assert bot.db.one("SELECT weight FROM weights WHERE date = ?", (TODAY,))["weight"] == 152.8
    edited = tap.edits[-1]["embeds"][0].description
    assert "⚖️ 152.8 lb" in edited and "forget" not in edited
    card = tap.sent[0]["embed"]
    assert card.title == "⚖️ 152.8 lb" and "+0.8 lb since Dec 4" in card.description

    fix = Tap(bot, tap.sent[0]["view"].children, [card], message_id=2)
    await bot.on_weight(fix, "151.8")
    assert fix.edits[0]["embeds"][0].title == "⚖️ 151.8 lb" and fix.sent == []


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
    _, buttons = cards.food_card(eater.db, TODAY, eater.now(), eater.cfg.defaults)
    assert [b.item.label for b in buttons if b] == ["Yogurt bowl (149 cal)", "More foods"]


async def test_picked_foods_are_logged_together_once(eater):
    tap = Tap(eater, [])
    await eater.on_button(tap, "coach:more:today", "More foods")
    picker = tap.private[0][1]["view"].children[0]
    assert [o.label for o in picker.item.options] == ["Protein shake", "Yogurt bowl"] and picker.item.max_values == 2

    tap = Tap(eater, [])
    values = [o.value for o in picker.item.options]
    await asyncio.gather(*(eater.on_foods_picked(tap, TODAY, values) for _ in range(2)))
    assert nutrition.day_totals(eater.db, TODAY)["calories"] == 269
    assert len(tap.sent) == 1 and labels(tap.sent[0]) == ["More foods", "Undo"]


async def test_picking_is_all_or_nothing(eater):
    tap = Tap(eater, [])
    await eater.on_foods_picked(tap, TODAY, ["meal:yogurt bowl", "food:gone"])
    assert nutrition.day_totals(eater.db, TODAY)["entries"] == 0 and "didn't work" in tap.private[0][0]


async def test_evening_nudge(eater, posts):
    await eater.job_calorie_reminder()
    assert "Nothing logged" in posts[0]["text"] and posts[0]["view"].children[0].custom_id == f"coachfood:{TODAY}"

    eat(eater.db, TODAY, ("Taco", 510, 26))
    await eater.job_calorie_reminder()
    assert "only partly logged: 510 of" in posts[1]["text"] and posts[1]["view"]

    eat(eater.db, TODAY, ("Feast", 1000, 60))
    await eater.job_calorie_reminder()
    assert "left before bed" in posts[2]["text"] and posts[2]["embed"]


async def test_nudge_answered_after_midnight_counts_for_that_day(eater):
    late = eater.now() + timedelta(hours=8)
    eater.now = lambda: late
    tap = Tap(eater, [])
    await eater.on_foods_picked(tap, TODAY, ["meal:yogurt bowl"])
    assert nutrition.day_totals(eater.db, TODAY)["calories"] == 149
    assert labels(tap.sent[0]) == ["Undo"] and tap.sent[0]["embeds"][0].title == "Monday, Dec 21"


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

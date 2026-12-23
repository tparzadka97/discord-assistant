"""Cards, and what their buttons do."""
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import discord
import pytest
from discord.http import handle_message_parameters

from bot import cards, charts, fitness, main, nutrition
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


class Tap:
    """An interaction on a message, recording what the bot does with it."""
    def __init__(self, bot, buttons, embeds=(), user=7, message_id=1):
        self.sent, self.edits, self.private = [], [], []
        self.bot, self.user, self.channel_id = bot, SimpleNamespace(id=user), 5
        view = cards.view_of(buttons)
        rows = [discord.components._component_factory(c) for c in view.to_components()] if view else []
        self.message_buttons = view.children if view else []
        self.message = SimpleNamespace(id=message_id, embeds=list(embeds), components=rows, _state=None,
                                       flags=SimpleNamespace(components_v2=False))
        self.modals = []

        async def send(**kw): self.sent.append(kw)
        async def edit(**kw): self.edits.append(kw)
        async def private(text=None, **kw): self.private.append((text, kw))
        async def defer(): pass
        async def modal(m): self.modals.append(m)
        self.channel = SimpleNamespace(send=send)
        self.response = SimpleNamespace(send_message=private, defer=defer, send_modal=modal)
        self.followup = SimpleNamespace(send=private)
        self.edit_original_response = edit

    async def __call__(self, b):
        await self.bot.on_button(self, b.custom_id, b.item.label)


def sets_on(db, day=TODAY):
    return [(r["exercise"], r["weight"], r["reps"]) for r in db.q(
        "SELECT exercise, weight, reps FROM sets s JOIN workouts w ON w.id = s.workout_id WHERE date = ? ORDER BY s.id", (day,))]


def labels(kw):
    return [getattr(c, "item", c).label for c in kw["view"].children] if kw.get("view") else []


def test_ids_and_bar():
    assert cards.pack_ids([6, 4, 5, 9]) == "4-6,9" and cards.unpack_ids("4-6,9") == [4, 5, 6, 9]
    assert cards.bar(2799, 2800).count("▰") == 9 and cards.bar(2800, 2800).count("▰") == 10
    assert cards.bar(5000, 2800).count("▰") == 10 and cards.bar(0, 2800).count("▰") == 0
    assert cards.button("x", "meal", "n" * 100) is None


def test_workout_card(bot):
    ids = log(bot.db, TODAY, "lat pulldown", [(110, 12), (110, 10)])
    embed, buttons = cards.workout_card(bot.db, TODAY, ids, None, bot.now())
    assert embed.title == "🏆 New record: Lat pulldown" and embed.color.value == cards.GREEN
    assert embed.description == "110 × 12, 10"
    assert [f.name for f in embed.fields] == ["Heaviest", "Was", "Next time", "1 of 3 done"]
    assert "**Next: cable row**\n101 × 12, 10 →" in embed.fields[-1].value
    assert [b.item.label for b in buttons] == ["Same: 101 × 12, 10", "Did 101 × 11, 11", "What's left", "Undo"]


def test_past_day_only_gets_undo(bot):
    ids = log(bot.db, "2026-12-20", "lat pulldown", [(100, 12)])
    _, buttons = cards.workout_card(bot.db, "2026-12-20", ids, None, bot.now())
    assert [b.item.label for b in buttons if b] == ["Undo"]


async def test_same_logs_last_sets_once(bot):
    ids = log(bot.db, TODAY, "lat pulldown", [(100, 12)])
    _, buttons = cards.workout_card(bot.db, TODAY, ids, None, bot.now())
    tap = Tap(bot, buttons)
    await tap(buttons[0])
    await tap(buttons[0])  # double tap
    assert sets_on(bot.db)[1:] == [("cable row", 101, 12), ("cable row", 101, 10)]
    assert labels(tap.edits[0]) == ["What's left", "Undo"]
    assert tap.sent[0]["embeds"][0].title == "Cable row" and "Next: rear delt" in tap.sent[0]["embeds"][0].fields[-1].value
    assert "cable row" in bot.db.q("SELECT content FROM chat_history ORDER BY id")[-1]["content"].lower()

    again = Tap(bot, buttons, message_id=2)  # the same button on another message
    await again(buttons[0])
    assert len(sets_on(bot.db)) == 3 and "already logged" in again.private[0][0]


async def test_whats_left_then_all(bot):
    log(bot.db, TODAY, "lat pulldown", [(100, 12)])
    tap = Tap(bot, [])
    await bot.on_button(tap, f"coach:left:{TODAY}", "What's left")
    embed, view = tap.private[0][1]["embed"], tap.private[0][1]["view"]
    assert "Cable row" in embed.description and "Rear delt machine" in embed.description
    tap = Tap(bot, view.children)
    await tap(view.children[-1])
    assert [s[0] for s in sets_on(bot.db)] == ["lat pulldown"] + ["cable row"] * 2 + ["rear delt machine"] * 2


async def test_undo(bot):
    ids = log(bot.db, TODAY, "lat pulldown", [(100, 12), (100, 10)])
    embed, buttons = cards.workout_card(bot.db, TODAY, ids, None, bot.now())
    tap = Tap(bot, buttons, [embed])
    await tap(buttons[-1])
    assert sets_on(bot.db) == [] and tap.edits[0]["embeds"][0].title == "Removed 2 sets." and tap.edits[0]["view"] is None


async def test_old_undo_leaves_newer_sets_alone(bot):
    ids = log(bot.db, TODAY, "lat pulldown", [(100, 12)])
    embed, buttons = cards.workout_card(bot.db, TODAY, ids, None, bot.now())
    fitness.delete_sets(bot.db, ids)  # deleted by message, so the card still has its button
    later = (bot.now() + timedelta(minutes=5)).isoformat()
    assert log(bot.db, TODAY, "cable row", [(100, 12)], at=later) == ids  # the id is reused
    tap = Tap(bot, buttons, [embed])
    await tap(buttons[-1])
    assert len(sets_on(bot.db)) == 1 and "already removed" in tap.private[0][0]


async def test_meal_button_and_undo(bot):
    nutrition.save_meal(bot.db, "protein bar", [{"name": "protein bar", "calories": 200, "protein": 20}])
    embed, buttons = cards.food_card(bot.db, TODAY, bot.now(), bot.cfg.defaults)
    assert [b.item.label for b in buttons if b] == ["Protein bar (200 cal)"]
    tap = Tap(bot, buttons, [embed])
    await tap(buttons[0])
    assert nutrition.day_totals(bot.db, TODAY)["calories"] == 200
    assert labels(tap.sent[0]) == ["More foods", "Undo"]  # it's been had today
    tap2 = Tap(bot, tap.sent[0]["view"].children, tap.sent[0]["embeds"], message_id=2)
    await tap2(tap.sent[0]["view"].children[-1])
    assert nutrition.day_totals(bot.db, TODAY)["entries"] == 0


async def test_only_the_owner_can_tap(bot):
    ids = log(bot.db, TODAY, "lat pulldown", [(100, 12)])
    _, buttons = cards.workout_card(bot.db, TODAY, ids, None, bot.now())
    tap = Tap(bot, buttons, user=8)
    await tap(buttons[-1])
    assert len(sets_on(bot.db)) == 1 and tap.private[0][0] == "Not for you."


async def test_failed_button_can_be_tapped_again(bot, monkeypatch):
    ids = log(bot.db, TODAY, "lat pulldown", [(100, 12)])
    _, buttons = cards.workout_card(bot.db, TODAY, ids, None, bot.now())
    tap = Tap(bot, buttons)
    with monkeypatch.context() as m:
        m.setattr(fitness, "repeat_session", lambda *a: 1 / 0)
        await tap(buttons[0])
    assert "didn't work" in tap.private[0][0]
    await tap(buttons[0])
    assert len(sets_on(bot.db)) == 3


async def test_reply_falls_back_to_text(bot):
    """If Discord rejects the card, the answer still arrives."""
    sent = []

    async def reply(part, mention_author, **extras):
        if extras:
            raise discord.HTTPException(SimpleNamespace(status=400, reason="Bad Request"), "bad embed")
        sent.append(part)

    class Typing:
        async def __aenter__(self): ...
        async def __aexit__(self, *a): ...

    ids = log(bot.db, TODAY, "lat pulldown", [(100, 12)])

    async def handle(*a):
        return Reply("Nice.", set_ids=ids, workout_day=TODAY)
    bot.agent.handle = handle
    await bot.handle_message(SimpleNamespace(id=1, content="x", attachments=(), reply=reply,
                                             channel=SimpleNamespace(id=5, name="workouts", typing=Typing)))
    assert sent and sent[0].startswith("Nice.") and "100 × 12" in sent[0]


def test_video_card():
    video = {"video_id": "abcdefghijk", "title": "Top 5", "url": "https://www.youtube.com/watch?v=abcdefghijk", "channel": "Ricky"}
    analysis = {"is_market_content": True, "overall_stance": "mixed", "one_liner": "Short.", "summary": "Long.", "tickers": [
        {"ticker": "$nvda", "stance": "Bullish", "why": "Real profits."}, {"ticker": "BTC", "stance": "bearish", "why": "Testing $46K."},
        {"ticker": "MU", "stance": "bullish", "why": ""}, {"ticker": "NVDA", "stance": "bullish", "why": "Said twice."},
        {"ticker": "SPY", "stance": "neutral", "why": "Just watching."}]}
    embed, buttons = cards.video_card(video, analysis)
    assert embed.description == "Short."
    assert [(f.name, f.value, f.inline) for f in embed.fields] == [
        ("🟢 Bullish", "- **NVDA** Real profits.\n- **MU**", False), ("🔴 Bearish", "- **BTC** Testing $46K.", False),
        ("🟡 Mixed", "- **SPY** Just watching.", False)]
    assert [getattr(b, "label", None) or b.item.label for b in buttons] == ["Full summary", "Watch"]
    assert "No transcript" in cards.video_card(video, None)[0].description


def test_video_card_keeps_every_stock_within_discords_limits():
    video = {"video_id": "abcdefghijk", "title": "t" * 100, "url": "https://www.youtube.com/watch?v=abcdefghijk", "channel": "Ricky"}
    tickers = [{"ticker": f"T{i}", "stance": "bullish", "why": "x" * 150} for i in range(25)]
    embed, _ = cards.video_card(video, {"is_market_content": True, "overall_stance": "bullish", "one_liner": "o" * 200, "tickers": tickers})
    shown = "\n".join(f.value for f in embed.fields)
    assert all(f"**T{i}** " in shown for i in range(25))
    assert all(len(f.value) <= 1024 for f in embed.fields) and len(embed) <= 6000 and len(embed.fields) <= 25
    assert [f.name for f in embed.fields].count("🟢 Bullish") == 1


def test_full_brief_card():
    day = date(2026, 12, 21)
    assert "[A](https://x.com/a)" in cards.full_brief_card("• [A](<https://x.com/a>)", day).description
    long = cards.full_brief_card("a line of text\n" * 400, day).description
    assert len(long) <= cards.MAX_DESC and long.endswith("a line of text")


@pytest.mark.parametrize("what", ["lifts", "weights", "food", "nothing"])
def test_weekly_chart_with_partial_data(bot, what):
    db, day = DB(":memory:"), bot.now().date()
    if what == "lifts":
        for d in ("2026-12-10", "2026-12-17"):
            log(db, d, "bench press", [(100, 10)])
    elif what == "weights":
        db.run("INSERT INTO weights(date, weight, unit) VALUES('2026-12-20', 170, 'lb')")
    elif what == "food":
        nutrition.log_food(db, "2026-12-20", "t", [{"name": "x", "calories": 900}])
    png = charts.weekly_chart(db, day, bot.cfg.defaults)
    assert png is None if what == "nothing" else png.startswith(b"\x89PNG")


async def test_payloads_serialize(bot):
    """discord.py accepts the cards and buttons, and they're inside Discord's limits."""
    ids = log(bot.db, TODAY, "lat pulldown", [(100, 12), (100, 10)])
    for embed, buttons in (cards.workout_card(bot.db, TODAY, ids, None, bot.now()), cards.left_card(bot.db, TODAY, bot._plan(TODAY), None),
                           cards.food_card(bot.db, TODAY, bot.now(), bot.cfg.defaults)):
        with handle_message_parameters(embeds=[embed], **main._view(buttons)) as p:
            assert len(embed) <= 6000 and p.payload["embeds"]
            for row in p.payload.get("components", []):
                assert len(row["components"]) <= 5
                assert all(len(c["label"]) <= 80 and len(c["custom_id"]) <= 100 for c in row["components"])


def test_history_suggests_what_the_checkin_does(bot):
    tip = bot.agent.run_tool("get_exercise_history", {"exercise": "cable row"})["suggested_next"]
    assert tip and tip in fitness.morning_checkin(bot.db, bot.now().date(), ["pull"], None, weighed_in=True)

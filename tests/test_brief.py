import asyncio
import json
from datetime import datetime
from types import SimpleNamespace as NS

import pytest

from bot import cards, charts, llm, main, market
from bot.config import load_config
from bot.db import DB
from tests.test_cards import Tap

WRITTEN = {
    "mood": "mixed", "headline": "Tech bounced, but reports on Wednesday could undo it.",
    "points": [{"lead": f"Point {i}.", "text": "Something useful."} for i in range(5)],
    "coming_up": [{"when": "Wed", "what": "Inflation report"}],
    "tickers": [
        {"names": ["ANTH", "Anthropic"], "short": "Too expensive.", "reason": "It loses money."},
        {"names": ["$NVDA"], "short": "From $46 to $40", "reason": "One likes it, one doesn't."},
        {"names": ["GME"], "short": "Made up", "reason": "Nobody mentioned it."},
        {"names": ["ANTHROPIC"], "short": "Again", "reason": "Already covered."},
    ],
    "disagreement": "Ann and Bob disagree on Nvidia.",
}
TAKES = {"v1": ("Ann", [("NVDA", "bullish"), ("ANTH", "bearish")]), "v2": ("Bob", [("NVDA", "bearish")]),
         "v3": ("Ann", [("ANTHROPIC", "neutral")])}


@pytest.fixture
def bot(monkeypatch):
    monkeypatch.setattr(main, "DB", lambda path: DB(":memory:"))
    b = main.AssistantBot(load_config())
    b.cfg.owner_id = 7
    b.now = lambda: datetime(2026, 12, 21, 9, 0, tzinfo=b.cfg.tz)
    b.posts = []

    async def post(key, text="", **kw):
        b.posts.append((key, text, kw))

    class Typing:
        async def __aenter__(self): pass
        async def __aexit__(self, *a): pass
    b.post, b.ch = post, {"market": NS(typing=Typing)}
    return b


def add_videos(db):
    for name in ("Ann", "Bob"):
        db.run("INSERT INTO yt_channels(channel_id, title, is_finance) VALUES(?, ?, 1)", (name, name))
    for vid, (channel, takes) in TAKES.items():
        analysis = {"is_market_content": True, "tickers": [{"ticker": t, "stance": s, "why": ""} for t, s in takes]}
        db.run("INSERT INTO yt_videos(video_id, channel_id, title, url, published_at, discovered_at, analysis) VALUES(?,?,?,?,?,?,?)",
               (vid, channel, f"Video {vid}", f"https://youtu.be/{vid}", "2026-12-21T08:00:00+00:00", "2026-12-21", json.dumps(analysis)))


def writes(monkeypatch, *stops):
    stops = list(stops)

    async def create(model, **kw):
        stop = stops.pop(0)
        return NS(stop_reason=stop, content=[NS(type="text", text=json.dumps(WRITTEN) if stop == "end_turn" else '{"mood"')])
    monkeypatch.setattr(llm, "create", create)


def test_brief_is_a_short_card_with_a_picture(bot, monkeypatch):
    add_videos(bot.db)
    writes(monkeypatch, "schema_enforcement_failed", "end_turn")  # an unusable answer is asked for again
    asyncio.run(bot.job_market_brief())
    (key, text, kw), = bot.posts
    embed = kw["embed"]
    assert key == "market" and not text and embed.color.value == cards.AMBER
    assert embed.description.startswith("🟡 **Mixed** · Tech bounced") and embed.description.count("Something useful") == 3
    assert embed.image.url == "attachment://brief.png" and kw["file"].filename == "brief.png"
    assert embed.footer.text == "3 videos from Ann, Bob · Not financial advice"

    tap = Tap(bot, kw["buttons"])
    asyncio.run(tap(kw["buttons"][0]))
    full = tap.private[0][1]["embed"].description
    assert tap.private[0][1]["ephemeral"] and "🔴 **ANTH** It loses money. _(Ann)_" in full
    assert "🟡 **NVDA** One likes it, one doesn't. _(Ann, Bob)_" in full  # who and which way come from the tally
    assert "GME" not in full and "Already covered" not in full
    assert "[Video v1](https://youtu.be/v1)" in full and "Ann and Bob disagree" in full


def test_brief_without_a_picture_lists_the_tickers(bot, monkeypatch):
    add_videos(bot.db)
    writes(monkeypatch, "end_turn")

    def broken(tickers):
        raise RuntimeError("no fonts")
    monkeypatch.setattr(charts, "brief_picture", broken)
    asyncio.run(bot.job_market_brief())
    kw = bot.posts[0][2]
    assert kw["file"] is None and not kw["embed"].image
    assert {f.name: f.value for f in kw["embed"].fields if f.inline} == {"🔴 Bearish": "ANTH", "🟡 Mixed": "NVDA"}


def test_a_brief_that_never_finishes_is_an_error(bot, monkeypatch):
    add_videos(bot.db)
    writes(monkeypatch, "max_tokens", "max_tokens")
    with pytest.raises(RuntimeError, match="didn't finish"):
        asyncio.run(bot.job_market_brief())
    assert not bot.posts and not bot.db.q("SELECT * FROM briefs")


def test_quiet_day(bot):
    asyncio.run(bot.job_market_brief())
    kw = bot.posts[0][2]
    assert "No new videos" in kw["embed"].description and not kw["buttons"] and kw["file"] is None


def test_picture_handles_awkward_text():
    row = lambda symbol, short, stance: {"symbol": symbol, "short": short, "stance": stance, "creators": ["A", "B"]}
    png = charts.brief_picture([row("BTC", "From $46K to $40K_{x", "bearish"), row("ANTHROPICPBC", "long " * 40, "neutral")])
    assert png.startswith(b"\x89PNG") and charts.brief_picture([]) is None

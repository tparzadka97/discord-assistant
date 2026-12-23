import asyncio
import json
from datetime import datetime
from types import SimpleNamespace as NS

import pytest

from bot import cards, llm, main, market
from bot.config import load_config
from bot.db import DB
from tests.test_cards import Tap, labels, shown, texts, view_of

WRITTEN = {
    "mood": "mixed", "headline": "Tech bounced, but reports on Wednesday could undo it.",
    "points": [{"lead": f"Point {i}.", "text": "Something useful."} for i in range(5)],
    "coming_up": [{"when": "Wed", "what": "Inflation report"}],
    "tickers": [
        {"names": ["ANTH", "Anthropic"], "reason": "It loses money."},
        {"names": ["$NVDA"], "reason": "One likes it, one doesn't."},
        {"names": ["GME"], "reason": "Nobody mentioned it."},
        {"names": ["ANTHROPIC"], "reason": "Already covered."},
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


def test_brief_card(bot, monkeypatch):
    add_videos(bot.db)
    writes(monkeypatch, "schema_enforcement_failed", "end_turn")  # an unusable answer is asked for again
    asyncio.run(bot.job_market_brief())
    (key, text, kw), = bot.posts
    card = kw["card"]
    assert key == "market" and not text and card.color == cards.AMBER
    assert card.sections == [
        ["## Market brief\n-# Monday, Dec 21 · Mood: mixed", "Tech bounced, but reports on Wednesday could undo it."],
        [f"**Point {i}**\nSomething useful." for i in range(3)],
        ["### 🔴 Bearish", "`ANTH` It loses money."],
        ["### 🟡 Mixed", "`NVDA` One likes it, one doesn't. _(2 creators)_"],
        ["### Coming up", "`Wed` Inflation report"],
        ["-# From 3 videos by Ann, Bob. Not financial advice."]]

    tap = Tap(bot, view_of(card))
    asyncio.run(tap("Who said what"))
    full = shown(tap.private[0])
    assert "`ANTH` Ann" in full and "`NVDA` Ann, Bob" in full  # who and which way come from the tally
    assert "GME" not in full and "Already covered" not in full
    assert "[Video v1](https://youtu.be/v1)" in full and "Ann and Bob disagree" in full


def test_a_brief_that_never_finishes_is_an_error(bot, monkeypatch):
    add_videos(bot.db)
    writes(monkeypatch, "max_tokens", "max_tokens")
    with pytest.raises(RuntimeError, match="didn't finish"):
        asyncio.run(bot.job_market_brief())
    assert not bot.posts and not bot.db.q("SELECT * FROM briefs")


def test_quiet_day(bot):
    asyncio.run(bot.job_market_brief())
    view = view_of(bot.posts[0][2]["card"])
    assert "No new videos" in texts(view)[1] and labels(view) == []


def test_no_transcripts_is_said_in_a_line(bot, monkeypatch):
    add_videos(bot.db)
    bot.db.run("UPDATE yt_videos SET analysis = NULL")

    async def none_yet(*a, **kw):
        return None
    monkeypatch.setattr(market, "analyze_video", none_yet)
    asyncio.run(bot.job_market_brief())
    assert bot.posts[0][2]["card"].sections[0][1] == (
        "No market videos to sum up from the last 24 hours. 3 new videos didn't have a transcript yet.")


def test_a_long_brief_still_fits():
    row = lambda symbol, stance: {"symbol": symbol, "reason": "From $46K to $40K_{x " * 9, "stance": stance, "creators": ["A", "B"]}  # noqa: E731
    stances = ("bullish", "bearish", "neutral", "mixed")
    brief = {"date": "2026-12-21", "mood": "neutral", "headline": "word " * 80, "videos": [{"channel": f"{i}_" * 40} for i in range(9)],
             "points": [{"lead": "l" * 90, "text": "t " * 300}] * 3, "coming_up": [{"when": "Tomorrow", "what": "w" * 60}] * 4,
             "tickers": [row("ANTHROPICPBCX" * 2, st) for st in stances for _ in range(5)]}
    view = view_of(cards.brief_card(brief, datetime(2026, 12, 21)))
    assert view.content_length() <= 4000 and view.total_children_count <= 40 and shown(view).count("`ANTHROPICPBCXANTHROP`") == 20
    bare = cards.brief_card({**brief, "points": [], "coming_up": [], "tickers": []}, datetime(2026, 12, 21))
    assert len(bare.sections) == 2 and labels(view_of(bare)) == ["Who said what"]

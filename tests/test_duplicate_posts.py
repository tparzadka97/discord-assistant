"""Two overlapping poll runs (Mac slept mid-poll, scheduler started another) must post a video once."""
import asyncio
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from bot import market
from bot.main import AssistantBot

TZ = ZoneInfo("America/New_York")
NOW = datetime(2026, 11, 10, 18, 0, tzinfo=TZ)


async def test_overlapping_runs_post_once(db, monkeypatch):
    db.run("INSERT INTO yt_channels(channel_id, title, is_finance) VALUES('c1', 'Meet Kevin', 1)")
    db.run("INSERT INTO yt_videos(video_id, channel_id, title, url, published_at, discovered_at) "
           "VALUES('vid00000001', 'c1', 'Market rebound', 'https://youtu.be/vid00000001', ?, ?)",
           (NOW.isoformat(), NOW.isoformat()))
    release, sent = asyncio.Event(), []

    async def analyze(*a, **kw):          # both runs are mid-analysis with the same stale list
        await release.wait()
        return {"summary": "s", "is_market_content": False}

    async def post(key, text="", embed=None, buttons=()):
        sent.append(embed)
        await asyncio.sleep(0)
        return SimpleNamespace(id=len(sent))

    monkeypatch.setattr(market, "analyze_video", analyze)
    bot = SimpleNamespace(db=db, cfg=None, now=lambda: NOW, post=post)
    runs = [asyncio.create_task(AssistantBot.post_pending_videos(bot, 3)) for _ in range(2)]
    await asyncio.sleep(0)
    release.set()
    await asyncio.gather(*runs)

    assert len(sent) == 1
    row = db.one("SELECT posted, message_id FROM yt_videos")
    assert (row["posted"], row["message_id"]) == (1, 1)


async def test_failed_send_is_retried_next_poll(db, monkeypatch):
    db.run("INSERT INTO yt_channels(channel_id, title, is_finance) VALUES('c1', 'Meet Kevin', 1)")
    db.run("INSERT INTO yt_videos(video_id, channel_id, title, url, published_at, discovered_at, analysis) "
           "VALUES('vid00000001', 'c1', 't', 'u', ?, ?, '{\"summary\": \"s\"}')", (NOW.isoformat(), NOW.isoformat()))

    async def post(key, text="", embed=None, buttons=()):
        raise RuntimeError("discord down")

    bot = SimpleNamespace(db=db, cfg=None, now=lambda: NOW, post=post)
    try:
        await AssistantBot.post_pending_videos(bot, 3)
    except RuntimeError:
        pass
    assert db.one("SELECT posted FROM yt_videos")["posted"] == 0

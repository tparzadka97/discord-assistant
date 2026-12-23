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


async def test_a_blocked_video_posts_right_away_but_late_captions_are_waited_for(db, monkeypatch):
    db.run("INSERT INTO yt_channels(channel_id, title, is_finance) VALUES('c1', 'Meet Kevin', 1)")
    for vid in ("blocked0001", "nocaptions1"):
        db.run("INSERT INTO yt_videos(video_id, channel_id, title, url, published_at, discovered_at) "
               "VALUES(?, 'c1', ?, 'u', ?, ?)", (vid, vid, NOW.isoformat(), NOW.isoformat()))
    sent = []

    async def analyze(db, cfg, video, now, fallback_for_missing=True):
        err = "blocked: paused" if video["video_id"] == "blocked0001" else "transcript: none yet"
        db.run("UPDATE yt_videos SET analysis_error = ? WHERE video_id = ?", (err, video["video_id"]))

    async def post(key, text="", embed=None, buttons=()):
        sent.append(embed)
        return SimpleNamespace(id=len(sent))

    monkeypatch.setattr(market, "analyze_video", analyze)
    bot = SimpleNamespace(db=db, cfg=None, now=lambda: NOW, post=post)
    await AssistantBot.post_pending_videos(bot, 3)

    assert [(e.title, e.description) for e in sent] == [("blocked0001", market.SUMMARY_COMING)]
    assert db.one("SELECT summary_pending FROM yt_videos WHERE video_id = 'blocked0001'")["summary_pending"] == 1
    assert db.one("SELECT posted FROM yt_videos WHERE video_id = 'nocaptions1'")["posted"] == 0


async def test_streams_are_left_out_of_the_feed_and_the_brief(db, monkeypatch):
    from bot import youtube
    db.run("INSERT INTO yt_channels(channel_id, title, is_finance) VALUES('UC1', 'Meet Kevin', 1)")
    upload = {"title": "t", "url": "u", "published_at": NOW.isoformat(), "is_short": False}
    items = [{"id": "stream00001", "contentDetails": {"duration": "P0D"}, "liveStreamingDetails": {}},
             {"id": "video000001", "contentDetails": {"duration": "PT9M"}},
             {"id": "short000001", "contentDetails": {"duration": "PT50S"}}]
    api = SimpleNamespace(videos=lambda: SimpleNamespace(list=lambda **kw: SimpleNamespace(execute=lambda: {"items": items})))
    monkeypatch.setattr(youtube, "_api_client", lambda: api)

    async def nothing(*a):
        pass

    async def poll(**settings):
        db.run("DELETE FROM yt_videos")
        monkeypatch.setattr(youtube, "_fetch_uploads", lambda channels: (
            {"UC1": [{**upload, "video_id": i["id"]} for i in items]}, True))
        bot = SimpleNamespace(db=db, cfg=SimpleNamespace(raw={"youtube": settings}), now=lambda: NOW,
                              post_pending_videos=nothing, backfill_summaries=nothing, announce_transcript_block=nothing)
        await AssistantBot.job_youtube_poll(bot)
        return ({v["video_id"] for v in market.pending_videos(db)},
                {v["video_id"] for v in market.finance_videos_since(db, NOW)})

    to_post, in_brief = await poll()
    assert to_post == {"video000001"} and "stream00001" not in in_brief and "video000001" in in_brief
    to_post, in_brief = await poll(skip_streams=False)
    assert "stream00001" in to_post and "stream00001" in in_brief

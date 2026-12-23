"""YouTube transcript blocks: pause with backoff, post with a note, fill summaries in later."""
import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from bot import market, youtube

TZ = ZoneInfo("America/New_York")
NOW = datetime(2026, 11, 10, 18, 0, tzinfo=TZ)
CFG = SimpleNamespace(tz=TZ, fast_model="claude-haiku-5-5")
ANALYSIS = {"is_market_content": True, "overall_stance": "bullish", "one_liner": "x",
            "summary": "Kevin thinks the dip is a buy.", "tickers": [], "key_points": []}


async def answers(model, **kw):
    return SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text=json.dumps(ANALYSIS))])


@pytest.fixture
def setup(db, monkeypatch):
    db.run("INSERT INTO yt_channels(channel_id, title, is_finance) VALUES('c1', 'Meet Kevin', 1)")
    db.run("INSERT INTO yt_videos(video_id, channel_id, title, url, published_at, discovered_at) "
           "VALUES('vid00000001', 'c1', 'Market rebound', 'https://youtu.be/vid00000001', ?, ?)",
           (NOW.isoformat(), NOW.isoformat()))
    monkeypatch.setattr(market.llm, "create", answers)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    calls = []

    def fetch(mode):
        def _f(video_id):
            calls.append(video_id)
            if mode == "blocked":
                raise youtube.TranscriptBlocked("IpBlocked")
            return "transcript text"
        monkeypatch.setattr(market.youtube, "fetch_transcript", _f)

    return SimpleNamespace(db=db, calls=calls, fetch=fetch, video=dict(market.pending_videos(db)[0]))


async def test_block_pauses_and_backs_off(setup):
    db, video = setup.db, setup.video
    setup.fetch("blocked")
    assert await market.analyze_video(db, CFG, video, NOW) is None
    assert market.was_blocked(db, "vid00000001")
    assert market.transcript_block(db)["hours"] == 2
    assert market.transcripts_paused(db, NOW + timedelta(hours=1))

    # While paused, no request is made at all.
    assert await market.analyze_video(db, CFG, video, NOW + timedelta(hours=1)) is None
    assert len(setup.calls) == 1

    # After the pause, a second block doubles the wait.
    later = NOW + timedelta(hours=2, minutes=1)
    await market.analyze_video(db, CFG, video, later)
    assert len(setup.calls) == 2 and market.transcript_block(db)["hours"] == 4

    # Success clears the block.
    setup.fetch("ok")
    assert await market.analyze_video(db, CFG, video, later + timedelta(hours=5)) == ANALYSIS
    assert market.transcript_block(db) is None and not market.was_blocked(db, "vid00000001")


async def test_backoff_caps_at_12_hours(setup):
    setup.fetch("blocked")
    t = NOW
    for _ in range(6):
        await market.analyze_video(setup.db, CFG, setup.video, t)
        t += timedelta(hours=13)
    assert market.transcript_block(setup.db)["hours"] == 12


def test_post_text_says_summary_is_coming(setup):
    assert market.SUMMARY_COMING in market.format_video_post(setup.video, None, summary_coming=True)
    assert "No transcript available" in market.format_video_post(setup.video, None)


def test_videos_awaiting_summary_expire_after_window(setup):
    db = setup.db
    db.run("UPDATE yt_videos SET posted = 1, summary_pending = 1, message_id = 42")
    assert [v["message_id"] for v in market.videos_awaiting_summary(db, NOW - timedelta(hours=48))] == [42]
    assert market.videos_awaiting_summary(db, NOW + timedelta(hours=1)) == []
    assert db.one("SELECT summary_pending FROM yt_videos")["summary_pending"] == 0


async def test_gemini_covers_a_block(setup, monkeypatch):
    db, used = setup.db, []

    async def notes(db, now, url, models):
        used.append((url, models[0]))
        return "notes " * 100

    monkeypatch.setenv("GEMINI_API_KEY", "test")
    monkeypatch.setattr(market.gemini, "video_notes", notes)
    setup.fetch("blocked")
    assert await market.analyze_video(db, CFG, setup.video, NOW) == ANALYSIS
    assert used == [("https://youtu.be/vid00000001", "gemini-3.8-flash")]
    assert market.transcript_block(db)  # still paused for YouTube itself
    # Paused: YouTube isn't asked again, Gemini still is.
    await market.analyze_video(db, CFG, setup.video, NOW + timedelta(minutes=30))
    assert len(setup.calls) == 1 and len(used) == 2


async def test_gemini_waits_for_captions_on_fresh_uploads(setup, monkeypatch):
    used = []

    async def notes(db, now, url, models):
        used.append(url)
        return "notes " * 100

    def no_captions(video_id):
        raise RuntimeError("Subtitles are disabled for this video")

    monkeypatch.setenv("GEMINI_API_KEY", "test")
    monkeypatch.setattr(market.gemini, "video_notes", notes)
    monkeypatch.setattr(market.youtube, "fetch_transcript", no_captions)
    assert await market.analyze_video(setup.db, CFG, setup.video, NOW, fallback_for_missing=False) is None
    assert used == [] and not market.transcript_block(setup.db)
    assert await market.analyze_video(setup.db, CFG, setup.video, NOW, fallback_for_missing=True) == ANALYSIS


async def test_gemini_failure_and_daily_cap(setup, monkeypatch):
    from bot import gemini
    db = setup.db

    async def boom(db, now, url, models):
        raise RuntimeError("quota")

    monkeypatch.setenv("GEMINI_API_KEY", "test")
    monkeypatch.setattr(market.gemini, "video_notes", boom)
    setup.fetch("blocked")
    assert await market.analyze_video(db, CFG, setup.video, NOW) is None
    assert market.was_blocked(db, "vid00000001")
    err = db.one("SELECT analysis_error FROM yt_videos")["analysis_error"]
    assert "gemini: quota" in err

    for _ in range(3):
        gemini._count_call(db, NOW)
    assert not gemini.under_daily_cap(db, NOW, 3) and gemini.under_daily_cap(db, NOW, 4)
    assert gemini.under_daily_cap(db, NOW + timedelta(days=1), 3)


async def test_a_busy_gemini_model_hands_over_to_the_next(db, monkeypatch):
    from bot import gemini

    class Failed(Exception):
        def __init__(self, status):
            self.status_code = status

    asked, failures = [], {"new": None}          # None: it never answered

    async def ask(model, url, timeout):
        asked.append(model)
        if model in failures:
            raise Failed(failures[model])
        return SimpleNamespace(output_text="notes " * 100)

    monkeypatch.setattr(gemini, "_ask", ask)
    monkeypatch.setattr(gemini, "_resting", {})
    assert "notes" in await gemini.video_notes(db, NOW, "u", ["new", "lite"])
    assert asked == ["new", "lite"] and not gemini.under_daily_cap(db, NOW, 1)
    await gemini.video_notes(db, NOW, "u", ["new", "lite"])
    assert asked == ["new", "lite", "lite"]      # the busy one is left alone for a while

    gemini._resting.clear()
    failures.update(new=503, lite=503)           # both busy: fail, and don't use up the daily cap
    with pytest.raises(Failed):
        await gemini.video_notes(db, NOW, "u", ["new", "lite"])
    assert gemini.under_daily_cap(db, NOW, 3)

    gemini._resting.clear()
    failures["new"], asked[:] = 400, []          # a bad request fails the same way everywhere
    with pytest.raises(Failed):
        await gemini.video_notes(db, NOW, "u", ["new", "lite"])
    assert asked == ["new"]

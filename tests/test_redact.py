"""Our keys never reach the logs, Discord or the database, even when an error quotes them."""
import logging
import sys
from types import SimpleNamespace

from bot import market
from bot.config import RedactingFormatter, redact
from bot.main import AssistantBot

KEY = "made-up-key-0123456789"


def error(padding=""):
    return RuntimeError(f"<HttpError 500 when requesting https://example.com/v3/videos?{padding}key={KEY}&alt=json>")


def test_logs_hide_keys_in_messages_and_tracebacks(monkeypatch):
    monkeypatch.setenv("YOUTUBE_API_KEY", KEY)
    try:
        raise error()
    except RuntimeError as e:
        record = logging.LogRecord("bot", logging.ERROR, "f", 1, "failed: %s", (e,), sys.exc_info())
    text = RedactingFormatter("%(message)s").format(record)
    assert KEY not in text and text.count("[YOUTUBE_API_KEY]") == 2 and "Traceback" in text


async def test_posted_errors_hide_keys_even_where_the_text_is_cut(monkeypatch):
    monkeypatch.setenv("YOUTUBE_API_KEY", KEY)
    sent = []

    async def post(key, text):
        sent.append(text)

    for n in range(200, 260):                    # the 300-character cut lands before, inside and after the key
        await AssistantBot.report_error(SimpleNamespace(post=post), "youtube_poll", error("x" * n))
    assert len(sent) == 60 and not any(KEY[:8] in t for t in sent)


async def test_everything_the_bot_posts_is_checked(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", KEY)
    sent = []

    async def send(text, **kw):
        sent.append(text)

    await AssistantBot.post(SimpleNamespace(ch={"logs": SimpleNamespace(send=send)}), "logs", f"oops {KEY}")
    assert sent == ["oops [GEMINI_API_KEY]"]


async def test_saved_errors_hide_keys(db, monkeypatch):
    monkeypatch.setenv("YOUTUBE_API_KEY", KEY)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    db.run("INSERT INTO yt_channels(channel_id, title, is_finance) VALUES('c1', 'Meet Kevin', 1)")
    db.run("INSERT INTO yt_videos(video_id, channel_id, title, url, published_at, discovered_at) VALUES('v1', 'c1', 't', 'u', '', '')")

    def fail(video_id):
        raise error()

    monkeypatch.setattr(market.youtube, "fetch_transcript", fail)
    assert await market._transcript_or_notes(db, SimpleNamespace(), {"video_id": "v1"}, __import__("datetime").datetime.now().astimezone(), False) is None
    saved = db.one("SELECT analysis_error FROM yt_videos")["analysis_error"]
    assert KEY not in saved and "[YOUTUBE_API_KEY]" in saved


def test_short_or_missing_values_leave_text_alone(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test")
    monkeypatch.delenv("YOUTUBE_API_KEY", raising=False)
    assert redact("a test") == "a test"

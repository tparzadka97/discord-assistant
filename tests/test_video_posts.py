"""What a #youtube-feed post looks like and how it gets there."""
import urllib.error
import urllib.request
from types import SimpleNamespace

import discord
import pytest

from bot import cards, main, market
from bot.main import AssistantBot

VIDEO = {"video_id": "abcdefghijk", "title": "Top 5 🚀 stocks", "url": "https://www.youtube.com/watch?v=abcdefghijk", "channel": "Ricky"}
TITLE = "[Top 5]({0}) 🚀 [stocks]({0})".format(VIDEO["url"])  # Discord shows raw code for a link with an emoji in it
PICTURE = "https://i.ytimg.com/vi/abcdefghijk/maxresdefault.jpg"
CONTAINER, ROW, BUTTON, TEXT, GALLERY, LINE = 17, 1, 2, 10, 12, 14


def video_view(*args, **kw):
    return cards.Post(cards=[cards.video_card(*args, **kw)]).layout()


def analysis(*tickers, **more):
    return {"is_market_content": True, "overall_stance": "bullish", "one_liner": "Short.", "summary": "Long.",
            "tickers": [dict(zip(("ticker", "stance", "why"), t)) for t in tickers], **more}


def parts(view):
    [card] = view.to_components()
    assert card["type"] == CONTAINER
    return card, card["components"]


def texts(view):
    return [c["content"] for c in parts(view)[1] if c["type"] == TEXT]


def test_every_stock_with_its_reason_under_its_stance():
    view = video_view(VIDEO, analysis(
        ("$nvda", "Bullish", "Real profits."), ("BTC", "bearish", "Testing $46K."), ("MU", "bullish", ""),
        ("NVDA", "bullish", "Said twice."), ("SPY", "neutral", "Just watching."), overall_stance="mixed"), picture=PICTURE)
    card, items = parts(view)
    assert card["accent_color"] == cards.AMBER
    assert items[0]["type"] == GALLERY and items[0]["items"][0]["media"]["url"] == PICTURE
    assert texts(view) == [f"## {TITLE}\n-# Ricky · Mood: mixed", "Short.",
                           "### 🟢 Bullish", "`NVDA` Real profits.", "`MU`", "### 🔴 Bearish", "`BTC` Testing $46K.",
                           "### 🟡 Mixed", "`SPY` Just watching."]
    assert [c["type"] for c in items].count(LINE) == 4 and items[-1]["type"] == ROW
    assert [b["label"] for b in items[-1]["components"]] == ["Full summary", "Watch"]
    assert items[-1]["components"][0]["custom_id"] == "coach:full:abcdefghijk"


def test_without_a_summary():
    view = video_view(VIDEO, None)
    card, items = parts(view)
    assert card["accent_color"] == cards.GRAY and "Mood" not in texts(view)[0] and texts(view)[1] == market.NO_SUMMARY
    assert [b["label"] for b in items[-1]["components"]] == ["Watch"]
    assert texts(video_view(VIDEO, None, market.SUMMARY_COMING))[1] == market.SUMMARY_COMING


def test_a_video_that_isnt_about_markets():
    view = video_view(VIDEO, analysis(("NVDA", "bullish", "x"), is_market_content=False))
    assert texts(view) == [f"## {TITLE}\n-# Ricky", "Short."]


def test_odd_titles_dont_break_the_link():
    title = texts(video_view({**VIDEO, "title": "[LIVE] *BIG* news] ||now||", "channel": "a_b_c"}, None))[0]
    assert title == f"## [(LIVE) \\*BIG\\* news) \\|\\|now\\|\\|]({VIDEO['url']})\n-# a\\_b\\_c"
    for title, linked in (("Move Coming‼️Get Ready", "[Move Coming](u)‼️[Get Ready](u)"), ("😳‼️", "😳‼️"), ("L’Oréal’s $5 — why?", "[L’Oréal’s $5 — why?](u)")):
        assert cards._title_link(title, "u") == linked


def test_full_summary_has_what_the_card_doesnt():
    card = cards.full_summary_card(VIDEO, analysis(("NVDA", "bullish", "Real profits."), summary="Longer.", key_points=["One.", "Two."]))
    assert card.sections == [["## Full summary\n-# Ricky · Top 5 🚀 stocks", "Longer."], ["### Main points", "- One.\n- Two."]]
    assert len(cards.full_summary_card(VIDEO, analysis(summary="Longer.")).sections) == 1


def test_a_note_after_a_name_is_left_out_if_its_long():
    assert [cards._symbol(s) for s in ("NVDA", "COREWEAVE (CRWV)", "ANTHROPIC (PRIVATE, NO TICKER)", "(" + "x" * 30)] == [
        "NVDA", "COREWEAVE (CRWV)", "ANTHROPIC", "(" + "x" * 19]


@pytest.mark.parametrize("n,why", [(8, "a long reason " * 12), (24, "w" * 5 + " word" * 80), (25, "short"), (60, "a long reason " * 30)])
def test_every_stock_stays_within_discords_limits(n, why):
    video = {**VIDEO, "title": "word " * 60, "channel": "c" * 90}
    tickers = [(f"T{i}", ("bullish", "bearish", "neutral")[i % 3], why) for i in range(n)]
    view = video_view(video, analysis(*tickers, one_liner="o " * 400), picture=PICTURE)
    assert view.content_length() <= 4000 and view.total_children_count <= 40
    shown = "\n".join(texts(view))
    assert all(f"`T{i}` " in shown for i in range(n))


def test_normal_reasons_are_never_cut():
    why = "He made $7,000 overnight buying it when oversold and counts it among real profit-making companies for the long term."
    shown = texts(video_view(VIDEO, analysis(*[(f"T{i}", "bullish", why) for i in range(20)])))
    assert shown[-20:] == [f"`T{i}` {why}" for i in range(20)]


@pytest.mark.parametrize("works", [True, False])
async def test_a_late_summary_replaces_the_post(db, monkeypatch, works):
    db.run("INSERT INTO yt_channels(channel_id, title, is_finance) VALUES('c1', 'Ricky', 1)")
    now = main.datetime(2026, 12, 22, 12, tzinfo=main.timezone.utc)
    db.run("INSERT INTO yt_videos(video_id, channel_id, title, url, published_at, discovered_at, posted, summary_pending, message_id) "
           "VALUES('abcdefghijk', 'c1', 't', 'https://youtu.be/abcdefghijk', ?, ?, 1, 1, 77)", (now.isoformat(), now.isoformat()))
    edits, posts = [], []

    async def edit(**kw):
        if not works:
            raise discord.NotFound(SimpleNamespace(status=404, reason="gone"), "deleted")
        edits.append(kw)

    async def post(key, **kw):
        assert "earlier video" in kw["text"]              # or it looks like the same video twice
        posts.append(cards.Post(cards=[kw["card"]]).layout())

    async def analyze(*a, **kw):
        return analysis(("NVDA", "bullish", "Real profits."))
    monkeypatch.setattr(market, "analyze_video", analyze)
    bot = SimpleNamespace(db=db, cfg=None, now=lambda: now, post=post,
                          ch={"youtube": SimpleNamespace(get_partial_message=lambda i: SimpleNamespace(edit=edit))})
    await AssistantBot.backfill_summaries(bot)
    view = edits[0]["view"] if works else posts[0]
    assert len(edits) + len(posts) == 1 and "`NVDA` Real profits." in texts(view)
    assert not works or (edits[0]["embed"] is None and edits[0]["attachments"] == [])
    assert db.one("SELECT summary_pending FROM yt_videos")["summary_pending"] == 0


def test_thumbnail_url_uses_the_biggest_there_is(monkeypatch):
    monkeypatch.undo()                                    # the real one, without the network
    from bot import youtube
    missing = set()

    class Response:
        def __enter__(self): return self
        def __exit__(self, *a): pass

    def urlopen(request, timeout):
        if request.full_url.rsplit("/", 1)[1] in missing:
            raise urllib.error.HTTPError(request.full_url, 404, "Not Found", {}, None)
        return Response()
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    assert youtube.thumbnail_url("abcdefghijk") == PICTURE
    missing.add("maxresdefault.jpg")
    assert youtube.thumbnail_url("abcdefghijk").endswith("/hq720.jpg")
    missing.add("hq720.jpg")
    assert youtube.thumbnail_url("abcdefghijk").endswith("/mqdefault.jpg")

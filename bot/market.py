"""Daily market brief from finance creators' transcripts."""
from __future__ import annotations

import asyncio
import json
import logging
import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Literal

import anthropic
from pydantic import BaseModel

from . import gemini, llm, youtube
from .config import Config
from .db import DB

log = logging.getLogger(__name__)

DISCLAIMER = "_Summary of what these creators said. Not financial advice._"


class TickerTake(BaseModel):
    ticker: str          # e.g. NVDA, SPY, BTC
    stance: str          # bullish | bearish | neutral
    why: str             # one short sentence


class VideoAnalysis(BaseModel):
    is_market_content: bool
    overall_stance: str  # bullish | bearish | neutral | mixed
    one_liner: str       # the whole video in one plain sentence
    summary: str         # one plain-English paragraph, 3-5 sentences
    tickers: list[TickerTake]
    key_points: list[str]


EXTRACT_PROMPT = """Here is the transcript (or detailed notes) of a YouTube video by "{channel}" titled "{title}".

Extract what the creator actually thinks about the market and specific stocks. Be concrete and plain-English, as if explaining to a busy friend. Ignore sponsor reads, intros, and calls to subscribe.
Leave out all self-promotion: the creator's own courses, paid groups, memberships, newsletters, apps, funds, brokerage or affiliate links, discount codes, sales deadlines, merch and giveaways. Don't mention that these exist, even in passing, and don't count them as key points. If part of the video is a sales pitch, summarize only the market content around it. If the whole video is a pitch with no real market content, set is_market_content to false and make the summary one sentence saying it's promotional with no market information.
- summary: one paragraph of 3-5 short sentences saying what the video actually says, getting straight to the point (their main claim, the reasoning, and any specific stocks, price levels or dates). No hype words, no "in this video". If the title is clickbait, say what's really in it.
- one_liner: their main market takeaway in one plain sentence, under 25 words. This is the headline on the post, so the no-promotion rule applies here too.
- overall_stance: the creator's overall market mood: bullish, bearish, neutral, or mixed.
- tickers: every stock/ETF/crypto they give an opinion on (use ticker symbols), with their stance and, in `why`, one short plain sentence (under 25 words) giving the creator's own reason for that stance: the specific thing they said that makes it bullish, bearish or neutral. Skip passing mentions with no opinion.
- key_points: 2-5 short bullets of their main arguments or calls (price levels, catalysts, dates).
- is_market_content: false if the video isn't really about markets/investing.

Transcript:
{transcript}"""

class BriefPoint(BaseModel):
    lead: str            # 2-4 words
    text: str            # one short sentence


class BriefEvent(BaseModel):
    when: str            # "Tue"
    what: str            # a few words


class BriefTicker(BaseModel):
    names: list[str]     # the tally's names for it, the usual symbol first
    short: str           # the reason in a few words, for the picture
    reason: str          # one sentence, for the full brief


class BriefContent(BaseModel):
    mood: Literal["bullish", "bearish", "mixed", "neutral"]
    headline: str
    points: list[BriefPoint]
    coming_up: list[BriefEvent]
    tickers: list[BriefTicker]
    disagreement: str    # empty if they don't


MAX_POINTS, MAX_EVENTS, MAX_TICKERS = 3, 4, 8

BRIEF_PROMPT = """Write today's market brief from the creator video analyses below (JSON). It goes on a small card the user glances at on their phone, so every word has to earn its place: plain English, no jargon, nothing said twice. Write prices with a dollar sign ("$46K").

- mood: the overall mood across the creators.
- headline: the one thing to know today, in one sentence under 18 words. Don't start with the mood; the card already shows it.
- points: the 3 most useful things they're saying (fewer if there isn't much). lead is 2-4 words naming the point ("Rally could fade"); text is one sentence under 16 words that adds to it. Name the creator only when it's one person's call.
- coming_up: dated events in the next week that they mention, at most 4, soonest first. when is a weekday or date ("Tue", "Jan 6"), what is under 5 words ("Inflation report, GDP"). Empty if there are none.
- tickers: up to 8, the most useful first. Leave out any with nothing worth knowing, like a passing mention. names holds the tally name; if the tally has the same company twice, list both, the usual symbol first. short is why, in under 30 characters ("Could drop to $40K", "Cheap after the selloff"). reason is one sentence under 20 words with the specifics.
- disagreement: one sentence if two creators disagree about something, naming them. Otherwise empty.

The app adds who said what and whether each ticker is bullish or bearish, so leave that out of short and reason. Report only what the creators said: no opinions of your own and no trade recommendations.

Today is {today}.

Ticker tally:
{tally}

Video analyses:
{analyses}"""


# ------------------------------------------------------------ transcript blocks
# YouTube sometimes rate-limits transcript downloads from a home IP for hours.
# While blocked we stop asking (each request extends the block), backing off 2h, 4h, 8h, 12h.
BLOCK_KEY = "yt_transcript_block"
FIRST_PAUSE_HOURS, MAX_PAUSE_HOURS = 2, 12
BLOCKED_PREFIX = "blocked"


def transcript_block(db: DB) -> dict | None:
    return db.get_setting(BLOCK_KEY)


def transcripts_paused(db: DB, now: datetime) -> bool:
    b = transcript_block(db)
    return bool(b) and datetime.fromisoformat(b["until"]) > now


def _note_blocked(db: DB, now: datetime) -> None:
    b = transcript_block(db)
    hours = min(b["hours"] * 2, MAX_PAUSE_HOURS) if b else FIRST_PAUSE_HOURS
    db.set_setting(BLOCK_KEY, {"since": b["since"] if b else now.isoformat(),
                               "until": (now + timedelta(hours=hours)).isoformat(), "hours": hours})


def _note_unblocked(db: DB) -> None:
    db.run("DELETE FROM settings WHERE key = ?", (BLOCK_KEY,))


def was_blocked(db: DB, video_id: str) -> bool:
    row = db.one("SELECT analysis_error FROM yt_videos WHERE video_id = ?", (video_id,))
    return bool(row and (row["analysis_error"] or "").startswith(BLOCKED_PREFIX))


async def _transcript_or_notes(db: DB, cfg: Config, video: dict, now: datetime, fallback_for_missing: bool) -> str | None:
    """YouTube captions if we can get them, else Gemini's notes on the video (if a Gemini key is set).
    Records why in analysis_error and returns None when neither works."""
    vid = video["video_id"]

    def fail(err: str) -> None:
        db.run("UPDATE yt_videos SET analysis_error = ? WHERE video_id = ?", (err[:500], vid))

    blocked = transcripts_paused(db, now)
    err = f"{BLOCKED_PREFIX}: paused until {transcript_block(db)['until']}" if blocked else ""
    if not blocked:
        try:
            transcript = await asyncio.to_thread(youtube.fetch_transcript, vid)
            _note_unblocked(db)
            return transcript
        except youtube.TranscriptBlocked as e:
            _note_blocked(db, now)
            blocked, err = True, f"{BLOCKED_PREFIX}: {e}"
            log.warning("YouTube is blocking transcript downloads (%s); pausing until %s", e, transcript_block(db)["until"])
        except Exception as e:
            err = f"transcript: {e}"
            log.warning("No transcript for %s: %s", vid, str(e).strip().splitlines()[-1] if str(e).strip() else e)

    gem = getattr(cfg, "raw", {}).get("gemini", {})
    if (gemini.available() and (blocked or fallback_for_missing)
            and gemini.under_daily_cap(db, now, gem.get("daily_cap", gemini.DEFAULT_DAILY_CAP))):
        try:
            url = video.get("url") or f"https://www.youtube.com/watch?v={vid}"
            notes = await gemini.video_notes(db, now, url, gem.get("model", gemini.DEFAULT_MODEL))
            log.info("Used Gemini notes for %s", vid)
            return notes
        except Exception as e:
            log.warning("Gemini fallback failed for %s: %s", vid, str(e)[:300])
            err += f" | gemini: {e}"
    fail(err)
    return None


async def analyze_video(db: DB, cfg: Config, video: dict, now: datetime | None = None,
                        fallback_for_missing: bool = True) -> dict | None:
    """fallback_for_missing: when captions just aren't there (not a block), may we use Gemini?
    Callers pass False for fresh uploads, whose captions usually appear within the hour."""
    now = now or datetime.now(cfg.tz)
    transcript = await _transcript_or_notes(db, cfg, video, now, fallback_for_missing)
    if transcript is None:
        return None
    resp = await llm.client().messages.parse(
        model=cfg.fast_model,
        max_tokens=4000,
        output_config={"effort": "low"},
        messages=[{"role": "user", "content": EXTRACT_PROMPT.format(
            channel=video["channel"], title=video["title"], transcript=transcript)}],
        output_format=VideoAnalysis,
    )
    analysis = resp.parsed_output.model_dump()
    db.run("UPDATE yt_videos SET analysis = ?, analysis_error = NULL WHERE video_id = ?",
           (json.dumps(analysis), video["video_id"]))
    return analysis


def tally_tickers(items: list[dict]) -> dict[str, dict]:
    """items: [{channel, analysis}] -> {TICKER: {bullish, bearish, neutral, creators}}"""
    out: dict[str, dict] = defaultdict(lambda: {"bullish": 0, "bearish": 0, "neutral": 0, "creators": []})
    for it in items:
        seen = set()
        for t in it["analysis"].get("tickers", []):
            sym = t["ticker"].upper().lstrip("$")
            if sym in seen:
                continue
            seen.add(sym)
            stance = t["stance"].lower() if t["stance"].lower() in ("bullish", "bearish", "neutral") else "neutral"
            out[sym][stance] += 1
            out[sym]["creators"].append(it["channel"])
    return dict(sorted(out.items(), key=lambda kv: -len(kv[1]["creators"])))


def finance_videos_since(db: DB, since: datetime) -> list[dict]:
    rows = db.q(
        "SELECT v.video_id, v.title, v.url, v.analysis, c.title AS channel FROM yt_videos v "
        "JOIN yt_channels c ON c.channel_id = v.channel_id "
        "WHERE c.is_finance = 1 AND v.published_at >= ? ORDER BY v.published_at",
        (since.astimezone(timezone.utc).isoformat(),),
    )
    return [dict(r) for r in rows]


def _stance(counts: dict) -> str:
    if counts["bullish"] and counts["bearish"]:
        return "mixed"
    return "bullish" if counts["bullish"] else "bearish" if counts["bearish"] else "neutral"


def _brief_tickers(picked: list[dict], tally: dict[str, dict]) -> list[dict]:
    """Add who and which way from the tally, so the model can't get those wrong."""
    out, used = [], set()
    for t in picked:
        names = [n for n in dict.fromkeys(n.upper().lstrip("$") for n in t["names"]) if n in tally and n not in used]
        if not names:
            continue
        used.update(names)
        rows = [tally[n] for n in names]
        out.append({"symbol": names[0], "short": t["short"].strip().rstrip("."), "reason": t["reason"].strip(),
                    "stance": _stance({k: sum(r[k] for r in rows) for k in ("bullish", "bearish", "neutral")}),
                    "creators": list(dict.fromkeys(c for r in rows for c in r["creators"]))})
    return out[:MAX_TICKERS]


async def build_brief(db: DB, cfg: Config, now: datetime, hours: int = 24) -> dict | str:
    """What the brief card shows, or a sentence when there's nothing to show."""
    videos = finance_videos_since(db, now - timedelta(hours=hours))
    if not videos:
        return "No new videos from your finance creators in the last 24 hours."
    items, skipped = [], []
    for v in videos:
        a = json.loads(v["analysis"]) if v["analysis"] else await analyze_video(db, cfg, v)
        if a and a.get("is_market_content"):
            items.append({"channel": v["channel"], "title": v["title"], "url": v["url"], "analysis": a})
        elif a is None:
            skipped.append(v["title"])
    if not items:
        return "No market videos with transcripts in the last 24 hours." + (
            f" No transcript yet for: {', '.join(skipped)}." if skipped else "")

    tally = tally_tickers(items)
    prompt = BRIEF_PROMPT.format(today=f"{now:%A, %B %-d}", tally=json.dumps(tally, indent=1), analyses=json.dumps(items, indent=1))
    for _ in range(2):
        resp = await llm.create(
            cfg.main_model, effort="medium", max_tokens=8000, messages=[{"role": "user", "content": prompt}],
            output_config={"format": {"type": "json_schema", "schema": anthropic.transform_schema(BriefContent)}},
        )
        if resp.stop_reason == "end_turn":
            break
    else:
        raise RuntimeError(f"the brief didn't finish ({resp.stop_reason})")
    brief = BriefContent.model_validate_json(llm.text_of(resp)).model_dump()
    brief |= {"date": now.date().isoformat(), "points": brief["points"][:MAX_POINTS], "coming_up": brief["coming_up"][:MAX_EVENTS],
              "tickers": _brief_tickers(brief["tickers"], tally),
              "videos": [{k: it[k] for k in ("channel", "title", "url")} for it in items]}
    db.run("INSERT INTO briefs(date, content) VALUES(?, ?) ON CONFLICT(date) DO UPDATE SET content = excluded.content",
           (brief["date"], brief_text(brief)))
    return brief


def brief_text(b: dict) -> str:
    """The whole brief in words: behind the card's button, and what the chat assistant reads."""
    parts = [f"{STANCE_EMOJI[b['mood']]} **{b['mood'].capitalize()}.** {b['headline']}",
             "\n".join(f"**{p['lead'].rstrip('.:')}.** {p['text']}" for p in b["points"])]
    if b["tickers"]:
        parts.append("**Why, stock by stock**\n" + "\n".join(
            f"{STANCE_EMOJI[t['stance']]} **{t['symbol']}** {t['reason']} _({', '.join(t['creators'])})_" for t in b["tickers"]))
    if b["disagreement"].strip():
        parts.append(f"**Where they disagree**\n{b['disagreement']}")
    if b["coming_up"]:
        parts.append("**Coming up**\n" + "\n".join(f"{e['when']}: {e['what']}" for e in b["coming_up"]))
    parts.append("**Videos**\n" + "\n".join(f"[{v['title'][:80]}](<{v['url']}>) · {v['channel']}" for v in b["videos"]))
    parts.append(DISCLAIMER)
    return "\n\n".join(p for p in parts if p)


# ------------------------------------------------------------ per-video posts
STANCE_EMOJI = {"bullish": "🟢", "bearish": "🔴", "neutral": "⚪", "mixed": "🟡"}


def videos_awaiting_summary(db: DB, since: datetime) -> list[dict]:
    """Posted while transcripts were blocked; summary to be filled in. Older ones are given up on."""
    db.run("UPDATE yt_videos SET summary_pending = 0 WHERE summary_pending = 1 AND discovered_at < ?",
           (since.isoformat(),))
    rows = db.q(
        "SELECT v.video_id, v.title, v.url, v.message_id, c.title AS channel, c.is_finance "
        "FROM yt_videos v JOIN yt_channels c ON c.channel_id = v.channel_id "
        "WHERE v.summary_pending = 1 ORDER BY v.published_at",
    )
    return [dict(r) for r in rows]


def pending_videos(db: DB, hours: int = 24) -> list[dict]:
    rows = db.q(
        "SELECT v.video_id, v.title, v.url, v.analysis, v.discovered_at, c.title AS channel, c.is_finance "
        "FROM yt_videos v JOIN yt_channels c ON c.channel_id = v.channel_id "
        "WHERE v.posted = 0 ORDER BY v.published_at",
    )
    return [dict(r) for r in rows]


SUMMARY_COMING = "_(YouTube is temporarily blocking transcript downloads. I'll add the summary here once it clears.)_"


NO_SUMMARY = "_(No transcript available, so no summary.)_"


def format_video_post(video: dict, analysis: dict | None, summary_coming: bool = False) -> str:
    tag = "💰 " if video.get("is_finance") else ""
    head = f"{tag}**{video['channel']}** · {video['title']}"
    if not analysis:
        note = SUMMARY_COMING if summary_coming else NO_SUMMARY
        return f"{head}\n{note}\n{video['url']}"
    lines = [head, analysis.get("summary") or analysis.get("one_liner", "")]
    if analysis.get("is_market_content"):
        stance = (analysis.get("overall_stance") or "").lower()
        mood = f"Mood: {stance.capitalize()} {STANCE_EMOJI.get(stance, '')}".strip()
        lines.append(f"📊 {mood}")
        for t in analysis.get("tickers", [])[:8]:
            why = (t.get("why") or "").strip()
            lines.append(f"{STANCE_EMOJI.get(t['stance'].lower(), '⚪')} **{t['ticker'].upper().lstrip('$')}**"
                         + (f": {why[:200]}" if why else ""))
    lines.append(video["url"])
    return "\n".join(lines)


VIDEO_ID_RE = re.compile(r"(?:v=|youtu\.be/|/shorts/|/live/|/embed/)([A-Za-z0-9_-]{11})|^([A-Za-z0-9_-]{11})$")


def extract_video_id(url_or_id: str) -> str | None:
    m = VIDEO_ID_RE.search(url_or_id.strip())
    return (m.group(1) or m.group(2)) if m else None


async def summarize_any(db: DB, cfg: Config, url_or_id: str) -> dict:
    """For the chat agent: summarize any YouTube video, reusing stored analyses."""
    vid = extract_video_id(url_or_id)
    if not vid:
        return {"error": "That doesn't look like a YouTube link"}
    row = db.one("SELECT v.video_id, v.title, v.url, v.analysis, c.title AS channel FROM yt_videos v "
                 "LEFT JOIN yt_channels c ON c.channel_id = v.channel_id WHERE v.video_id = ?", (vid,))
    if row and row["analysis"]:
        return {"channel": row["channel"], "title": row["title"], "url": row["url"], **json.loads(row["analysis"])}
    meta = row and {"channel": row["channel"] or "", "title": row["title"]}
    if not meta:
        try:
            meta = await asyncio.to_thread(youtube.video_meta, vid)
        except Exception:
            meta = {"channel": "unknown", "title": "unknown"}
    video = {"video_id": vid, "url": f"https://www.youtube.com/watch?v={vid}", **meta}
    analysis = await analyze_video(db, cfg, video)
    if analysis is None:
        if transcript_block(db):
            return {"error": "YouTube is temporarily blocking transcript downloads from this Mac. "
                             "Try again in a few hours.", **video}
        return {"error": "No transcript available for that video (captions may not be ready yet)", **video}
    return {**video, **analysis}


def recent_video_summaries(db: DB, now: datetime, hours: int = 48, channel: str | None = None) -> list[dict]:
    sql = ("SELECT v.title, v.url, v.published_at, v.analysis, c.title AS channel FROM yt_videos v "
           "JOIN yt_channels c ON c.channel_id = v.channel_id WHERE c.is_finance = 1 AND v.published_at >= ?")
    params: list = [(now - timedelta(hours=hours)).astimezone(timezone.utc).isoformat()]
    if channel:
        sql += " AND c.title LIKE ?"
        params.append(f"%{channel}%")
    out = []
    for r in db.q(sql + " ORDER BY v.published_at DESC", tuple(params)):
        a = json.loads(r["analysis"]) if r["analysis"] else None
        out.append({"channel": r["channel"], "title": r["title"], "url": r["url"], "published_at": r["published_at"],
                    "summary": a.get("summary") or a.get("one_liner") if a else "(not summarized yet)",
                    "stance": a.get("overall_stance") if a else None,
                    "tickers": a.get("tickers") if a else None})
    return out

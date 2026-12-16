"""Fallback for when YouTube won't give us a transcript.

Gemini can take a public YouTube link and process the video on Google's side, so nothing is
downloaded from this Mac and YouTube's transcript rate limit doesn't apply. We ask it for
detailed notes, then feed those to the normal Claude summary step in place of a transcript.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime

from .db import DB

log = logging.getLogger(__name__)

DEFAULT_MODEL = "gemini-3.8-flash"
DEFAULT_DAILY_CAP = 30
COUNT_KEY = "gemini_calls"
NOTES_HEADER = "[Detailed notes of the video made by listening to it, not a word-for-word transcript]\n"

NOTES_PROMPT = """Listen to this video and write detailed notes of what the speaker actually says.
Cover, in the order said: every claim about the market or economy and the reasoning behind it, every stock, ETF or crypto mentioned with the speaker's opinion on it, and any price levels, dates, numbers and predictions.
Only include what is said in the video. Skip sponsor reads, intros and requests to subscribe. Also skip all self-promotion: the speaker's own courses, paid groups, memberships, newsletters, apps, affiliate links, discount codes and giveaways.
Plain text, roughly 600 to 1,200 words. If the video isn't about markets or investing, say so and describe what it covers instead."""


def available() -> bool:
    return bool(os.environ.get("GEMINI_API_KEY"))


def under_daily_cap(db: DB, now: datetime, cap: int) -> bool:
    c = db.get_setting(COUNT_KEY) or {}
    return c.get("date") != now.date().isoformat() or c.get("n", 0) < cap


def _count_call(db: DB, now: datetime) -> None:
    c = db.get_setting(COUNT_KEY) or {}
    today = now.date().isoformat()
    db.set_setting(COUNT_KEY, {"date": today, "n": (c.get("n", 0) if c.get("date") == today else 0) + 1})


async def video_notes(db: DB, now: datetime, url: str, model: str = DEFAULT_MODEL) -> str:
    """Notes on a public YouTube video. Raises on any failure."""
    from google import genai

    _count_call(db, now)
    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    interaction = await client.aio.interactions.create(
        model=model,
        store=False,
        input=[{"type": "text", "text": NOTES_PROMPT}, {"type": "video", "uri": url}],
        timeout=600,
    )
    text = (interaction.output_text or "").strip()
    if len(text) < 200:
        raise RuntimeError("Gemini returned no usable notes")
    return NOTES_HEADER + text

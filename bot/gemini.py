"""Fallback for when YouTube won't give us a transcript.

Gemini can take a public YouTube link and process the video on Google's side, so nothing is
downloaded from this Mac and YouTube's transcript rate limit doesn't apply. We ask it for
detailed notes, then feed those to the normal Claude summary step in place of a transcript.
"""
from __future__ import annotations

import logging
import os
import time
from datetime import datetime

from .db import DB

log = logging.getLogger(__name__)

DEFAULT_MODEL = "gemini-3.8-flash"
DEFAULT_BACKUP = "gemini-3.5-flash-lite"
BUSY = {408, 429, 500, 502, 503, 504}  # this model can't answer right now; another one may
REST_SECONDS = 30 * 60
_resting: dict[str, float] = {}  # busy model -> when to try it again, so a batch of videos doesn't wait on it each time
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


async def _ask(model: str, url: str, timeout: int):
    from google import genai
    from google.genai import types

    # One attempt: by default the library retries a busy model quietly, when another model could answer at once.
    once = types.HttpOptions(retry_options=types.HttpRetryOptions(attempts=1))
    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"], http_options=once)
    return await client.aio.interactions.create(
        model=model,
        store=False,
        input=[{"type": "text", "text": NOTES_PROMPT}, {"type": "video", "uri": url}],
        timeout=timeout,
    )


async def video_notes(db: DB, now: datetime, url: str, models: list[str]) -> str:
    """Notes on a public YouTube video, from the first model that isn't too busy. Raises on any failure."""
    models = [m for m in models if time.monotonic() >= _resting.get(m, 0)] or models[-1:]
    for i, model in enumerate(models, 1):
        last = i == len(models)
        try:
            interaction = await _ask(model, url, timeout=300 if last else 90)
            break
        except Exception as e:
            status = getattr(e, "status_code", None)  # None: no answer at all, which overloaded models also do
            if last or (status is not None and status not in BUSY):
                raise
            _resting[model] = time.monotonic() + REST_SECONDS
            log.info("%s is busy (%s); trying %s", model, status or "no answer", models[i])
    _count_call(db, now)  # only videos Gemini actually processed count toward the daily cap
    text = (interaction.output_text or "").strip()
    if len(text) < 200:
        raise RuntimeError("Gemini returned no usable notes")
    return NOTES_HEADER + text

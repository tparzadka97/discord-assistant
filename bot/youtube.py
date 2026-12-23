"""YouTube: sync subscriptions (Data API, OAuth), detect uploads (free RSS), fetch transcripts."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import feedparser

from . import llm
from .config import ROOT
from .db import DB

log = logging.getLogger(__name__)

SCOPES = ["https://www.googleapis.com/auth/youtube.readonly"]
TOKEN_PATH = ROOT / "data" / "youtube_token.json"
CLIENT_SECRET_PATH = ROOT / "client_secret.json"
RSS = "https://www.youtube.com/feeds/videos.xml?channel_id={}"


# ------------------------------------------------------------ OAuth / subscriptions
class YouTubeAuthError(RuntimeError):
    """Sign-in missing or expired (Google expires it every 7 days while the app is in Testing)."""


SIGN_IN_AGAIN = ("🔑 YouTube sign-in has expired (Google does this every 7 days for apps in Testing). "
                 "New uploads and the market brief still work; only the subscription re-sync is paused. "
                 "To refresh it, run in Terminal: `cd ~/discord-assistant && .venv/bin/python scripts/youtube_auth.py`")


def load_credentials():
    from google.auth.exceptions import RefreshError
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    if not TOKEN_PATH.exists():
        raise YouTubeAuthError("YouTube not authorized yet. Run: .venv/bin/python scripts/youtube_auth.py")
    creds = Credentials.from_authorized_user_file(str(TOKEN_PATH), SCOPES)
    if creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
        except RefreshError as e:
            raise YouTubeAuthError(SIGN_IN_AGAIN) from e
        TOKEN_PATH.write_text(creds.to_json())
    return creds


def run_oauth_flow() -> None:
    """One-time interactive sign-in (scripts/youtube_auth.py)."""
    from google_auth_oauthlib.flow import InstalledAppFlow

    flow = InstalledAppFlow.from_client_secrets_file(str(CLIENT_SECRET_PATH), SCOPES)
    creds = flow.run_local_server(port=0)
    TOKEN_PATH.parent.mkdir(parents=True, exist_ok=True)
    TOKEN_PATH.write_text(creds.to_json())


def fetch_subscriptions() -> list[dict]:
    from googleapiclient.discovery import build

    creds = load_credentials()
    yt = build("youtube", "v3", credentials=creds, cache_discovery=False)
    subs, token = [], None
    while True:
        resp = yt.subscriptions().list(part="snippet", mine=True, maxResults=50, pageToken=token).execute()
        for item in resp.get("items", []):
            sn = item["snippet"]
            subs.append({
                "channel_id": sn["resourceId"]["channelId"],
                "title": sn["title"],
                "description": (sn.get("description") or "")[:300],
            })
        token = resp.get("nextPageToken")
        if not token:
            return subs


def upsert_channels(db: DB, subs: list[dict]) -> list[dict]:
    """Returns channels that are new since the last sync."""
    known = {r["channel_id"] for r in db.q("SELECT channel_id FROM yt_channels")}
    current = {s["channel_id"] for s in subs}
    new = [s for s in subs if s["channel_id"] not in known]
    for s in subs:
        db.run(
            "INSERT INTO yt_channels(channel_id, title, description) VALUES(?,?,?) "
            "ON CONFLICT(channel_id) DO UPDATE SET title = excluded.title, description = excluded.description, active = 1",
            (s["channel_id"], s["title"], s["description"]),
        )
    for cid in known - current:
        db.run("UPDATE yt_channels SET active = 0 WHERE channel_id = ?", (cid,))
    return new


async def classify_finance(db: DB, model: str, channels: list[dict]) -> list[str]:
    """Ask a small model which channels are stock/investing educators. Marks them and returns titles."""
    ids: set[str] = set()
    for i in range(0, len(channels), 150):
        batch = channels[i:i + 150]
        listing = "\n".join(f"{c['channel_id']} | {c['title']} | {(c['description'] or '')[:150]}" for c in batch)
        resp = await llm.create(
            model, effort="low", max_tokens=8000,
            messages=[{"role": "user", "content":
                       "Which of these YouTube channels are mainly about the stock market, investing, trading, "
                       "or market news/commentary (e.g. Meet Kevin, Ricky Gutierrez, Financial Education)? "
                       "Exclude general personal-finance lifestyle, business/entrepreneur, real-estate-only "
                       "and tech channels. Reply with JSON only.\n\n" + listing}],
            output_config={"format": {"type": "json_schema", "schema": {
                "type": "object",
                "properties": {"finance_channel_ids": {"type": "array", "items": {"type": "string"}}},
                "required": ["finance_channel_ids"], "additionalProperties": False}}},
        )
        ids |= set(json.loads(llm.text_of(resp))["finance_channel_ids"])
    titles = []
    for c in channels:
        if c["channel_id"] in ids:
            db.run("UPDATE yt_channels SET is_finance = 1 WHERE channel_id = ? AND finance_reviewed = 0", (c["channel_id"],))
            titles.append(c["title"])
    return titles


# ------------------------------------------------------------ uploads
# Primary: YouTube Data API (reliable; ~1 quota unit per channel per check, free quota is 10,000/day).
# Uses YOUTUBE_API_KEY if set (never expires), otherwise your OAuth sign-in.
# Fallback: public RSS feeds, which YouTube intermittently returns 404 for.

def _api_client():
    from googleapiclient.discovery import build

    key = os.environ.get("YOUTUBE_API_KEY", "").strip()
    if key:
        return build("youtube", "v3", developerKey=key, cache_discovery=False)
    return build("youtube", "v3", credentials=load_credentials(), cache_discovery=False)


def parse_duration(iso: str) -> int:
    """ISO-8601 duration like PT1H2M3S -> seconds."""
    m = re.fullmatch(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", iso or "")
    if not m:
        return 0
    d, h, mi, s = (int(x or 0) for x in m.groups())
    return d * 86400 + h * 3600 + mi * 60 + s


def _fetch_uploads_api(channels: list) -> dict[str, list[dict]]:
    yt = _api_client()
    out: dict[str, list[dict]] = {}
    for ch in channels:
        cid = ch["channel_id"]
        try:
            resp = yt.playlistItems().list(part="snippet,contentDetails", playlistId="UU" + cid[2:],
                                           maxResults=10).execute()
        except Exception as e:
            log.warning("API uploads failed for %s: %s", ch["title"], e)
            continue
        vids = []
        for it in resp.get("items", []):
            vid = it["contentDetails"]["videoId"]
            vids.append({
                "video_id": vid,
                "title": it["snippet"].get("title", ""),
                "url": f"https://www.youtube.com/watch?v={vid}",
                "published_at": it["contentDetails"].get("videoPublishedAt") or it["snippet"].get("publishedAt", ""),
                "is_short": False,
            })
        out[cid] = vids
    return out


def _mark_shorts_and_streams(videos: list[dict]) -> None:
    """Shorts are videos of 3 minutes or less. Only livestreams (upcoming, live or finished) and premieres
    have liveStreamingDetails. One API call per 50 videos."""
    if not videos:
        return
    yt = _api_client()
    for i in range(0, len(videos), 50):
        batch = videos[i:i + 50]
        resp = yt.videos().list(part="contentDetails,liveStreamingDetails", id=",".join(v["video_id"] for v in batch)).execute()
        durations = {it["id"]: parse_duration(it["contentDetails"].get("duration", "")) for it in resp.get("items", [])}
        streams = {it["id"] for it in resp.get("items", []) if "liveStreamingDetails" in it}
        for v in batch:
            secs = durations.get(v["video_id"])
            v["is_short"] = secs is not None and 0 < secs <= 180
            v["is_stream"] = v["video_id"] in streams


def _parse_feed(channel_id: str) -> list[dict]:
    feed = feedparser.parse(RSS.format(channel_id))
    out = []
    for e in feed.entries:
        vid = e.get("yt_videoid")
        if not vid:
            continue
        out.append({
            "video_id": vid,
            "title": e.get("title", ""),
            "url": e.get("link", f"https://www.youtube.com/watch?v={vid}"),
            "published_at": e.get("published", ""),
            "is_short": "/shorts/" in e.get("link", ""),
        })
    return out


def _fetch_uploads_rss(channels: list) -> dict[str, list[dict]]:
    out = {}
    for ch in channels:
        try:
            out[ch["channel_id"]] = _parse_feed(ch["channel_id"])
        except Exception:
            log.exception("RSS failed for %s", ch["title"])
    return out


def _fetch_uploads(channels: list) -> tuple[dict[str, list[dict]], bool]:
    """Returns (uploads by channel, used_api)."""
    try:
        return _fetch_uploads_api(channels), True
    except YouTubeAuthError:
        log.warning("No YouTube API access; falling back to RSS")
        return _fetch_uploads_rss(channels), False


async def poll_new_videos(db: DB, now: datetime, first_run_lookback_hours: int = 24,
                          finance_only: bool = True) -> list[dict]:
    """Checks active channels for uploads; stores and returns videos not seen before.
    Videos older than the lookback window are stored as already-posted so the first run doesn't spam."""
    sql = "SELECT channel_id, title, is_finance FROM yt_channels WHERE active = 1"
    channels = db.q(sql + (" AND is_finance = 1" if finance_only else ""))
    if not channels:
        return []
    uploads, used_api = await asyncio.to_thread(_fetch_uploads, channels)
    cutoff = now.astimezone(timezone.utc) - timedelta(hours=first_run_lookback_hours)
    new = []
    for ch in channels:
        for e in uploads.get(ch["channel_id"], []):
            if db.one("SELECT 1 FROM yt_videos WHERE video_id = ?", (e["video_id"],)):
                continue
            try:
                published = datetime.fromisoformat(e["published_at"])
            except ValueError:
                published = now
            stale = published < cutoff
            db.run(
                "INSERT INTO yt_videos(video_id, channel_id, title, url, published_at, discovered_at, posted) "
                "VALUES(?,?,?,?,?,?,?)",
                (e["video_id"], ch["channel_id"], e["title"], e["url"], published.astimezone(timezone.utc).isoformat(),
                 now.isoformat(timespec="seconds"), int(stale)),
            )
            if not stale:
                new.append({**e, "channel": ch["title"], "is_finance": bool(ch["is_finance"])})
    if used_api and new:
        try:
            await asyncio.to_thread(_mark_shorts_and_streams, new)
        except Exception:
            log.exception("could not check which videos are Shorts or streams")
    return new


# ------------------------------------------------------------ transcripts
class TranscriptBlocked(Exception):
    """YouTube is refusing transcript requests from this IP (rate limit). Temporary."""


def fetch_transcript(video_id: str) -> str:
    from youtube_transcript_api import RequestBlocked, YouTubeTranscriptApi

    try:
        fetched = YouTubeTranscriptApi().fetch(video_id, languages=["en", "en-US", "en-GB"])
    except RequestBlocked as e:
        raise TranscriptBlocked(type(e).__name__) from e
    return " ".join(s.text for s in fetched).replace("\n", " ")


def video_meta(video_id: str) -> dict:
    resp = _api_client().videos().list(part="snippet", id=video_id).execute()
    items = resp.get("items", [])
    if not items:
        return {"channel": "unknown", "title": "unknown"}
    sn = items[0]["snippet"]
    return {"channel": sn.get("channelTitle", ""), "title": sn.get("title", "")}


def thumbnail_url(video_id: str) -> str:
    """The biggest widescreen picture the video has. The last one always exists, but it's small."""
    base = f"https://i.ytimg.com/vi/{video_id}"
    for name in ("maxresdefault", "hq720"):
        try:
            with urllib.request.urlopen(urllib.request.Request(f"{base}/{name}.jpg", method="HEAD"), timeout=8):
                return f"{base}/{name}.jpg"
        except OSError as e:
            log.info("no %s picture for %s: %s", name, video_id, e)
    return f"{base}/mqdefault.jpg"

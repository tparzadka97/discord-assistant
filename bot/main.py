"""Entry point: python -m bot.main"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler

import discord
from discord import app_commands

from . import charts, fitness, gemini, market, nutrition, youtube
from .agent import Agent
from .config import ROOT, Config, load_config
from .db import DB
from .scheduler import WEEKDAYS, Job, Scheduler, fmt_time, parse_time

log = logging.getLogger("assistant")
MAX_MSG = 1990
IMAGE_TYPES = {"image/jpeg", "image/png", "image/gif", "image/webp"}


def chunks(text: str, size: int = MAX_MSG) -> list[str]:
    out = []
    while len(text) > size:
        cut = text.rfind("\n", 0, size)
        cut = cut if cut > size // 2 else size
        out.append(text[:cut])
        text = text[cut:].lstrip("\n")
    return out + ([text] if text else [])


class AssistantBot(discord.Client):
    def __init__(self, cfg: Config):
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(intents=intents)
        self.cfg = cfg
        self.db = DB(cfg.db_path)
        self.agent = Agent(cfg, self.db)
        self.tree = app_commands.CommandTree(self)
        self.sched = Scheduler(self.db, cfg.tz, on_error=self.report_error)
        self.ch: dict[str, discord.TextChannel] = {}
        self._started = False
        self._handling: set[int] = set()       # message ids being answered right now
        self._catchup_lock = asyncio.Lock()
        self._register_jobs()
        self._register_commands()

    # ------------------------------------------------------------ setup
    def now(self) -> datetime:
        return datetime.now(self.cfg.tz)

    def _register_jobs(self) -> None:
        s = self.cfg.schedule
        add = self.sched.add
        add(Job("morning_checkin", self.job_morning_checkin, at=s["morning_checkin"], grace=timedelta(hours=2)))
        add(Job("market_brief", self.job_market_brief, at=s["market_brief"], grace=timedelta(hours=8)))
        for t in s["calorie_reminders"]:
            h, m = parse_time(t)
            add(Job(f"calorie_reminder_{h:02d}{m:02d}", self.job_calorie_reminder, at=t,
                    grace=timedelta(minutes=45)))
        wr = s["weekly_report"]
        add(Job("weekly_report", self.job_weekly_report, at=wr["time"], weekday=WEEKDAYS[wr["day"]],
                grace=timedelta(hours=12)))
        ss = s["subscription_sync"]
        add(Job("subscription_sync", self.job_subscription_sync, at=ss["time"], weekday=WEEKDAYS[ss["day"]],
                grace=timedelta(hours=24)))
        add(Job("youtube_poll", self.job_youtube_poll, every_minutes=s["youtube_poll_minutes"]))

    def _register_commands(self) -> None:
        choices = [app_commands.Choice(name=n, value=n) for n in self.sched.jobs]

        @self.tree.command(name="test-job", description="Run a scheduled job right now")
        @app_commands.choices(job=choices)
        async def test_job(inter: discord.Interaction, job: app_commands.Choice[str]):
            if inter.user.id != self.cfg.owner_id:
                return await inter.response.send_message("Not for you.", ephemeral=True)
            await inter.response.send_message(f"Running `{job.value}`…", ephemeral=True)
            await self.sched.run_job(self.sched.jobs[job.value])

        @self.tree.command(name="today", description="Today's calories, protein and weigh-in")
        async def today(inter: discord.Interaction):
            if inter.user.id != self.cfg.owner_id:
                return await inter.response.send_message("Not for you.", ephemeral=True)
            d = self.now().date().isoformat()
            s = nutrition.day_summary(self.db, d, self.cfg.defaults)
            t = s["totals"]
            w = self.db.one("SELECT weight, unit FROM weights WHERE date = ?", (d,))
            msg = (f"**Today** · {t['calories']}/{s['calorie_goal']} cal ({s['calories_remaining']} left) · "
                   f"{t['protein']}/{s['protein_goal']}g protein"
                   + (f" · ⚖️ {w['weight']:g} {w['unit']}" if w else " · no weigh-in yet"))
            await inter.response.send_message(msg)

    async def setup_hook(self) -> None:
        guild = discord.Object(id=self.cfg.guild_id)
        self.tree.copy_global_to(guild=guild)
        await self.tree.sync(guild=guild)

    async def on_ready(self) -> None:
        log.info("Logged in as %s", self.user)
        guild = self.get_guild(self.cfg.guild_id)
        if guild is None:
            log.error("Bot is not in guild %s. Check DISCORD_GUILD_ID and the invite.", self.cfg.guild_id)
            return
        # Ask Discord for the channel list instead of trusting the cache: right after a fresh login the
        # guild can still be unavailable with an empty cache, which once made every channel look missing
        # and got all of them created a second time.
        try:
            existing = [c for c in await guild.fetch_channels() if isinstance(c, discord.TextChannel)]
        except discord.HTTPException as e:
            log.warning("can't list channels (%s); keeping the ones already known", e)
            existing = None
        for key, name in self.cfg.channels.items():
            if existing is None:
                continue
            # oldest first, so if duplicates exist the original channel wins
            ch = min((c for c in existing if c.name == name), key=lambda c: c.id, default=None)
            if ch is None:
                ch = await guild.create_text_channel(name)
                log.info("Created #%s", name)
            self.ch[key] = ch
        asyncio.create_task(self.catch_up())
        if self._started:  # on_ready fires again after reconnects
            return
        self._started = True
        await self.post("logs", f"✅ Online at {self.now():%a} {fmt_time(self.now())} ET")
        if not self.db.one("SELECT 1 FROM yt_channels") and youtube.TOKEN_PATH.exists():
            asyncio.create_task(self.sched.run_job(self.sched.jobs["subscription_sync"]))
        asyncio.create_task(self.sched.loop())

    # ------------------------------------------------------------ messaging
    async def post(self, key: str, text: str, file: discord.File | None = None) -> discord.Message | None:
        ch = self.ch.get(key)
        if ch is None:
            log.warning("channel %s not ready: %s", key, text[:80])
            return None
        parts = chunks(text)
        msg = None
        for i, part in enumerate(parts):
            msg = await ch.send(part, file=file if i == len(parts) - 1 else None)
        return msg

    async def report_error(self, where: str, e: Exception) -> None:
        await self.post("logs", f"⚠️ `{where}` failed: `{type(e).__name__}: {str(e)[:300]}`")

    def _is_for_me(self, msg: discord.Message) -> bool:
        if msg.author.bot or msg.author.id != self.cfg.owner_id or msg.guild is None:
            return False
        return msg.guild.id == self.cfg.guild_id and msg.channel.id != getattr(self.ch.get("logs"), "id", None)

    async def on_message(self, msg: discord.Message) -> None:
        if self._is_for_me(msg):
            await self.handle_message(msg)

    async def handle_message(self, msg: discord.Message, missed: bool = False) -> None:
        if msg.id in self._handling:
            return
        self._handling.add(msg.id)
        images = []
        for a in msg.attachments:
            ctype = (a.content_type or "").split(";")[0]
            if ctype in IMAGE_TYPES:
                images.append((ctype, base64.standard_b64encode(await a.read()).decode()))
        if not msg.content.strip() and not images:
            return
        content = msg.content
        if missed:
            sent = msg.created_at.astimezone(self.cfg.tz)
            content = (f"[This message was sent {sent:%A} at {fmt_time(sent)} while you were offline; you are only "
                       f"answering it now. Log it for when it was sent and briefly say you just caught up.]\n{content}")
        try:
            async with msg.channel.typing():
                reply = await self.agent.handle(msg.channel.id, msg.channel.name, content, images)
        except Exception as e:
            log.exception("agent failed")
            await self.report_error("chat", e)
            reply = "Something went wrong on my end (details in #bot-logs). Try again in a minute?"
        for i, part in enumerate(chunks(reply)):
            if i == 0:
                await msg.reply(part, mention_author=False)
            else:
                await msg.channel.send(part)

    async def catch_up(self, hours: int = 12) -> None:
        """Answer messages that arrived while the Mac was asleep or offline. Discord doesn't re-deliver
        them, so after every (re)connect look back for owner messages that never got a reply."""
        async with self._catchup_lock:
            since = datetime.now(timezone.utc) - timedelta(hours=hours)
            missed: list[discord.Message] = []
            for key, ch in self.ch.items():
                if key == "logs":
                    continue
                try:
                    history = [m async for m in ch.history(after=since, limit=100, oldest_first=True)]
                except discord.HTTPException as e:
                    log.warning("catch-up: can't read #%s: %s", ch.name, e)
                    continue
                answered = {m.reference.message_id for m in history if m.author.bot and m.reference}
                missed += [m for m in history if self._is_for_me(m) and m.id not in answered
                           and m.id not in self._handling and (m.content.strip() or m.attachments)]
            missed.sort(key=lambda m: m.created_at)
            if missed:
                log.info("catch-up: answering %d missed message(s)", len(missed))
            for m in missed:
                await self.handle_message(m, missed=True)

    # ------------------------------------------------------------ jobs
    async def job_morning_checkin(self) -> None:
        today = self.now().date()
        text = fitness.morning_checkin(
            self.db, today,
            self.db.get_setting("split_rotation", self.cfg.defaults["split_rotation"]),
            int(self.db.get_setting("rep_target", self.cfg.defaults["rep_target"])),
            nutrition.weighed_in(self.db, today.isoformat()),
        )
        await self.post("workouts", text)

    async def job_calorie_reminder(self) -> None:
        s = nutrition.day_summary(self.db, self.now().date().isoformat(), self.cfg.defaults)
        text = nutrition.reminder_text(s, fmt_time(self.cfg.schedule["bedtime"]))
        if text:
            await self.post("nutrition", text)

    async def job_youtube_poll(self) -> None:
        yt_cfg = self.cfg.raw.get("youtube", {})
        new = await youtube.poll_new_videos(self.db, self.now(), finance_only=yt_cfg.get("finance_only", True))
        for v in new:
            if v["is_short"] and yt_cfg.get("skip_shorts", True):
                self.db.run("UPDATE yt_videos SET posted = 1 WHERE video_id = ?", (v["video_id"],))
        await self.post_pending_videos(yt_cfg.get("summary_wait_hours", 3))
        await self.backfill_summaries()
        await self.announce_transcript_block()

    async def post_pending_videos(self, wait_hours: float) -> None:
        """Post unposted videos with a summary once a transcript exists.
        Captions can lag the upload, so retry each poll; after wait_hours post without one.
        If YouTube is blocking transcripts, post with a note and fill the summary in later."""
        now = self.now()
        for v in market.pending_videos(self.db):
            waited = now - datetime.fromisoformat(v["discovered_at"])
            analysis = json.loads(v["analysis"]) if v["analysis"] else await market.analyze_video(
                self.db, self.cfg, v, now, fallback_for_missing=waited >= timedelta(hours=1))
            if analysis is None and waited < timedelta(hours=wait_hours):
                continue  # try again next poll
            coming = analysis is None and market.was_blocked(self.db, v["video_id"])
            # The list above can be stale by now (the awaits above can take minutes, or hours across a
            # Mac sleep), so claim the video right before sending; another run may have posted it.
            if not self.db.claim_video_for_posting(v["video_id"]):
                continue
            try:
                msg = await self.post("youtube", market.format_video_post(v, analysis, summary_coming=coming))
            except BaseException:
                self.db.run("UPDATE yt_videos SET posted = 0 WHERE video_id = ?", (v["video_id"],))
                raise
            self.db.run("UPDATE yt_videos SET summary_pending = ?, message_id = ? WHERE video_id = ?",
                        (int(coming), msg.id if msg else None, v["video_id"]))

    async def backfill_summaries(self) -> None:
        """Add summaries to videos that were posted while YouTube blocked transcripts (up to 48h back)."""
        now = self.now()
        for v in market.videos_awaiting_summary(self.db, now - timedelta(hours=48)):
            if market.transcripts_paused(self.db, now) and not gemini.available():
                return
            analysis = await market.analyze_video(self.db, self.cfg, v, now)
            if analysis is None:
                continue  # still blocked (loop stops next pass) or captions not there yet
            text = market.format_video_post(v, analysis)[:2000]
            ch = self.ch.get("youtube")
            try:
                if not (ch and v["message_id"]):
                    raise LookupError("no original message")
                await ch.get_partial_message(v["message_id"]).edit(content=text)
            except (discord.HTTPException, LookupError):
                await self.post("youtube", "📝 Summary for an earlier video:\n" + text)
            self.db.run("UPDATE yt_videos SET summary_pending = 0 WHERE video_id = ?", (v["video_id"],))

    async def announce_transcript_block(self) -> None:
        """Tell #bot-logs once when a block starts and once when it clears."""
        block = market.transcript_block(self.db)
        notified = self.db.get_setting("yt_block_notified", False)
        if block and not notified:
            until = datetime.fromisoformat(block["until"]).astimezone(self.cfg.tz)
            await self.post("logs", "⏸️ YouTube is blocking transcript downloads from this Mac (too many requests). "
                                    f"Pausing and retrying around {fmt_time(until)}. " +
                            ("Using Gemini for summaries in the meantime." if gemini.available() else
                             "New videos still post; their summaries get added once it clears."))
            self.db.set_setting("yt_block_notified", True)
        elif not block and notified:
            await self.post("logs", "▶️ YouTube transcripts are working again. Filling in the missing summaries.")
            self.db.set_setting("yt_block_notified", False)

    async def job_subscription_sync(self) -> None:
        try:
            subs = await asyncio.to_thread(youtube.fetch_subscriptions)
        except youtube.YouTubeAuthError as e:
            await self.post("logs", str(e))
            return
        new = youtube.upsert_channels(self.db, subs)
        flagged = await youtube.classify_finance(self.db, self.cfg.fast_model, new)
        msg = f"🔄 Synced {len(subs)} YouTube subscriptions ({len(new)} new)."
        if flagged:
            msg += ("\n💰 Marked as finance educators for the market brief: " + ", ".join(flagged) +
                    "\nTell me in #assistant if any are wrong, e.g. \"X isn't a finance channel\" or \"add Y to finance\".")
        await self.post("logs", msg)
        if flagged:
            await self.post("market", msg.split("\n", 1)[1])

    async def job_market_brief(self) -> None:
        async with self.ch["market"].typing():
            brief = await market.build_brief(self.db, self.cfg, self.now())
        await self.post("market", brief)

    async def job_weekly_report(self) -> None:
        today = self.now().date()
        text = charts.weekly_text(self.db, today, self.cfg.defaults)
        png = await asyncio.to_thread(charts.weekly_chart, self.db, today, self.cfg.defaults)
        file = discord.File(io.BytesIO(png), filename="weekly.png") if png else None
        await self.post("assistant", text, file=file)


def main() -> None:
    (ROOT / "logs").mkdir(exist_ok=True)
    handler = RotatingFileHandler(ROOT / "logs" / "bot.log", maxBytes=2_000_000, backupCount=3)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s",
                        handlers=[handler, logging.StreamHandler()])
    cfg = load_config()
    missing = [k for k, v in {"DISCORD_TOKEN": cfg.discord_token, "DISCORD_OWNER_ID": cfg.owner_id,
                              "DISCORD_GUILD_ID": cfg.guild_id}.items() if not v]
    if missing:
        raise SystemExit(f"Missing in .env: {', '.join(missing)} (see .env.example)")
    AssistantBot(cfg).run(cfg.discord_token, log_handler=None)


if __name__ == "__main__":
    main()

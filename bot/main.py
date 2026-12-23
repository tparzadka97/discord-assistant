"""Entry point: python -m bot.main"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path

import aiohttp
import discord
from discord import app_commands

from . import backup, cards, charts, fitness, gemini, market, nutrition, youtube
from .agent import Agent, Reply
from .config import Config, load_config, redact, RedactingFormatter, ROOT
from .db import DB
from .scheduler import WEEKDAYS, Job, Scheduler, fmt_time, parse_time

log = logging.getLogger("assistant")
MAX_MSG = 1990
# What a Discord call raises when the network isn't up (e.g. just after the Mac wakes).
NETWORK_ERRORS = (discord.HTTPException, aiohttp.ClientError, OSError, asyncio.TimeoutError)
IMAGE_TYPES = {"image/jpeg", "image/png", "image/gif", "image/webp"}


def chunks(text: str, size: int = MAX_MSG) -> list[str]:
    out = []
    while len(text) > size:
        cut = text.rfind("\n", 0, size)
        cut = cut if cut > size // 2 else size
        out.append(text[:cut])
        text = text[cut:].lstrip("\n")
    return out + ([text] if text else [])


def _view(buttons: list) -> dict:
    """send() takes a view or no view argument at all, not None."""
    view = cards.view_of(buttons)
    return {"view": view} if view else {}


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
        self._channel_locks: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._tapped: set[tuple[int, str]] = set()   # (message id, button) already used
        self._picked: set[int] = set()               # messages whose food menu has been used
        self._ready_lock = asyncio.Lock()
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
        add(Job("backup", self.job_backup, at=s.get("backup", "3:00 AM"), grace=timedelta(hours=20)))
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
            embed, buttons = cards.food_card(self.db, d, self.now(), self.cfg.defaults)
            w = self.db.one("SELECT weight, unit FROM weights WHERE date = ?", (d,))
            embed.description += "\n**Weigh-in**\n" + (f"{w['weight']:g} {w['unit']}" if w else cards.NOT_WEIGHED)
            await inter.response.send_message(embed=embed, **_view(buttons + ([] if w else [cards.weigh_button()])))

    async def setup_hook(self) -> None:
        guild = discord.Object(id=self.cfg.guild_id)
        self.add_dynamic_items(cards.ActionButton, cards.FoodPicker)
        self.tree.copy_global_to(guild=guild)
        await self.tree.sync(guild=guild)

    async def on_ready(self) -> None:
        log.info("Logged in as %s", self.user)
        guild = self.get_guild(self.cfg.guild_id)
        if guild is None:
            log.error("Bot is not in guild %s. Check DISCORD_GUILD_ID and the invite.", self.cfg.guild_id)
            return
        async with self._ready_lock:  # it can fire again while an earlier one is still waiting for the network
            await self._find_channels(guild)
            asyncio.create_task(self.catch_up())
            if self._started:  # on_ready fires again after reconnects
                return
            self._started = True
            # Before anything that can fail, so a network blip here can't leave the bot without its jobs.
            asyncio.create_task(self.sched.loop())
        try:
            await self.post("logs", f"✅ Online at {self.now():%a} {fmt_time(self.now())} ET")
        except NETWORK_ERRORS as e:
            log.warning("couldn't post the online message: %s", e)
        if not self.db.one("SELECT 1 FROM yt_channels") and youtube.TOKEN_PATH.exists():
            asyncio.create_task(self.sched.run_job(self.sched.jobs["subscription_sync"]))

    async def _find_channels(self, guild: discord.Guild, tries: int = 10) -> None:
        # Ask Discord for the channel list instead of trusting the cache: right after a fresh login the
        # guild can still be unavailable with an empty cache, which once made every channel look missing
        # and got all of them created a second time.
        for attempt in range(1, tries + 1):
            try:
                existing = [c for c in await guild.fetch_channels() if isinstance(c, discord.TextChannel)]
                break
            except NETWORK_ERRORS as e:
                log.warning("can't list channels (try %d of %d): %s", attempt, tries, e)
                if attempt == tries:
                    return  # keep the ones already known
                await asyncio.sleep(min(5 * 2 ** (attempt - 1), 120))
        for key, name in self.cfg.channels.items():
            # oldest first, so if duplicates exist the original channel wins
            ch = min((c for c in existing if c.name == name), key=lambda c: c.id, default=None)
            if ch is None:
                ch = await guild.create_text_channel(name)
                log.info("Created #%s", name)
            self.ch[key] = ch

    # ------------------------------------------------------------ messaging
    async def post(self, key: str, text: str = "", file: discord.File | None = None,
                   embed: discord.Embed | None = None, buttons: list = ()) -> discord.Message | None:
        ch = self.ch.get(key)
        if ch is None:
            log.warning("channel %s not ready: %s", key, text[:80] or (embed and embed.title))
            return None
        extras = {k: v for k, v in (("file", file), ("embed", embed)) if v is not None} | _view(list(buttons))
        *first, last = chunks(redact(text)) or [None]
        for part in first:
            await ch.send(part)
        return await ch.send(last, **extras)

    async def report_error(self, where: str, e: Exception) -> None:
        await self.post("logs", f"⚠️ `{where}` failed: `{type(e).__name__}: {redact(e)[:300]}`")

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
        # One at a time per channel, in the order sent: "8x150" only makes sense once the message before
        # it ("Technogym chest press") has been answered and is part of the conversation.
        async with self._channel_locks[msg.channel.id]:
            await self._answer(msg, missed)

    async def _answer(self, msg: discord.Message, missed: bool) -> None:
        photos = [(ctype, a) for a in msg.attachments
                  if (ctype := (a.content_type or "").split(";")[0]) in IMAGE_TYPES]
        if not msg.content.strip() and not photos:
            return
        content = msg.content
        if missed:
            sent = msg.created_at.astimezone(self.cfg.tz)
            content = (f"[This message was sent {sent:%A} at {fmt_time(sent)} while you were offline; you are only "
                       f"answering it now. Log it for when it was sent and briefly say you just caught up.]\n{content}")
        try:
            async with msg.channel.typing():
                images = [(ctype, base64.standard_b64encode(await a.read()).decode()) for ctype, a in photos]
                reply = await self.agent.handle(msg.channel.id, msg.channel.name, content, images)
        except Exception as e:
            log.exception("agent failed")
            try:
                await self.report_error("chat", e)
            except NETWORK_ERRORS as err:
                log.warning("couldn't report the chat failure: %s", err)
            reply = Reply("Something went wrong on my end (details in #bot-logs). Try again in a minute?")
        embeds, buttons = self._cards_for(reply, msg.channel.id)
        extras = ({"embeds": embeds} if embeds else {}) | _view(buttons)
        try:
            await self._send_reply(msg, reply.text, extras)
        except discord.HTTPException:
            if not extras:
                raise
            log.exception("Discord wouldn't take the card; sending text instead")
            await self._send_reply(msg, "\n".join(p for p in (reply.text, cards.plain(embeds)) if p) or "Done.", {})

    async def _send_reply(self, msg: discord.Message, text: str, extras: dict) -> None:
        """The first part is a reply, which is how catch_up knows the message was answered."""
        parts = chunks(text) or [None]
        for i, part in enumerate(parts):
            last = extras if i == len(parts) - 1 else {}
            if i == 0:
                await msg.reply(part, mention_author=False, **last)
            else:
                await msg.channel.send(part, **last)

    def _cards_for(self, reply: Reply, channel_id: int) -> tuple[list[discord.Embed], list]:
        """A problem drawing a card must never lose the answer itself."""
        embeds, buttons = [], []
        now = self.now()
        today = now.date().isoformat()
        try:
            if reply.set_ids:
                embed, b = cards.workout_card(self.db, reply.workout_day, reply.set_ids,
                                              self._rep_goal(), now)
                embeds.append(embed)
                buttons += b
            if reply.food_day:
                embed, b = cards.food_card(self.db, reply.food_day, now, self.cfg.defaults, reply.meal_ids)
                embeds.append(embed)
                buttons = [x for x in buttons if x] + (b if not buttons else b[-1:] if reply.meal_ids else [])
            if reply.show_next:
                embed, buttons = cards.next_card(self.db, today, self._plan(today), self._rep_goal())
                embeds.append(embed)
            workouts = self.ch.get("workouts")
            if not embeds and len(reply.looked_up) == 1 and workouts and workouts.id == channel_id:
                exercise = reply.looked_up[0]
                if exercise not in fitness.exercises_on(self.db, today):  # about to do it: offer "same" as a button
                    buttons += cards.exercise_buttons(self.db, fitness.last_session(self.db, exercise, today), self._rep_goal())
        except Exception:
            log.exception("couldn't build the cards")
        return embeds, buttons

    def _rep_goal(self) -> int | None:
        return fitness.rep_goal(self.db, self.cfg.defaults)

    def _rotation(self) -> list[str]:
        return self.db.get_setting("split_rotation", self.cfg.defaults["split_rotation"])

    def _plan(self, day: str) -> dict | None:
        return fitness.day_plan(self.db, day, self._rotation())

    # ------------------------------------------------------------ buttons
    async def on_button(self, inter: discord.Interaction, custom_id: str, label: str) -> None:
        if inter.user.id != self.cfg.owner_id:
            return await inter.response.send_message("Not for you.", ephemeral=True)
        _, action, arg = custom_id.split(":", 2)
        if action == "left":
            if arg != self.now().date().isoformat():
                return await inter.response.send_message("That card is from another day.", ephemeral=True)
            embed, buttons = cards.left_card(self.db, arg, self._plan(arg), self._rep_goal())
            return await inter.response.send_message(embed=embed, ephemeral=True, **_view(buttons))
        if action == "full":
            return await self._show_full_summary(inter, arg)
        if action == "brief":
            row = self.db.one("SELECT content FROM briefs WHERE date = ?", (arg,))
            if not row:
                return await inter.response.send_message("I don't have that brief anymore.", ephemeral=True)
            return await inter.response.send_message(embed=cards.full_brief_card(row["content"], date.fromisoformat(arg)), ephemeral=True)
        if action == "weigh":
            last = self.db.one("SELECT weight FROM weights ORDER BY date DESC LIMIT 1")
            return await inter.response.send_modal(cards.WeightModal(self._weight_unit(), last and last["weight"]))
        if action == "more":
            picker = cards.food_picker(nutrition.usual_foods(self.db, self.now()), self.now().date().isoformat())
            return await inter.response.send_message("What did you have?", ephemeral=True, **_view([picker]))

        await inter.response.defer()
        key = (inter.message.id, custom_id)
        if key in self._tapped:  # double tap
            return
        self._tapped.add(key)
        async with self._channel_locks[inter.channel_id]:  # in order with typed messages
            used = self._used_on(inter.message.id)
            try:
                note, reply = self._do_action(action, arg)
            except Exception as e:
                self._tapped.discard(key)  # nothing was saved, so it can be tapped again
                log.exception("button %s failed", custom_id)
                return await inter.followup.send(f"That didn't work: {redact(e)}. You can type it instead.", ephemeral=True)
            if reply is None:
                await inter.followup.send(note, ephemeral=True)
                return await inter.edit_original_response(view=cards.view_without(inter.message, used))
            self.agent.remember_tap(inter.channel_id, label, note)
            if action == "undo":
                return await self._show_undone(inter, used, arg, note)
            await inter.edit_original_response(view=cards.view_without(inter.message, used))
            await self._send_cards(inter, reply)

    def _used_on(self, message_id: int) -> set[str]:
        return {cid for mid, cid in self._tapped if mid == message_id}

    async def _send_cards(self, inter: discord.Interaction, reply: Reply) -> None:
        embeds, buttons = self._cards_for(reply, inter.channel_id)
        await inter.channel.send(embeds=embeds, **_view(buttons))

    async def on_foods_picked(self, inter: discord.Interaction, day: str, picked: list[str]) -> None:
        if inter.user.id != self.cfg.owner_id:
            return await inter.response.send_message("Not for you.", ephemeral=True)
        await inter.response.defer()
        async with self._channel_locks[inter.channel_id]:
            if inter.message.id in self._picked:  # the same menu sent twice
                return
            ids, now_iso = [], self.now().isoformat(timespec="seconds")
            try:
                for value in picked:
                    kind, _, name = value.partition(":")
                    ids += nutrition.log_usual(self.db, day, now_iso, kind, name)
            except Exception as e:
                nutrition.delete_food(self.db, ids)  # all or nothing, so picking again can't double up
                log.exception("logging picked foods failed")
                return await inter.followup.send(f"That didn't work: {redact(e)}. You can type it instead.", ephemeral=True)
            self._picked.add(inter.message.id)
            note = f"Logged {', '.join(v.partition(':')[2] for v in picked)}."
            self.agent.remember_tap(inter.channel_id, "Pick foods", note)
            await inter.edit_original_response(content=note, view=None)
            await self._send_cards(inter, Reply(meal_ids=ids, food_day=day))

    def _weight_unit(self) -> str:
        return nutrition.goals(self.db, self.cfg.defaults)["weight_unit"]

    async def on_weight(self, inter: discord.Interaction, text: str) -> None:
        now, unit = self.now(), self._weight_unit()
        today = now.date()
        last = self.db.one("SELECT weight FROM weights WHERE date < ? ORDER BY date DESC LIMIT 1", (today.isoformat(),))
        try:
            weight = nutrition.parse_weight(text, unit, last and last["weight"])
        except ValueError as e:
            return await inter.response.send_message(redact(e), ephemeral=True)
        await inter.response.defer()
        async with self._channel_locks[inter.channel_id]:
            nutrition.log_weight(self.db, today.isoformat(), weight, unit)
            shown = f"{weight:g} {unit}"
            self.agent.remember_tap(inter.channel_id, "Log weight", f"Logged today's weigh-in: {shown}.")
            embed, buttons = cards.weight_card(self.db, today, self.cfg.defaults)
            if any((e.title or "").startswith("⚖️") for e in inter.message.embeds):  # changing it: redraw that card
                return await inter.edit_original_response(embeds=[embed], **_view(buttons))
            await inter.edit_original_response(
                embeds=[cards.after_weigh_in(e, shown) for e in inter.message.embeds if e.type == "rich"],
                view=cards.view_without(inter.message, self._used_on(inter.message.id) | {cards.weigh_button().custom_id}))
            await inter.channel.send(embed=embed, **_view(buttons))

    def _do_action(self, action: str, arg: str) -> tuple[str, Reply | None]:
        """Save what a button does: (what happened, what to draw). No Reply means nothing changed."""
        now = self.now()
        today, now_iso = now.date().isoformat(), now.isoformat(timespec="seconds")
        if action == "undo":
            kind, ids = cards.parse_undo(self.db, arg)
            n, what = ((fitness.delete_sets(self.db, ids), "set") if kind == "s" else
                       (nutrition.delete_food(self.db, ids), "food item"))
            return (f"Removed {n} {what}{'s' if n != 1 else ''}.", Reply()) if n else ("Those were already removed.", None)
        if action == "start":
            plan = self._plan(today)
            if not plan:
                return "There's no earlier workout to go from yet. Just type what you do.", None
            if not plan["left"]:
                return "You've already done everything you usually do today.", None
            first = plan["left"][0]
            return (f"Started {plan['split']} day. First up: {first['exercise']}, last time "
                    f"{fitness.fmt_sets(first['sets'])}."), Reply(show_next=True)
        if action in ("same", "did"):
            set_id, _, goal = arg.partition("@")
            plan = self._plan(today)
            exercise, ids = fitness.repeat_session(self.db, today, now_iso, int(set_id),
                                                   cards.unpack_sets(goal) if goal else None, plan and plan["split"])
            if not ids:
                return f"{fitness.pretty_name(exercise)} is already logged today. If you did more, type the sets.", None
            if goal:
                return f"Logged {exercise}, {fitness.fmt_sets(cards.unpack_sets(goal))}.", Reply(set_ids=ids, workout_day=today)
            done = [exercise]
        elif action == "rest":
            if arg != today:
                return "That list is from another day.", None
            plan, ids, done = self._plan(today), [], []
            for s in plan["left"] if plan else []:
                exercise, new = fitness.repeat_session(self.db, today, now_iso, s["set_id"], split=plan["split"])
                ids += new
                done.append(exercise)
            if not ids:
                return "There's nothing left to log.", None
        elif action in ("meal", "food"):
            ids = nutrition.log_usual(self.db, today, now_iso, action, arg)
            return f"Logged {arg}.", Reply(meal_ids=ids, food_day=today)
        else:
            raise ValueError(f"unknown button {action}")
        return f"Logged {', '.join(done)}, same sets as last time.", Reply(set_ids=ids, workout_day=today)

    async def _show_undone(self, inter: discord.Interaction, used: set[str], arg: str, note: str) -> None:
        """Gray out the card that was undone. A message with both cards has the workout one first."""
        embeds = [e for e in inter.message.embeds if e.type == "rich"]  # not link previews
        gone = discord.Embed(title=note, color=cards.GRAY)
        if embeds:
            embeds[0 if arg[0] == "s" else -1] = gone
        else:
            embeds = [gone]
        # with one card left there's nothing for the other buttons to go with
        view = cards.view_without(inter.message, used) if len(embeds) > 1 else None
        await inter.edit_original_response(embeds=embeds, view=view)

    async def _show_full_summary(self, inter: discord.Interaction, video_id: str) -> None:
        row = self.db.one("SELECT v.title, v.analysis, c.title AS channel FROM yt_videos v "
                          "JOIN yt_channels c ON c.channel_id = v.channel_id WHERE v.video_id = ?", (video_id,))
        if not row or not row["analysis"]:
            return await inter.response.send_message("I don't have that summary any more.", ephemeral=True)
        text = market.format_video_post({**dict(row), "url": ""}, json.loads(row["analysis"])).strip()
        first, *more = chunks(text)
        await inter.response.send_message(first, ephemeral=True)
        for part in more:
            await inter.followup.send(part, ephemeral=True)

    async def catch_up(self, tries: int = 6) -> None:
        """Answer messages that arrived while the Mac was asleep or offline. Discord doesn't re-deliver
        them, so after every (re)connect look back for owner messages that never got a reply."""
        for attempt in range(1, tries + 1):
            if await self._catch_up_once():
                return
            if attempt < tries:
                await asyncio.sleep(60)
        log.warning("catch-up: gave up on some channels until the next reconnect")

    async def _catch_up_once(self, hours: int = 12) -> bool:
        """Returns False if a channel couldn't be read."""
        async with self._catchup_lock:
            complete = True
            since = datetime.now(timezone.utc) - timedelta(hours=hours)
            missed: list[discord.Message] = []
            for key, ch in self.ch.items():
                if key == "logs":
                    continue
                try:
                    history = [m async for m in ch.history(after=since, limit=100, oldest_first=True)]
                except NETWORK_ERRORS as e:
                    log.warning("catch-up: can't read #%s: %s", ch.name, e)
                    complete = False
                    continue
                answered = {m.reference.message_id for m in history if m.author.bot and m.reference}
                missed += [m for m in history if self._is_for_me(m) and m.id not in answered
                           and m.id not in self._handling and (m.content.strip() or m.attachments)]
            missed.sort(key=lambda m: m.created_at)
            if missed:
                log.info("catch-up: answering %d missed message(s)", len(missed))
            for m in missed:
                await self.handle_message(m, missed=True)
            return complete

    # ------------------------------------------------------------ jobs
    async def job_morning_checkin(self) -> None:
        today = self.now().date()
        weighed_in = nutrition.weighed_in(self.db, today.isoformat())
        text = fitness.morning_checkin(self.db, today, self._rotation(), self._rep_goal(), weighed_in)
        plan = self._plan(today.isoformat())
        embed, buttons = cards.checkin_card(text, bool(plan and plan["left"]), weighed_in)
        await self.post("workouts", embed=embed, buttons=buttons)

    async def job_calorie_reminder(self) -> None:
        today = self.now().date().isoformat()
        s = nutrition.day_summary(self.db, today, self.cfg.defaults)
        text = nutrition.reminder_text(s, fmt_time(self.cfg.schedule["bedtime"]))
        if text and nutrition.half_logged(s):  # ask what's missing, with the usual foods one tap away
            picker = cards.food_picker(nutrition.usual_foods(self.db, self.now()), today)
            await self.post("nutrition", text, buttons=[picker])
        elif text:
            embed, buttons = cards.food_card(self.db, today, self.now(), self.cfg.defaults)
            await self.post("nutrition", text.split("\nSo far:")[0], embed=embed, buttons=buttons)  # the card has the totals

    async def job_youtube_poll(self) -> None:
        yt_cfg = self.cfg.raw.get("youtube", {})
        new = await youtube.poll_new_videos(self.db, self.now(), finance_only=yt_cfg.get("finance_only", True))
        for v in new:
            if v["is_short"] and yt_cfg.get("skip_shorts", True):
                self.db.run("UPDATE yt_videos SET posted = 1 WHERE video_id = ?", (v["video_id"],))
            elif v.get("is_stream") and yt_cfg.get("skip_streams", True):
                self.db.run("UPDATE yt_videos SET posted = 1, skipped = 1 WHERE video_id = ?", (v["video_id"],))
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
            coming = analysis is None and market.was_blocked(self.db, v["video_id"])
            if analysis is None and not coming and waited < timedelta(hours=wait_hours):
                continue  # captions may just be late; try again next poll
            # The list above can be stale by now (the awaits above can take minutes, or hours across a
            # Mac sleep), so claim the video right before sending; another run may have posted it.
            if not self.db.claim_video_for_posting(v["video_id"]):
                continue
            try:
                embed, buttons = cards.video_card(v, analysis, summary_coming=coming)
                msg = await self.post("youtube", embed=embed, buttons=buttons)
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
            embed, buttons = cards.video_card(v, analysis)
            ch = self.ch.get("youtube")
            try:
                if not (ch and v["message_id"]):
                    raise LookupError("no original message")
                await ch.get_partial_message(v["message_id"]).edit(content=None, embed=embed, **_view(buttons))
            except (discord.HTTPException, LookupError):
                await self.post("youtube", "📝 Summary for an earlier video:", embed=embed, buttons=buttons)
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
        png = None
        if isinstance(brief, dict):
            try:
                png = await asyncio.to_thread(charts.brief_picture, brief["tickers"])
            except Exception:  # the card lists the tickers in words instead
                log.exception("couldn't draw the market brief")
        embed, buttons = cards.brief_card(brief, self.now(), has_picture=bool(png))
        file = discord.File(io.BytesIO(png), filename="brief.png") if png else None
        await self.post("market", embed=embed, file=file, buttons=buttons)

    async def job_weekly_report(self) -> None:
        today = self.now().date()
        text = charts.weekly_text(self.db, today, self.cfg.defaults)
        title = f"Weekly report · {today - timedelta(days=6):%b %-d} to {today:%b %-d}"
        png = await asyncio.to_thread(charts.weekly_chart, self.db, today, self.cfg.defaults)
        file = discord.File(io.BytesIO(png), filename="weekly.png") if png else None
        await self.post("assistant", embed=cards.weekly_card(title, text, bool(png)), file=file)

    async def job_backup(self) -> None:
        opts = self.cfg.raw.get("backup") or {}
        keep = max(1, int(opts.get("keep", 14)))
        snap = await asyncio.to_thread(backup.snapshot, self.cfg.db_path, self.cfg.db_path.parent / "backups",
                                       self.now().date(), keep)
        log.info("Backed up to %s", snap)
        if not opts.get("copy_to"):
            return
        failing = self.db.get_setting("backup_copy_failing", False)
        try:
            copy = await asyncio.to_thread(backup.copy_offsite, snap, Path(opts["copy_to"]), keep)
            log.info("Copied the backup to %s", copy)
            if failing:
                self.db.set_setting("backup_copy_failing", False)
        except OSError as e:
            log.warning("couldn't copy the backup to %s: %s", opts["copy_to"], e)
            if not failing:  # say so once, not every night
                await self.post("logs", f"⚠️ Tonight's backup was saved on this Mac but couldn't be copied to "
                                        f"`{opts['copy_to']}`: `{e}`")
                self.db.set_setting("backup_copy_failing", True)


def main() -> None:
    (ROOT / "logs").mkdir(exist_ok=True)
    handler = RotatingFileHandler(ROOT / "logs" / "bot.log", maxBytes=2_000_000, backupCount=3)
    handlers = [handler, logging.StreamHandler()]
    for h in handlers:
        h.setFormatter(RedactingFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=handlers)
    cfg = load_config()
    missing = [k for k, v in {"DISCORD_TOKEN": cfg.discord_token, "DISCORD_OWNER_ID": cfg.owner_id,
                              "DISCORD_GUILD_ID": cfg.guild_id}.items() if not v]
    if missing:
        raise SystemExit(f"Missing in .env: {', '.join(missing)} (see .env.example)")
    AssistantBot(cfg).run(cfg.discord_token, log_handler=None)


if __name__ == "__main__":
    main()

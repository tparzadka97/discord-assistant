"""Message order, and starting up or reconnecting before the network is back."""
import asyncio
from types import SimpleNamespace

import aiohttp
import discord
import pytest

from bot import main
from bot.agent import Reply
from bot.config import load_config
from bot.db import DB
from bot.main import AssistantBot

OFFLINE = aiohttp.ClientConnectionError("no network")


@pytest.fixture
def bot(monkeypatch):
    monkeypatch.setattr(main, "DB", lambda path: DB(":memory:"))
    real_sleep = asyncio.sleep
    monkeypatch.setattr(main.asyncio, "sleep", lambda s: real_sleep(0))
    return AssistantBot(load_config())


class Typing:
    async def __aenter__(self): ...
    async def __aexit__(self, *a): ...


def message(id, text, channel, attachments=()):
    async def reply(part, mention_author):
        channel.sent.append(part)
    return SimpleNamespace(id=id, content=text, channel=channel, attachments=attachments, reply=reply)


async def test_quick_messages_are_answered_in_order(bot):
    channel = SimpleNamespace(id=1, name="workouts", typing=Typing, sent=[])
    seen, first_photo = [], asyncio.Event()

    async def read():                      # the photo downloads slowly; the text after it must still wait
        await first_photo.wait()
        return b"x"

    async def handle(channel_id, name, text, images):
        seen.append((text, list(channel.sent)))
        await asyncio.sleep(0)
        return Reply(f"re: {text}")

    bot.agent.handle = handle
    photo = SimpleNamespace(content_type="image/png", read=read)
    tasks = [asyncio.create_task(bot.handle_message(m)) for m in
             (message(1, "Technogym chest press", channel, [photo]), message(2, "8x150", channel))]
    for _ in range(5):
        await asyncio.sleep(0)
    assert seen == []
    first_photo.set()
    await asyncio.gather(*tasks)
    assert seen == [("Technogym chest press", []), ("8x150", ["re: Technogym chest press"])]


async def test_other_channels_dont_wait(bot):
    stuck = asyncio.Event()

    async def handle(channel_id, name, text, images):
        if channel_id == 1:
            await stuck.wait()
        return Reply("ok")

    bot.agent.handle = handle
    a, b = (SimpleNamespace(id=i, name="c", typing=Typing, sent=[]) for i in (1, 2))
    slow = asyncio.create_task(bot.handle_message(message(1, "x", a)))
    await bot.handle_message(message(2, "y", b))
    assert b.sent == ["ok"] and a.sent == []
    stuck.set()
    await slow


async def test_ready_survives_no_network(bot, monkeypatch):
    names = list(bot.cfg.channels.values())
    channels = []
    for i, n in enumerate(names):
        ch = discord.TextChannel.__new__(discord.TextChannel)
        ch.id, ch.name = i, n
        channels.append(ch)
    tries, started = [], []

    async def fetch_channels():
        tries.append(1)
        if len(tries) < 3:
            raise OFFLINE
        return channels

    async def post(key, text, file=None):
        raise OFFLINE

    async def loop():
        started.append(1)

    async def catch_up():
        pass

    monkeypatch.setattr(bot, "get_guild", lambda id: SimpleNamespace(fetch_channels=fetch_channels))
    bot.post, bot.sched.loop, bot.catch_up = post, loop, catch_up
    await bot.on_ready()
    await bot.on_ready()
    await asyncio.sleep(0)
    assert set(bot.ch) == set(bot.cfg.channels) and len(tries) == 4
    assert started == [1]                  # jobs run even though the "Online" post failed, and only once


async def test_catch_up_tries_again(bot):
    results = [False, False, True]

    async def once():
        return results.pop(0)

    bot._catch_up_once = once
    await bot.catch_up()
    assert results == []

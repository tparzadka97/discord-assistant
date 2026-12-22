import asyncio
import json
from datetime import datetime
from types import SimpleNamespace as NS

import pytest
from pydantic import BaseModel

from bot import cards, llm, lookup, nutrition
from bot.agent import MAX_LOOKUPS, TOOLS, Agent
from bot.config import load_config
from bot.db import DB

ITEM = {"name": "big mac", "calories": 580, "protein": 25, "carbs": 45, "fat": 34}


def text(t):
    return NS(type="text", text=t)


def resp(*blocks, stop="end_turn"):
    return NS(content=list(blocks), stop_reason=stop)


def use(name, args, id="t1"):
    return NS(type="tool_use", id=id, name=name, input=args)


@pytest.fixture
def cfg():
    return load_config()


@pytest.fixture
def script(monkeypatch):
    """Play back canned replies and keep what was sent."""
    sent, replies = [], []

    async def create(model, **kw):
        sent.append({"model": model, **kw, "messages": list(kw["messages"])})
        r = replies.pop(0)
        if isinstance(r, Exception):
            raise r
        return r
    monkeypatch.setattr(llm, "create", create)
    return NS(sent=sent, replies=replies)


def test_answer_leaves_out_what_was_said_before_the_search():
    r = resp(text("Let me check their site."), NS(type="server_tool_use"), NS(type="web_search_tool_result"),
             text("Big Mac | 580 "), text("| 25 g"))
    assert llm.text_of(r) == "Big Mac | 580 | 25 g"
    assert llm.text_of(resp(text("Logged."))) == "Logged."


def test_lookup_uses_the_fast_model_and_resumes_a_paused_search(cfg, script):
    paused = [text("Searching."), NS(type="server_tool_use")]
    script.replies += [resp(*paused, stop="pause_turn"), resp(NS(type="web_search_tool_result", content=[]), text("Big Mac | 580"))]
    assert asyncio.run(lookup.look_up(cfg, "Big Mac")) == {"found": "Big Mac | 580"}
    first, second = script.sent
    assert first["model"] == cfg.fast_model
    assert {t["name"]: t["max_uses"] for t in first["tools"]} == {"web_search": 3, "web_fetch": 3}
    assert all(t["allowed_callers"] == ["direct"] for t in first["tools"])  # or the limit wouldn't cover the resumed part
    assert second["messages"][-1] == {"role": "assistant", "content": paused}


def test_mistyped_links_are_corrected(cfg, script):
    pdf = "https://www.chipotle.com/menu/nutrition/US-Nutrition-Facts.pdf"
    page = NS(type="web_fetch_result", url="https://soup-place.example/menu", content=NS(source=NS(data="see https://soup-place.example/menu/soup")))
    script.replies += [resp(NS(type="web_search_tool_result", content=[NS(url=pdf)]), NS(type="web_fetch_tool_result", content=page), text(
        f"rice | 210 | {pdf.replace('chipotle.com', 'chicotle.com')}\nbeans | 130 | {pdf}.\n"
        "soup | https://soup-place.example/menu/soup\nfries | https://made-up.example/fries"))]
    assert asyncio.run(lookup.look_up(cfg, "x"))["found"] == (
        f"rice | 210 | {pdf}\nbeans | 130 | {pdf}.\nsoup | https://soup-place.example/menu/soup\nfries | (no link)")


def test_lookup_that_goes_wrong_says_to_estimate(cfg, script, monkeypatch):
    script.replies += [resp(stop="refusal"), resp(text("Big Ma"), stop="max_tokens")]
    for _ in range(2):
        assert "estimate" in asyncio.run(lookup.look_up(cfg, "Big Mac"))["error"]

    async def forever(model, **kw):
        await asyncio.sleep(60)
    monkeypatch.setattr(llm, "create", forever)
    monkeypatch.setattr(lookup, "TIME_LIMIT", 0.01)
    assert "too long" in asyncio.run(lookup.look_up(cfg, "Big Mac"))["error"]


def test_lookup_can_be_turned_off(cfg, script):
    cfg.raw["web_lookup"] = {"max_searches": 0}
    assert "error" in asyncio.run(lookup.look_up(cfg, "Big Mac")) and not script.sent


def test_looked_up_food_is_marked_and_remembered(cfg, script):
    db = DB(":memory:")
    script.replies += [
        resp(use("look_up", {"request": "McDonald's Big Mac"}), stop="tool_use"),
        resp(text("Big Mac | 580 | 25 g")),
        resp(use("log_food", {"items": [{**ITEM, "looked_up": True}, {**ITEM, "name": "side salad"}], "source": "text"}), stop="tool_use"),
        resp(text("Numbers are from McDonald's.")),
        resp(text("Hi.")),
    ]
    agent = Agent(cfg, db)
    reply = asyncio.run(agent.handle(1, "nutrition", "big mac and a side salad"))
    assert reply.text == "Numbers are from McDonald's." and len(reply.meal_ids) == 2
    assert [r["source"] for r in db.q("SELECT source FROM meals ORDER BY id")] == ["web", "text"]
    # the helper that reads web pages gets the request and nothing about the user
    helper = script.sent[1]
    assert "Big Mac" in str(helper["messages"]) and "Goals" not in str(helper) and "side salad" not in str(helper)
    assert not {t["name"] for t in helper["tools"]} & {t["name"] for t in TOOLS}

    asyncio.run(agent.handle(1, "nutrition", "hi"))
    assert "[Foods already looked up: big mac 580 cal 25P/45C/34F]" in str(script.sent[-1]["messages"][-1])


def test_card_says_which_foods_were_looked_up(cfg):
    db = DB(":memory:")
    ids = nutrition.log_food(db, "2026-12-21", "2026-12-21T12:00:00", [{**ITEM, "looked_up": True}, {**ITEM, "name": "side salad"}], "text")["logged_entry_ids"]
    embed, _ = cards.food_card(db, "2026-12-21", datetime(2026, 12, 21, 12, tzinfo=cfg.tz), cfg.defaults, ids)
    shown = cards.plain([embed])
    assert shown.count("(looked up)") == 1


def test_lookups_are_limited_per_message_and_failures_dont_stop_the_reply(cfg, script):
    ask = lambda i: resp(use("look_up", {"request": f"food {i}"}, f"t{i}"), stop="tool_use")
    script.replies += [ask(0), RuntimeError("web search is not enabled"), ask(1), resp(text("food 1 | 100")), ask(2), resp(text("Estimated it."))]
    reply = asyncio.run(Agent(cfg, DB(":memory:")).handle(1, "nutrition", "lots of food"))
    assert reply.text == "Estimated it."
    results = [b for m in script.sent[-1]["messages"] if m["role"] == "user" and isinstance(m["content"], list)
               for b in m["content"] if b["type"] == "tool_result"]
    assert "not enabled" in results[0]["content"] and json.loads(results[1]["content"]) == {"found": "food 1 | 100"}
    assert MAX_LOOKUPS == 2 and results[2]["is_error"] and "enough lookups" in results[2]["content"]


def test_an_unusable_answer_is_asked_for_again(script):
    class Shape(BaseModel):
        n: int
    script.replies += [resp(text('{"n"'), stop="schema_enforcement_failed"), resp(text('{"n": 3}'))]
    assert asyncio.run(llm.fill_in("claude-sonnet-5-6", Shape, "count")).n == 3
    script.replies += [resp(stop="refusal"), resp(text('{"n'), stop="max_tokens")]
    with pytest.raises(RuntimeError, match="didn't finish"):
        asyncio.run(llm.fill_in("claude-sonnet-5-6", Shape, "count"))


def test_both_configured_models_can_fall_back(cfg):
    assert cfg.main_model in llm.FALLBACK_MODELS and ("haiku" in cfg.fast_model or cfg.fast_model in llm.FALLBACK_MODELS)

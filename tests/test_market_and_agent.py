import json

from bot.agent import ASYNC_TOOLS, TOOLS, Agent
from bot.config import load_config
from bot.main import chunks
from bot.market import tally_tickers


def test_tally():
    items = [
        {"channel": "A", "analysis": {"tickers": [{"ticker": "$nvda", "stance": "Bullish", "why": ""},
                                                   {"ticker": "NVDA", "stance": "bullish", "why": "dup"}]}},
        {"channel": "B", "analysis": {"tickers": [{"ticker": "NVDA", "stance": "bearish", "why": ""},
                                                   {"ticker": "TSLA", "stance": "unsure", "why": ""}]}},
    ]
    t = tally_tickers(items)
    assert list(t)[0] == "NVDA"
    assert t["NVDA"] == {"bullish": 1, "bearish": 1, "neutral": 0, "creators": ["A", "B"]}
    assert t["TSLA"]["neutral"] == 1


def test_chunks():
    text = ("line\n" * 1000).strip()
    parts = chunks(text)
    assert all(len(p) <= 1990 for p in parts) and "".join(parts).count("line") == 1000


def test_every_tool_dispatches(db):
    agent = Agent(load_config(), db)
    samples = {
        "log_workout": {"exercises": [{"name": "squat", "sets": [{"reps": 5, "weight": 225}]}], "split": "legs"},
        "get_recent_workouts": {}, "get_exercise_history": {"exercise": "squat"}, "delete_sets": {"set_ids": [999]},
        "log_food": {"items": [{"name": "eggs", "calories": 200, "protein": 18}], "source": "text"},
        "get_nutrition_day": {}, "delete_food": {"entry_ids": [999]},
        "save_meal": {"name": "usual", "items": [{"name": "oats", "calories": 300, "protein": 10}]},
        "log_saved_meal": {"name": "usual"}, "list_saved_meals": {},
        "log_weight": {"weight": 185.4}, "get_weight_trend": {},
        "set_goals": {"calorie_goal": 2200, "weight_direction": "cut"},
        "list_youtube_channels": {}, "set_finance_channel": {"channel": "nobody", "is_finance": True},
        "get_latest_market_brief": {},
    }
    assert set(samples) == {t["name"] for t in TOOLS} - ASYNC_TOOLS
    for name, args in samples.items():
        json.dumps(agent.run_tool(name, args), default=str)
    assert db.get_setting("calorie_goal") == 2200


def test_parse_duration():
    from bot.youtube import parse_duration
    assert parse_duration("PT59S") == 59
    assert parse_duration("PT3M") == 180
    assert parse_duration("PT1H2M3S") == 3723
    assert parse_duration("P1DT1S") == 86401
    assert parse_duration("") == 0


def test_extract_video_id():
    from bot.market import extract_video_id
    assert extract_video_id("https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=5") == "dQw4w9WgXcQ"
    assert extract_video_id("https://youtu.be/dQw4w9WgXcQ") == "dQw4w9WgXcQ"
    assert extract_video_id("https://www.youtube.com/live/dQw4w9WgXcQ?si=x") == "dQw4w9WgXcQ"
    assert extract_video_id("dQw4w9WgXcQ") == "dQw4w9WgXcQ"
    assert extract_video_id("hello") is None


def test_format_video_post():
    from bot.market import format_video_post
    v = {"channel": "Meet Kevin", "title": "Crash?", "url": "https://youtu.be/x", "is_finance": 1}
    a = {"is_market_content": True, "overall_stance": "bearish", "summary": "He thinks rates stay high.",
         "tickers": [{"ticker": "$spy", "stance": "bearish", "why": ""}, {"ticker": "NVDA", "stance": "bullish", "why": ""}]}
    out = format_video_post(v, a)
    assert out.startswith("💰 **Meet Kevin** · Crash?") and "He thinks rates stay high." in out
    assert "Bearish 🔴" in out and "🔴 **SPY**" in out and "🟢 **NVDA**" in out and out.endswith("https://youtu.be/x")
    assert "No transcript" in format_video_post(v, None)


async def test_agent_sends_logged_exercises_and_caches_prompt(db, monkeypatch):
    from types import SimpleNamespace
    from bot import agent as agent_mod
    sent = {}

    async def fake_create(model, **kwargs):
        sent.update(kwargs)
        return SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text="ok")])

    monkeypatch.setattr(agent_mod.llm, "create", fake_create)
    agent = Agent(load_config(), db)
    agent.run_tool("log_workout", {"exercises": [{"name": "hoist pec fly", "sets": [{"reps": 12, "weight": 155}]}]})
    assert (await agent.handle(1, "workouts", "pec fly next")).text == "ok"
    assert "Logged exercises, most recent first: hoist pec fly" in sent["messages"][-1]["content"][-1]["text"]
    assert sent["system"][-1]["cache_control"] and not any("cache_control" in t for t in sent["tools"])

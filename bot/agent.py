"""Claude tool-use loop: turns your Discord messages into logged data and answers."""
from __future__ import annotations

import json
import logging
from datetime import datetime

from . import fitness, llm, market, nutrition
from .config import Config
from .db import DB
from .scheduler import fmt_time

log = logging.getLogger(__name__)

SYSTEM = """You are a personal assistant living in the user's private Discord server. You track their gym workouts, body weight, calories/protein, and YouTube finance creators.

Style: short, direct, friendly. Use Discord markdown sparingly. No filler. Always write times on a 12-hour clock (e.g. 7:30 AM, 9:45 PM). After logging something, confirm it in one or two lines with the numbers that matter (e.g. calories left today, PRs hit).

Rules:
- Whenever the user reports food, sets, or a weigh-in, call the matching log tool. Never just acknowledge without logging.
- Workouts: one tool call per message with every exercise. Use canonical lowercase exercise names ("bench press", "incline dumbbell press", "barbell row", "squat", "romanian deadlift", "lat pulldown"). "3x8 at 185" = 3 sets of 8 reps at 185. Dumbbell weights are per hand. Pick the split label (push/pull/legs/upper/lower/full/cardio) and a muscle_group for each exercise (chest, back, shoulders, biceps, triceps, quads, hamstrings, glutes, calves, core, cardio).
- Warm-ups: log warm-up sets with warmup=true (they're kept out of PRs and progress). Treat sets as warm-ups when the user says so, or when they're clearly lighter ramp-up sets before the working weight. General warm-ups with no sets (treadmill, stretching, band work) go in the reply only; mention them briefly, don't log them as sets.
- Photos in #workouts or of gym equipment are NOT food. Identify the machine or exercise from the photo (brand/model if visible, e.g. "Hammer Strength chest press", and the movement it trains), read any weight from the pin, stack or plates if visible, and use that as the exercise name for the sets the user reports. If the photo comes without sets, say what you think the machine is and wait for the sets. Machine weights differ by brand, so keep the machine's name in the exercise name ("hammer strength incline press", not just "incline press") so progress compares like with like.
- Food: split meals into items and estimate calories and protein (carbs/fat if you can) using typical US portions. If the user gives exact numbers, use them as-is (source "manual"). For photos, estimate portion sizes from the image (source "photo") and mention that it's an estimate. Ask a short clarifying question only when the estimate would be wildly uncertain (e.g. "a burrito": restaurant or homemade?), otherwise log your best estimate and say what you assumed.
- Corrections ("that was 2 eggs not 3", "delete the last set") → look up entry ids with the get tools, delete, and re-log.
- A bare number like "184.6" in the morning is almost certainly a weigh-in.
- If a question needs data, call a get tool rather than guessing.
- Market/stock questions: answer from what the user's creators said: get_recent_video_summaries for recent videos or a specific creator, get_latest_market_brief for the daily roundup. If the user pastes a YouTube link, call summarize_youtube_video and reply with a short paragraph plus the stance/tickers. You are summarizing opinions, not giving financial advice; don't recommend buying or selling."""

_EX = {
    "type": "object",
    "properties": {
        "name": {"type": "string"},
        "muscle_group": {"type": "string"},
        "sets": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "reps": {"type": "integer"},
                    "weight": {"type": "number", "description": "0 for bodyweight"},
                    "unit": {"type": "string", "enum": ["lb", "kg"]},
                    "warmup": {"type": "boolean", "description": "true for warm-up sets"},
                },
                "required": ["reps"],
            },
        },
    },
    "required": ["name", "sets"],
}
_FOOD = {
    "type": "object",
    "properties": {
        "name": {"type": "string"},
        "calories": {"type": "number"},
        "protein": {"type": "number"},
        "carbs": {"type": "number"},
        "fat": {"type": "number"},
    },
    "required": ["name", "calories", "protein"],
}
_DATE = {"type": "string", "description": "YYYY-MM-DD; omit for today"}

TOOLS = [
    {"name": "log_workout", "description": "Log sets for one or more exercises. Returns any personal records hit.",
     "input_schema": {"type": "object", "properties": {
         "exercises": {"type": "array", "items": _EX}, "split": {"type": "string"}, "date": _DATE},
         "required": ["exercises"]}},
    {"name": "get_recent_workouts", "description": "Workouts (with set ids) in the last N days.",
     "input_schema": {"type": "object", "properties": {"days": {"type": "integer"}}}},
    {"name": "get_exercise_history", "description": "Recent sessions and estimated 1RM for an exercise.",
     "input_schema": {"type": "object", "properties": {"exercise": {"type": "string"}}, "required": ["exercise"]}},
    {"name": "delete_sets", "description": "Delete logged sets by id.",
     "input_schema": {"type": "object", "properties": {"set_ids": {"type": "array", "items": {"type": "integer"}}},
                      "required": ["set_ids"]}},
    {"name": "log_food", "description": "Log food items with calorie/macro estimates.",
     "input_schema": {"type": "object", "properties": {
         "items": {"type": "array", "items": _FOOD},
         "source": {"type": "string", "enum": ["text", "photo", "manual"]}, "date": _DATE},
         "required": ["items", "source"]}},
    {"name": "get_nutrition_day", "description": "Food entries (with ids), totals, goals and remaining calories/protein for a day.",
     "input_schema": {"type": "object", "properties": {"date": _DATE}}},
    {"name": "delete_food", "description": "Delete food entries by id.",
     "input_schema": {"type": "object", "properties": {"entry_ids": {"type": "array", "items": {"type": "integer"}}},
                      "required": ["entry_ids"]}},
    {"name": "save_meal", "description": "Save a named meal (e.g. 'usual breakfast') for quick re-logging.",
     "input_schema": {"type": "object", "properties": {"name": {"type": "string"}, "items": {"type": "array", "items": _FOOD}},
                      "required": ["name", "items"]}},
    {"name": "log_saved_meal", "description": "Log a previously saved meal by name.",
     "input_schema": {"type": "object", "properties": {"name": {"type": "string"}, "date": _DATE}, "required": ["name"]}},
    {"name": "list_saved_meals", "description": "List saved meals.", "input_schema": {"type": "object", "properties": {}}},
    {"name": "log_weight", "description": "Log a body-weight weigh-in (one per day; re-logging replaces it).",
     "input_schema": {"type": "object", "properties": {
         "weight": {"type": "number"}, "unit": {"type": "string", "enum": ["lb", "kg"]}, "date": _DATE},
         "required": ["weight"]}},
    {"name": "get_weight_trend", "description": "Latest weight, 7-day average, weekly rate of change, goal and calorie insight.",
     "input_schema": {"type": "object", "properties": {"days": {"type": "integer"}}}},
    {"name": "set_goals", "description": "Update goals/preferences. Only pass fields being changed.",
     "input_schema": {"type": "object", "properties": {
         "calorie_goal": {"type": "integer"}, "protein_goal": {"type": "integer"},
         "goal_weight": {"type": "number"}, "weight_direction": {"type": "string", "enum": ["cut", "maintain", "bulk"]},
         "weight_unit": {"type": "string", "enum": ["lb", "kg"]},
         "split_rotation": {"type": "array", "items": {"type": "string"}},
         "profile": {"type": "string", "description": "Short free-text profile: age, height, goals, injuries, preferences. Replaces the old one, so include what's still true."}}}},
    {"name": "list_youtube_channels", "description": "List subscribed channels and whether each counts as a finance educator.",
     "input_schema": {"type": "object", "properties": {"finance_only": {"type": "boolean"}}}},
    {"name": "set_finance_channel", "description": "Mark/unmark a subscribed channel as a finance educator used in the market brief.",
     "input_schema": {"type": "object", "properties": {"channel": {"type": "string", "description": "channel name or part of it"},
                                                       "is_finance": {"type": "boolean"}},
                      "required": ["channel", "is_finance"]}},
    {"name": "get_recent_video_summaries", "description": "Summaries, stance and tickers of the user's finance creators' recent videos (newest first). Use for 'what did X say today' questions.",
     "input_schema": {"type": "object", "properties": {
         "hours": {"type": "integer", "description": "look-back window, default 48"},
         "channel": {"type": "string", "description": "optional creator name filter"}}}},
    {"name": "summarize_youtube_video", "description": "Read the transcript of any YouTube video (link or id) and return a summary, stance and tickers.",
     "input_schema": {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]}},
    {"name": "get_latest_market_brief", "description": "The most recent daily market brief and per-video takeaways.",
     "input_schema": {"type": "object", "properties": {}}},
]
ASYNC_TOOLS = {"get_recent_video_summaries", "summarize_youtube_video"}
TOOLS[-1]["cache_control"] = {"type": "ephemeral"}  # caches tools + system prompt prefix


class Agent:
    def __init__(self, cfg: Config, db: DB):
        self.cfg, self.db = cfg, db

    # ------------------------------------------------------------ helpers
    def now(self) -> datetime:
        return datetime.now(self.cfg.tz)

    def _day(self, args: dict) -> str:
        return args.get("date") or self.now().date().isoformat()

    def _unit(self) -> str:
        return nutrition.goals(self.db, self.cfg.defaults)["weight_unit"]

    # ------------------------------------------------------------ tools
    def run_tool(self, name: str, a: dict):
        db, d = self.db, self.cfg.defaults
        now_iso = self.now().isoformat(timespec="seconds")
        today = self.now().date()
        match name:
            case "log_workout":
                return fitness.log_workout(db, self._day(a), now_iso, a["exercises"], a.get("split"), self._unit())
            case "get_recent_workouts":
                return fitness.recent_workouts(db, today, a.get("days", 14))
            case "get_exercise_history":
                return fitness.exercise_history(db, a["exercise"])
            case "delete_sets":
                return {"deleted": fitness.delete_sets(db, a["set_ids"])}
            case "log_food":
                res = nutrition.log_food(db, self._day(a), now_iso, a["items"], a.get("source", "text"))
                res["day"] = nutrition.day_summary(db, self._day(a), d)
                return res
            case "get_nutrition_day":
                return nutrition.day_summary(db, self._day(a), d)
            case "delete_food":
                return {"deleted": nutrition.delete_food(db, a["entry_ids"]),
                        "day": nutrition.day_summary(db, today.isoformat(), d)}
            case "save_meal":
                nutrition.save_meal(db, a["name"], a["items"])
                return {"saved": a["name"]}
            case "log_saved_meal":
                items = nutrition.get_saved_meal(db, a["name"])
                if not items:
                    return {"error": f"No saved meal named '{a['name']}'", "saved_meals": nutrition.list_saved_meals(db)}
                nutrition.log_food(db, self._day(a), now_iso, items, "manual")
                return {"logged": items, "day": nutrition.day_summary(db, self._day(a), d)}
            case "list_saved_meals":
                return nutrition.list_saved_meals(db)
            case "log_weight":
                res = nutrition.log_weight(db, self._day(a), a["weight"], a.get("unit") or self._unit())
                res["trend"] = nutrition.weight_trend(db, today, d)
                return res
            case "get_weight_trend":
                return nutrition.weight_trend(db, today, d, a.get("days", 28))
            case "set_goals":
                for k, v in a.items():
                    db.set_setting(k, v)
                return {"updated": a, "goals": nutrition.goals(db, d)}
            case "list_youtube_channels":
                sql = "SELECT title, is_finance FROM yt_channels WHERE active = 1"
                if a.get("finance_only"):
                    sql += " AND is_finance = 1"
                return [dict(r) for r in db.q(sql + " ORDER BY title")]
            case "set_finance_channel":
                rows = db.q("SELECT channel_id, title FROM yt_channels WHERE title LIKE ?", (f"%{a['channel']}%",))
                if len(rows) != 1:
                    return {"error": "Need exactly one match", "matches": [r["title"] for r in rows]}
                db.run("UPDATE yt_channels SET is_finance = ?, finance_reviewed = 1 WHERE channel_id = ?",
                       (int(a["is_finance"]), rows[0]["channel_id"]))
                return {"channel": rows[0]["title"], "is_finance": a["is_finance"]}
            case "get_latest_market_brief":
                row = db.one("SELECT date, content FROM briefs ORDER BY date DESC LIMIT 1")
                return dict(row) if row else {"error": "No brief generated yet"}
        return {"error": f"unknown tool {name}"}

    async def run_tool_async(self, name: str, a: dict):
        if name == "get_recent_video_summaries":
            return market.recent_video_summaries(self.db, self.now(), a.get("hours", 48), a.get("channel"))
        if name == "summarize_youtube_video":
            return await market.summarize_any(self.db, self.cfg, a["url"])
        return self.run_tool(name, a)

    def _rotation(self) -> list[str]:
        return self.db.get_setting("split_rotation", self.cfg.defaults.get("split_rotation", []))

    # ------------------------------------------------------------ history
    def _history(self, channel_id: int, limit: int = 12) -> list[dict]:
        rows = self.db.q(
            "SELECT role, content FROM chat_history WHERE channel_id = ? ORDER BY id DESC LIMIT ?",
            (channel_id, limit),
        )[::-1]
        msgs: list[dict] = []
        for r in rows:
            if msgs and msgs[-1]["role"] == r["role"]:
                msgs[-1]["content"] += "\n" + r["content"]
            else:
                msgs.append({"role": r["role"], "content": r["content"]})
        while msgs and msgs[0]["role"] != "user":
            msgs.pop(0)
        if msgs and msgs[-1]["role"] == "user":  # dangling turn from a failed reply
            msgs.pop()
        return msgs

    def _remember(self, channel_id: int, role: str, content: str) -> None:
        self.db.run(
            "INSERT INTO chat_history(channel_id, role, content, created_at) VALUES(?,?,?,?)",
            (channel_id, role, content, self.now().isoformat(timespec="seconds")),
        )

    # ------------------------------------------------------------ main loop
    async def handle(self, channel_id: int, channel_name: str, text: str,
                     images: list[tuple[str, str]] | None = None) -> str:
        now = self.now()
        context = f"[{now:%A %Y-%m-%d} {fmt_time(now)} ET · channel #{channel_name} · split rotation: {', '.join(self._rotation())}]"
        content: list[dict] = [
            {"type": "image", "source": {"type": "base64", "media_type": mt, "data": data}}
            for mt, data in (images or [])
        ]
        g = nutrition.goals(self.db, self.cfg.defaults)
        profile = self.db.get_setting("profile")
        context += (f"\n[User: {profile + ' ' if profile else ''}Goals: {g['calorie_goal']} cal, {g['protein_goal']}g protein/day, "
                    f"{g['weight_direction'] or 'no direction set'} toward {g['goal_weight'] or '?'} {g['weight_unit']}]")
        content.append({"type": "text", "text": f"{context}\n{text or '(photo attached)'}"})
        messages = self._history(channel_id) + [{"role": "user", "content": content}]

        reply = ""
        for _ in range(8):  # tool-call rounds
            resp = await llm.create(
                self.cfg.main_model, effort="low", max_tokens=16000,
                system=SYSTEM, tools=TOOLS, messages=messages,
            )
            if resp.stop_reason == "refusal":
                reply = "Sorry, I couldn't process that one."
                break
            if resp.stop_reason == "pause_turn":
                messages.append({"role": "assistant", "content": resp.content})
                continue
            tool_uses = [b for b in resp.content if b.type == "tool_use"]
            if not tool_uses:
                reply = llm.text_of(resp)
                break
            messages.append({"role": "assistant", "content": resp.content})
            results = []
            for tu in tool_uses:
                try:
                    out = await self.run_tool_async(tu.name, tu.input)
                    results.append({"type": "tool_result", "tool_use_id": tu.id, "content": json.dumps(out, default=str)})
                except Exception as e:  # report to the model so it can recover
                    log.exception("tool %s failed", tu.name)
                    results.append({"type": "tool_result", "tool_use_id": tu.id, "content": f"Error: {e}", "is_error": True})
            messages.append({"role": "user", "content": results})
        else:
            reply = reply or "I got stuck in a loop on that one. Try rephrasing?"

        self._remember(channel_id, "user", text or "(sent a photo)")
        self._remember(channel_id, "assistant", reply or "(done)")
        return reply or "Done."

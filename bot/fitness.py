"""Workout logging, PRs, progression suggestions, morning check-in."""
from __future__ import annotations

import re
from collections import defaultdict
from datetime import date, timedelta
from statistics import median

from .db import DB

LOWER_BODY = {"legs", "quads", "hamstrings", "glutes", "calves"}


def norm_exercise(name: str) -> str:
    return " ".join(name.lower().strip().split())


# --- matching what the user calls an exercise to the name it was logged under ---
# Applied to lowercase text with punctuation already turned into spaces.
_PHRASES = [(re.compile(rf"\b{pat}\b"), rep) for pat, rep in [
    (r"hammer strength", "hammerstrength"), (r"life fitness", "lifefitness"),  # "hammer" alone is a curl
    (r"(pull|push|chin|sit|step) (up|down)(s?)", r"\1\2\3"),
    (r"lat raise(s?)", r"lateral raise\1"),
    (r"db", "dumbbell"), (r"bb", "barbell"), (r"rdls?", "romanian deadlift"), (r"ohp", "overhead press"),
]]
_IRREGULAR = {"calves": "calf", "flies": "fly", "flyes": "fly", "flye": "fly", "flys": "fly"}
# Brand and equipment words say less about which exercise it is than the movement words do.
_MINOR = {"hammerstrength", "lifefitness", "technogym", "hoist", "cybex", "precor", "matrix", "nautilus",
          "cable", "machine", "dumbbell", "barbell", "rope", "the", "a", "on", "with"}
MATCH_THRESHOLD = 0.5


def exercise_tokens(name: str) -> frozenset[str]:
    """Words of an exercise name, ignoring order, hyphens, plurals and common abbreviations."""
    text = " ".join(re.sub(r"[^a-z0-9]+", " ", name.lower()).split())
    for pat, rep in _PHRASES:
        text = pat.sub(rep, text)
    out = set()
    for w in text.split():
        w = _IRREGULAR.get(w, w)
        if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
            w = w[:-1]
        out.add(w)
    return frozenset(out)


def _weight(tokens: frozenset[str]) -> float:
    return sum(0.5 if t in _MINOR else 1.0 for t in tokens)


def _similarity(a: frozenset[str], b: frozenset[str]) -> float:
    """0..1 overlap. Sharing only a brand or 'cable' isn't a match."""
    shared = a & b
    if not shared - _MINOR:
        return 0.0
    return 2 * _weight(shared) / (_weight(a) + _weight(b))


# How brand names are written, and what to drop when a button has room for only a few words.
BRANDS = {"hammer strength": "Hammer Strength", "life fitness": "Life Fitness", "technogym": "Technogym",
          "hoist": "Hoist", "cybex": "Cybex", "precor": "Precor", "matrix": "Matrix", "nautilus": "Nautilus"}


def pretty_name(exercise: str) -> str:
    out = exercise
    for brand, nice in BRANDS.items():
        out = re.sub(rf"\b{brand}\b", nice, out)
    out = re.sub(r"\bmts\b", "MTS", out)
    return out[:1].upper() + out[1:]


def short_name(exercise: str) -> str:
    """Without the brand, unless that leaves nothing."""
    out = " ".join(re.sub(rf"\b({'|'.join(BRANDS)})\b", " ", exercise).split()) or exercise
    return re.sub(r"\bmts\b", "MTS", out)


def fmt_sets(sets: list[dict]) -> str:
    """115 x 15, 14, 12 with a new group for each change of weight; warm-ups marked."""
    groups: list[tuple[tuple, list[str]]] = []
    for s in sets:
        key = (s["weight"], bool(s.get("is_warmup")))
        if not groups or groups[-1][0] != key:
            groups.append((key, []))
        groups[-1][1].append(str(s["reps"]))
    return " · ".join((f"{w:g} × {', '.join(reps)}" if w > 0 else f"{', '.join(reps)} reps") + (" (warm-up)" if warm else "")
                      for (w, warm), reps in groups)


def known_exercises(db: DB) -> list[str]:
    """Every logged exercise name, most recently done first."""
    return [r["exercise"] for r in db.q(
        "SELECT s.exercise FROM sets s JOIN workouts w ON w.id = s.workout_id "
        "GROUP BY s.exercise ORDER BY max(w.date) DESC, max(s.id) DESC")]


def match_exercises(db: DB, query: str) -> list[str]:
    """Logged names that could be what the user means, best first. An identical name always wins."""
    name, tokens = norm_exercise(query), exercise_tokens(query)
    scored = [(2.0 if ex == name else _similarity(tokens, exercise_tokens(ex)), ex) for ex in known_exercises(db)]
    # sort is stable, so ties stay in most-recent-first order
    return [ex for score, ex in sorted(scored, key=lambda t: -t[0]) if score >= MATCH_THRESHOLD]


def resolve_exercise(db: DB, name: str) -> str:
    """The already-logged spelling of this name ("cable lateral raises" -> "lateral cable raise"),
    or the name itself. Only the same words count; anything looser could merge different machines."""
    norm, tokens = norm_exercise(name), exercise_tokens(name)
    known = known_exercises(db)
    if norm in known:
        return norm
    return next((ex for ex in known if exercise_tokens(ex) == tokens), norm)


def e1rm(weight: float, reps: int) -> float:
    """Epley estimated one-rep max. Bodyweight sets (weight 0) return 0."""
    if weight <= 0 or reps <= 0:
        return 0.0
    if reps == 1:
        return float(weight)
    return round(weight * (1 + reps / 30), 1)


def get_or_create_workout(db: DB, day: str, split: str | None = None) -> int:
    row = db.one("SELECT id, split FROM workouts WHERE date = ?", (day,))
    if row:
        if split and not row["split"]:
            db.run("UPDATE workouts SET split = ? WHERE id = ?", (split, row["id"]))
        return row["id"]
    return db.run("INSERT INTO workouts(date, split) VALUES(?, ?)", (day, split))


def _bests(db: DB, exercise: str) -> tuple[float, float]:
    rows = db.q("SELECT weight, reps FROM sets WHERE exercise = ? AND is_warmup = 0", (exercise,))
    best_e1rm = max((e1rm(r["weight"], r["reps"]) for r in rows), default=0.0)
    best_weight = max((r["weight"] for r in rows), default=0.0)
    return best_e1rm, best_weight


def log_workout(
    db: DB,
    day: str,
    now_iso: str,
    exercises: list[dict],
    split: str | None = None,
    default_unit: str = "lb",
) -> dict:
    """exercises: [{name, muscle_group?, sets: [{reps, weight?, unit?, warmup?}]}]
    Warm-up sets are stored but excluded from PRs, progression and volume."""
    workout_id = get_or_create_workout(db, day, split)
    logged, prs, new = [], [], {}
    for ex in exercises:
        name = resolve_exercise(db, ex["name"])
        similar = match_exercises(db, name)
        if name not in similar:
            new[name] = similar[:3]
        prev_e1rm, prev_weight = _bests(db, name)
        had_history = prev_e1rm > 0 or prev_weight > 0
        top_e1rm, top_weight = 0.0, 0.0
        for s in ex.get("sets", []):
            reps, weight = int(s["reps"]), float(s.get("weight") or 0)
            unit = s.get("unit") or default_unit
            warmup = bool(s.get("warmup"))
            set_id = db.run(
                "INSERT INTO sets(workout_id, exercise, muscle_group, reps, weight, unit, logged_at, is_warmup) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                (workout_id, name, ex.get("muscle_group"), reps, weight, unit, now_iso, int(warmup)),
            )
            logged.append({"id": set_id, "exercise": name, "reps": reps, "weight": weight, "unit": unit,
                           "warmup": warmup})
            if warmup:
                continue
            top_e1rm = max(top_e1rm, e1rm(weight, reps))
            top_weight = max(top_weight, weight)
        if had_history:
            if top_weight > prev_weight:
                prs.append(f"{name}: heaviest ever {top_weight:g} (prev {prev_weight:g})")
            elif top_e1rm > prev_e1rm:
                prs.append(f"{name}: new est. 1RM {top_e1rm:g} (prev {prev_e1rm:g})")
    out = {"workout_id": workout_id, "date": day, "sets_logged": logged, "personal_records": prs}
    if new:
        out["first_time_logged"] = [{"exercise": n, "similar_already_logged": sim} for n, sim in new.items()]
    return out


def delete_sets(db: DB, set_ids: list[int]) -> int:
    n = 0
    for sid in set_ids:
        n += db.conn.execute("DELETE FROM sets WHERE id = ?", (sid,)).rowcount
    db.conn.commit()
    db.run("DELETE FROM workouts WHERE id NOT IN (SELECT DISTINCT workout_id FROM sets)")
    return n


def find_exercise_history(db: DB, query: str) -> dict:
    """History for whichever logged exercise best matches the user's wording, plus the runners-up.
    With no match, returns every logged name so "not found" is never mistaken for "never done"."""
    matches = match_exercises(db, query)
    if not matches:
        return {"exercise": None, "note": "No logged name is close to this wording. It may be logged under "
                "a different name, so check all_logged_exercises.", "all_logged_exercises": known_exercises(db)}
    best = matches[0]
    return {
        "exercise": best,
        "match": "same name" if exercise_tokens(best) == exercise_tokens(query) else "closest name",
        "sessions": exercise_history(db, best),
        "other_matches": [{"exercise": ex, "last_session": exercise_history(db, ex, 1)[0]} for ex in matches[1:4]],
    }


def exercise_history(db: DB, exercise: str, sessions: int = 6) -> list[dict]:
    """Recent sessions of one exercise, by its exact logged name."""
    rows = db.q(
        "SELECT w.date, s.reps, s.weight, s.unit, s.is_warmup FROM sets s JOIN workouts w ON w.id = s.workout_id "
        "WHERE s.exercise = ? ORDER BY w.date DESC, s.id",
        (norm_exercise(exercise),),
    )
    by_date: dict[str, list] = {}
    for r in rows:
        by_date.setdefault(r["date"], []).append(r)
    out = []
    for d, rs in list(by_date.items())[:sessions]:
        out.append({
            "date": d,
            "sets": [f"{r['weight']:g}{r['unit']} x {r['reps']}" + (" (warm-up)" if r["is_warmup"] else "") for r in rs],
            "best_e1rm": max((e1rm(r["weight"], r["reps"]) for r in rs if not r["is_warmup"]), default=0),
        })
    return out


def recent_workouts(db: DB, today: date, days: int = 14) -> list[dict]:
    since = (today - timedelta(days=days)).isoformat()
    out = []
    for w in db.q("SELECT * FROM workouts WHERE date >= ? ORDER BY date DESC", (since,)):
        sets = db.q("SELECT id, exercise, reps, weight, unit, is_warmup FROM sets WHERE workout_id = ? ORDER BY id", (w["id"],))
        out.append({
            "date": w["date"],
            "split": w["split"],
            "sets": [dict(s) for s in sets],
        })
    return out


def rep_goal(db: DB, defaults: dict) -> int | None:
    """Reps to hit before adding weight, or None to go by what the user usually does."""
    return int(db.get_setting("rep_target", defaults.get("rep_target")) or 0) or None


def exercises_of(db: DB, set_ids: list[int]) -> list[str]:
    """Exercises of these sets, in the order logged. Sets deleted since are skipped."""
    if not set_ids:
        return []
    marks = ",".join("?" * len(set_ids))
    return [r["exercise"] for r in db.q(
        f"SELECT exercise FROM sets WHERE id IN ({marks}) GROUP BY exercise ORDER BY min(id)", tuple(set_ids))]


def exercises_on(db: DB, day: str) -> set[str]:
    return {r["exercise"] for r in db.q("SELECT DISTINCT s.exercise FROM sets s JOIN workouts w ON w.id = s.workout_id "
                                        "WHERE w.date = ?", (day,))}


def last_session(db: DB, exercise: str, before: str) -> dict | None:
    """The latest session of an exercise before a date: {exercise, date, split, muscle_group, set_id, sets}.
    set_id is its first working set, which is enough to find it again."""
    w = db.one("SELECT w.id, w.date, w.split FROM workouts w JOIN sets s ON s.workout_id = w.id "
               "WHERE s.exercise = ? AND s.is_warmup = 0 AND w.date < ? ORDER BY w.date DESC LIMIT 1", (exercise, before))
    if not w:
        return None
    sets = [dict(r) for r in db.q("SELECT id, reps, weight, unit, muscle_group FROM sets WHERE workout_id = ? "
                                  "AND exercise = ? AND is_warmup = 0 ORDER BY id", (w["id"], exercise))]
    return {"exercise": exercise, "date": w["date"], "split": w["split"], "muscle_group": sets[0]["muscle_group"],
            "set_id": sets[0]["id"], "sets": sets}


def day_plan(db: DB, day: str, rotation: list[str] | None = None) -> dict | None:
    """Today's workout against the last one of the same split: {split, last_day, done, left}. None if
    there's nothing to compare. `left` holds the sessions still to come, in the order they were done.
    With a rotation it also works before anything is logged, for the split that's up next."""
    today = db.one("SELECT id, split FROM workouts WHERE date = ?", (day,))
    split = today["split"] if today else next_split_on(db, day, rotation or [])
    if not split:
        return None
    prev = db.one("SELECT id, date FROM workouts WHERE lower(split) = lower(?) AND date < ? ORDER BY date DESC LIMIT 1",
                  (split, day))
    if not prev:
        return None
    names = "SELECT exercise FROM sets WHERE workout_id = ? AND is_warmup = 0 GROUP BY exercise ORDER BY min(id)"
    done = [r["exercise"] for r in db.q(names, (today["id"],))] if today else []
    left = [r["exercise"] for r in db.q(names, (prev["id"],)) if r["exercise"] not in done]
    return {"split": split, "last_day": prev["date"], "done": done, "left": [last_session(db, ex, day) for ex in left]}


def next_sets(db: DB, exercise: str, day: str, rep_target: int | None) -> tuple[str, list[dict]]:
    """What to do after the session on this day: (advice, the sets it comes to)."""
    rows = [dict(r) for r in db.q(
        "SELECT s.reps, s.weight, s.muscle_group, w.split FROM sets s JOIN workouts w ON w.id = s.workout_id "
        "WHERE w.date = ? AND s.exercise = ? AND s.is_warmup = 0 ORDER BY s.id", (day, exercise))]
    lower = any((r["muscle_group"] or "").lower() in LOWER_BODY or (r["split"] or "").lower() == "legs" for r in rows)
    return progression(rows, rep_target, lower, _sessions_before(db, exercise, day))


def next_time(db: DB, exercise: str, day: str, rep_target: int | None) -> str:
    return next_sets(db, exercise, day, rep_target)[0]


def plan_lifts(db: DB, plan: dict, rep_target: int | None) -> list[dict]:
    """What to lift for each exercise left in a day_plan: {name, goal, step, last, tip}. step is how much
    more than last time ("+5"), empty when it isn't time to go up yet."""
    short, out = [pretty_name(short_name(s["exercise"])) for s in plan["left"]], []
    for s, name in zip(plan["left"], short):
        tip, goal = next_sets(db, s["exercise"], s["date"], rep_target)
        now, last = (max(x["weight"] for x in sets) for sets in (goal, s["sets"]))
        out.append({"name": pretty_name(s["exercise"]) if short.count(name) > 1 else name, "tip": tip,
                    "goal": f"{now:g} {s['sets'][0]['unit']}" if now > 0 else fmt_sets(goal),
                    "step": f"+{now - last:g}" if now > last else "", "last": fmt_sets(s["sets"])})
    return out


def exercise_day(db: DB, day: str, exercise: str, rep_target: int | None) -> dict:
    """Everything a card says about one exercise on one day: {exercise, sets, record, facts}."""
    sets = [dict(r) for r in db.q(
        "SELECT s.reps, s.weight, s.unit, s.is_warmup FROM sets s JOIN workouts w ON w.id = s.workout_id "
        "WHERE w.date = ? AND s.exercise = ? ORDER BY s.id", (day, exercise))]
    working = [s for s in sets if not s["is_warmup"]]
    before = db.q("SELECT s.reps, s.weight FROM sets s JOIN workouts w ON w.id = s.workout_id "
                  "WHERE w.date < ? AND s.exercise = ? AND s.is_warmup = 0", (day, exercise))
    top, best = (max((s["weight"] for s in x), default=0) for x in (working, before))
    now_1rm, best_1rm = (max((e1rm(s["weight"], s["reps"]) for s in x), default=0) for x in (working, before))
    record, facts = False, []
    if working and top > 0:
        unit = working[0]["unit"]
        if before and top > best > 0:
            record, facts = True, [("Heaviest", f"{top:g} {unit}"), ("Was", f"{best:g} {unit}")]
        elif before and now_1rm > best_1rm > 0:
            record, facts = True, [("Est. 1RM", f"{now_1rm:g} {unit}"), ("Was", f"{best_1rm:g} {unit}")]
        else:
            facts = [("Est. 1RM", f"{now_1rm:g} {unit}")] + ([("Best", f"{best_1rm:g} {unit}")] if best_1rm else [])
    elif working:
        last = last_session(db, exercise, day)
        facts = [("Total reps", str(sum(s["reps"] for s in working)))]
        if last:
            facts.append(("Last time", str(sum(s["reps"] for s in last["sets"]))))
    if len(working) > 1 and (tip := next_time(db, exercise, day, rep_target)):  # after one set it's too early to say
        facts.append(("Next time", tip))
    return {"exercise": exercise, "sets": sets, "record": record, "facts": facts}


def repeat_session(db: DB, day: str, now_iso: str, set_id: int, sets: list[dict] | None = None,
                   split: str | None = None) -> tuple[str, list[int]]:
    """Log the exercise this set belongs to again, with the same sets or the ones given:
    (exercise, new set ids). No ids if it's already logged today, so an old button can't log it twice.
    split is for when this starts the day's workout; without it, the earlier session's is used."""
    src = db.one("SELECT s.exercise, w.date FROM sets s JOIN workouts w ON w.id = s.workout_id WHERE s.id = ?", (set_id,))
    if not src:
        raise LookupError("those sets have been deleted")
    if db.one("SELECT 1 FROM sets s JOIN workouts w ON w.id = s.workout_id WHERE w.date = ? AND s.exercise = ? "
              "AND s.is_warmup = 0", (day, src["exercise"])):
        return src["exercise"], []
    last = last_session(db, src["exercise"], (date.fromisoformat(src["date"]) + timedelta(days=1)).isoformat())
    unit = last["sets"][0]["unit"]
    new = [{"unit": unit, **s} for s in sets] if sets else last["sets"]
    res = log_workout(db, day, now_iso, [{"name": src["exercise"], "muscle_group": last["muscle_group"],
                                          "sets": new}], split or last["split"])
    return src["exercise"], [s["id"] for s in res["sets_logged"]]


def status_line(db: DB, day: str) -> str | None:
    """Today's workout in one line, so the assistant knows what the cards and buttons have shown."""
    rows = db.q("SELECT s.exercise, s.reps, s.weight, s.is_warmup FROM sets s JOIN workouts w ON w.id = s.workout_id "
                "WHERE w.date = ? ORDER BY s.id", (day,))
    if not rows:
        return None
    by_ex: dict[str, list] = defaultdict(list)
    for r in rows:
        by_ex[r["exercise"]].append(dict(r))
    line = "Today's workout so far: " + "; ".join(f"{ex} {fmt_sets(s)}" for ex, s in by_ex.items())
    plan = day_plan(db, day)
    if plan and plan["left"]:
        line += f". Still to come if it goes like the last {plan['split']} day, in order: " + "; ".join(
            f"{s['exercise']} (last time {fmt_sets(s['sets'])})" for s in plan["left"])
    return line


WEIGH_IN_LINE = "⚖️ Don't forget to weigh in (after the bathroom, before eating)."


def next_split(rotation: list[str], last_split: str | None) -> str | None:
    if not rotation:
        return None
    if not last_split or last_split.lower() not in [r.lower() for r in rotation]:
        return rotation[0]
    idx = [r.lower() for r in rotation].index(last_split.lower())
    return rotation[(idx + 1) % len(rotation)]


def weight_step(weight: float, lower_body: bool) -> float:
    """Roughly 3-10% more, so a light lift doesn't jump by a third."""
    if lower_body:
        return 10 if weight >= 150 else 5
    return 5 if weight >= 50 else 2.5


def progression(sets: list[dict], rep_target: int | None, lower_body: bool,
                earlier: list[list[dict]] | None = None) -> tuple[str, list[dict]]:
    """What to do next time: (advice, the sets it comes to).
    sets: [{reps, weight}] from the last session of one exercise; earlier: the sessions before it.
    Without a rep_target the goal is the reps the user normally does on this exercise, and a weight
    has to be handled in two sessions before going up."""
    if not sets:
        return "", []

    def at(weight: float, reps: list[int]) -> list[dict]:
        return [{"weight": weight, "reps": r} for r in reps]

    earlier = earlier or []
    done = [s["reps"] for s in sets]
    top = max(s["weight"] for s in sets)
    if top <= 0:
        return "add a rep per set", at(0, [r + 1 for r in done])
    working = [s["reps"] for s in sets if s["weight"] == top]
    goal = rep_target or round(median(s["reps"] for session in [sets, *earlier] for s in session))
    if min(working) < goal:
        # two more reps at most: 10 to 15 isn't one session's progress
        aim = rep_target or min(goal, min(working) + 2)
        return f"stay at {top:g}, aim for {aim} reps on every set", at(top, [aim] * len(sets))
    if len(working) < len(sets):
        return f"use {top:g} on every set", at(top, [min(working)] * len(sets))
    held_before = any(all(s["weight"] >= top and s["reps"] >= goal for s in session) for session in earlier if session)
    if rep_target or held_before:
        step = weight_step(top, lower_body)
        return f"try {top + step:g} (+{step:g})", at(top + step, done)
    return f"one more day at {top:g} for {min(working)} reps, then go up", at(top, done)


def suggest_progression(sets: list[dict], rep_target: int | None, lower_body: bool,
                        earlier: list[list[dict]] | None = None) -> str:
    return progression(sets, rep_target, lower_body, earlier)[0]


def _sessions_before(db: DB, exercise: str, day: str, n: int = 2) -> list[list[dict]]:
    """Working sets of the n sessions of an exercise before a date, newest first."""
    out = []
    for w in db.q("SELECT DISTINCT w.id, w.date FROM workouts w JOIN sets s ON s.workout_id = w.id "
                  "WHERE s.exercise = ? AND s.is_warmup = 0 AND w.date < ? ORDER BY w.date DESC LIMIT ?",
                  (exercise, day, n)):
        out.append([dict(r) for r in db.q("SELECT reps, weight FROM sets WHERE workout_id = ? AND exercise = ? "
                                          "AND is_warmup = 0", (w["id"], exercise))])
    return out


def next_split_on(db: DB, day: str, rotation: list[str]) -> str | None:
    last = db.one("SELECT split FROM workouts WHERE date < ? ORDER BY date DESC LIMIT 1", (day,))
    return next_split(rotation, last["split"] if last else None)


def weekly_volume(db: DB, start: date, end: date) -> dict[str, int]:
    rows = db.q(
        "SELECT coalesce(s.muscle_group, 'other') AS g, count(*) AS n FROM sets s JOIN workouts w ON w.id = s.workout_id "
        "WHERE w.date BETWEEN ? AND ? AND s.is_warmup = 0 GROUP BY g ORDER BY n DESC",
        (start.isoformat(), end.isoformat()),
    )
    return {r["g"]: r["n"] for r in rows}


COMPOUND = {"press", "squat", "deadlift", "row", "pulldown", "pullup", "chinup", "dip", "lunge", "thrust"}


def main_lifts(db: DB, since: date, n: int = 6) -> list[str]:
    """Weighted lifts done at least twice since a date: big compound lifts first, then by how often."""
    rows = db.q("SELECT s.exercise, count(DISTINCT w.date) AS c, max(w.date) AS last FROM sets s "
                "JOIN workouts w ON w.id = s.workout_id WHERE s.weight > 0 AND s.is_warmup = 0 AND w.date >= ? "
                "GROUP BY s.exercise HAVING c > 1 ORDER BY c DESC, last DESC", (since.isoformat(),))
    # sorted() is stable, so each half keeps the most-often-first order
    return [r["exercise"] for r in sorted(rows, key=lambda r: not exercise_tokens(r["exercise"]) & COMPOUND)][:n]


def e1rm_series(db: DB, exercise: str, since: date) -> list[tuple[str, float]]:
    rows = db.q(
        "SELECT w.date, s.weight, s.reps FROM sets s JOIN workouts w ON w.id = s.workout_id "
        "WHERE s.exercise = ? AND w.date >= ? AND s.is_warmup = 0 ORDER BY w.date",
        (exercise, since.isoformat()),
    )
    best: dict[str, float] = {}
    for r in rows:
        best[r["date"]] = max(best.get(r["date"], 0), e1rm(r["weight"], r["reps"]))
    return sorted(best.items())

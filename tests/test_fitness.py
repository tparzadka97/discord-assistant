from datetime import date

import pytest

from bot import fitness


def test_e1rm():
    assert fitness.e1rm(200, 1) == 200
    assert fitness.e1rm(185, 8) == round(185 * (1 + 8 / 30), 1)
    assert fitness.e1rm(0, 10) == 0


def test_log_and_pr(db):
    fitness.log_workout(db, "2026-11-02", "t", [{"name": "Bench Press", "muscle_group": "chest",
                                                  "sets": [{"reps": 8, "weight": 185}] * 3}], "push")
    # no PRs on the very first session
    r = fitness.log_workout(db, "2026-11-05", "t", [{"name": "bench press", "sets": [{"reps": 6, "weight": 195}]}], "push")
    assert r["personal_records"] and "heaviest" in r["personal_records"][0]
    r = fitness.log_workout(db, "2026-11-08", "t", [{"name": "bench press", "sets": [{"reps": 12, "weight": 185}]}], "push")
    assert r["personal_records"] and "1RM" in r["personal_records"][0]


def test_same_day_appends_to_one_workout(db):
    a = fitness.log_workout(db, "2026-11-08", "t", [{"name": "squat", "sets": [{"reps": 5, "weight": 225}]}], "legs")
    b = fitness.log_workout(db, "2026-11-08", "t", [{"name": "leg press", "sets": [{"reps": 10, "weight": 400}]}])
    assert a["workout_id"] == b["workout_id"]


def test_delete_sets_cleans_empty_workout(db):
    r = fitness.log_workout(db, "2026-11-08", "t", [{"name": "squat", "sets": [{"reps": 5, "weight": 225}]}])
    fitness.delete_sets(db, [s["id"] for s in r["sets_logged"]])
    assert db.one("SELECT count(*) n FROM workouts")["n"] == 0


def test_next_split():
    rot = ["push", "pull", "legs"]
    assert fitness.next_split(rot, None) == "push"
    assert fitness.next_split(rot, "Push") == "pull"
    assert fitness.next_split(rot, "legs") == "push"
    assert fitness.next_split(rot, "cardio") == "push"


def test_progression():
    assert "+5" in fitness.suggest_progression([{"reps": 8, "weight": 185}] * 3, 8, False)
    assert "+10" in fitness.suggest_progression([{"reps": 8, "weight": 225}] * 3, 8, True)
    assert "stay" in fitness.suggest_progression([{"reps": 8, "weight": 185}, {"reps": 6, "weight": 185}], 8, False)


def test_whats_up_next(db):
    fitness.log_workout(db, "2026-11-05", "t", [{"name": "bench press", "muscle_group": "chest",
                                                  "sets": [{"reps": 8, "weight": 185}] * 3}], "push")
    fitness.log_workout(db, "2026-11-06", "t", [{"name": "barbell row", "sets": [{"reps": 8, "weight": 155}]}], "pull")
    fitness.log_workout(db, "2026-11-07", "t", [{"name": "squat", "sets": [{"reps": 5, "weight": 275}]}], "legs")
    plan = fitness.day_plan(db, "2026-11-08", ["push", "pull", "legs"])
    assert plan["split"] == "push" and fitness.plan_lifts(db, plan, 8) == [
        {"name": "Bench press", "tip": "try 190 (+5)", "goal": "190 lb", "step": "+5", "last": "185 × 8, 8, 8"}]


def test_warmups_excluded(db):
    fitness.log_workout(db, "2026-11-02", "t", [{"name": "bench press", "sets": [{"reps": 8, "weight": 185}]}], "push")
    r = fitness.log_workout(db, "2026-11-09", "t", [{"name": "bench press", "sets": [
        {"reps": 10, "weight": 95, "warmup": True}, {"reps": 5, "weight": 135, "warmup": True},
        {"reps": 8, "weight": 185}]}], "push")
    assert r["personal_records"] == []
    assert fitness.weekly_volume(db, date(2026, 11, 9), date(2026, 11, 9)) == {"other": 1}
    hist = fitness.exercise_history(db, "bench press")
    assert hist[0]["best_e1rm"] == fitness.e1rm(185, 8) and "(warm-up)" in hist[0]["sets"][0]
    [lift] = fitness.plan_lifts(db, fitness.day_plan(db, "2026-11-12", ["push"]), 8)
    assert lift["last"] == "185 × 8"


# Names as they were logged, and what was typed when the bot claimed they didn't exist.
LOGGED = ["hammer strength close-grip lat pulldown", "hammer strength seated cable row",
          "life fitness close-grip cable row", "hammer strength rear delt cable machine", "pull-up",
          "hammer strength cable bicep curl", "cable rope hammer curl", "life fitness hip abduction",
          "life fitness hip adduction", "hoist pec fly", "life fitness lateral cable raise",
          "cable lateral raise", "lateral raise", "technogym incline chest press", "bench press",
          "technogym incline bench press machine", "life fitness shoulder cable press"]


@pytest.fixture
def gym(db):
    for i, name in enumerate(LOGGED):
        fitness.log_workout(db, f"2026-11-{i + 1:02d}", "t", [{"name": name, "sets": [{"reps": 10, "weight": 100}]}])
    return db


@pytest.mark.parametrize("said, logged", [
    ("close grip lat pulldowns", "hammer strength close-grip lat pulldown"),
    ("hammer strength close grip cable pulldowns", "hammer strength close-grip lat pulldown"),
    ("Hammer Strength close grip pull down", "hammer strength close-grip lat pulldown"),
    ("close grip cable row", "life fitness close-grip cable row"),
    ("close grip seated cable row", "life fitness close-grip cable row"),
    ("life fitness cable lateral raise", "life fitness lateral cable raise"),
    ("pull ups", "pull-up"), ("Pullups", "pull-up"),
    ("hammer curls", "cable rope hammer curl"),
    ("hip abduction", "life fitness hip abduction"), ("hip adduction", "life fitness hip adduction"),
    ("lat raises", "lateral raise"), ("bench press", "bench press"),
])
def test_finds_exercise_however_its_worded(gym, said, logged):
    res = fitness.find_exercise_history(gym, said)
    assert res["exercise"] == logged and res["sessions"]


def test_history_does_not_mix_exercises(gym):
    # "bench press" used to pull in every name containing those words
    assert [s["date"] for s in fitness.find_exercise_history(gym, "bench press")["sessions"]] == ["2026-11-15"]


def test_no_match_lists_everything_logged(gym):
    res = fitness.find_exercise_history(gym, "squat")
    assert res["exercise"] is None and set(res["all_logged_exercises"]) == set(LOGGED)
    # a shared brand or "cable" alone is not a match
    assert fitness.match_exercises(gym, "hammer strength cable crunch") == []


def test_logging_reuses_the_existing_name(gym):
    def log(name):
        return fitness.log_workout(gym, "2026-12-01", "t", [{"name": name, "sets": [{"reps": 10, "weight": 110}]}])

    r = log("Life Fitness cable lateral raises")
    assert r["sets_logged"][0]["exercise"] == "life fitness lateral cable raise"
    assert r["personal_records"] and "first_time_logged" not in r
    # a missing brand could be another machine: keep it separate, but point out the likely match
    r = log("close grip lat pulldown")
    assert r["sets_logged"][0]["exercise"] == "close grip lat pulldown"
    assert r["first_time_logged"][0]["similar_already_logged"][0] == "hammer strength close-grip lat pulldown"


def _s(weight, *reps):
    return [{"weight": weight, "reps": r} for r in reps]


@pytest.mark.parametrize("last, earlier, expected", [
    (_s(70, 10, 10, 10), [_s(80, 12, 12, 12)], "stay at 70, aim for 11"),       # used to do more reps than this
    (_s(70, 10, 10, 10), [_s(70, 10, 10, 10)], "try 75"),                     # held twice: small step on a light lift
    (_s(85, 10, 10, 10), [_s(70, 10, 10, 10)], "one more day at 85 for 10 reps"),  # first time at this weight
    (_s(115, 15, 14, 12), [_s(85, 15, 15, 15)], "stay at 115, aim for 14"),
    (_s(130, 10, 10, 10), [_s(100, 15, 15, 15), _s(115, 15, 15, 15)], "stay at 130, aim for 12"),
    (_s(80, 10) + _s(85, 10, 10), [_s(80, 10, 10, 10)], "use 85 on every set"),
    (_s(0, 11, 11, 11), [], "add a rep"),
])
def test_progression_from_usual_reps(last, earlier, expected):
    tip = fitness.suggest_progression(last, None, False, earlier)
    assert expected in tip


def test_weight_steps_fit_the_lift():
    assert fitness.weight_step(15, False) == 2.5 and fitness.weight_step(155, False) == 5
    assert fitness.weight_step(70, True) == 5 and fitness.weight_step(180, True) == 10

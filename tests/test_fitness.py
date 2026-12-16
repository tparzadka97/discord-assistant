from datetime import date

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


def test_morning_checkin(db):
    fitness.log_workout(db, "2026-11-05", "t", [{"name": "bench press", "muscle_group": "chest",
                                                  "sets": [{"reps": 8, "weight": 185}] * 3}], "push")
    fitness.log_workout(db, "2026-11-06", "t", [{"name": "barbell row", "sets": [{"reps": 8, "weight": 155}]}], "pull")
    fitness.log_workout(db, "2026-11-07", "t", [{"name": "squat", "sets": [{"reps": 5, "weight": 275}]}], "legs")
    text = fitness.morning_checkin(db, date(2026, 11, 8), ["push", "pull", "legs"], 8, weighed_in=False)
    assert "**push**" in text and "bench press" in text and "190" in text and "weigh in" in text


def test_warmups_excluded(db):
    fitness.log_workout(db, "2026-11-02", "t", [{"name": "bench press", "sets": [{"reps": 8, "weight": 185}]}], "push")
    r = fitness.log_workout(db, "2026-11-09", "t", [{"name": "bench press", "sets": [
        {"reps": 10, "weight": 95, "warmup": True}, {"reps": 5, "weight": 135, "warmup": True},
        {"reps": 8, "weight": 185}]}], "push")
    assert r["personal_records"] == []
    assert fitness.weekly_volume(db, date(2026, 11, 9), date(2026, 11, 9)) == {"other": 1}
    hist = fitness.exercise_history(db, "bench press")
    assert hist[0]["best_e1rm"] == fitness.e1rm(185, 8) and "(warm-up)" in hist[0]["sets"][0]
    text = fitness.morning_checkin(db, date(2026, 11, 12), ["push"], 8, weighed_in=True)
    assert "95x10" not in text and "185x8" in text

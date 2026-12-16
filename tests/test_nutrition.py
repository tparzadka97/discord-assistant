from datetime import date, timedelta

from bot import nutrition


def test_totals_and_remaining(db, defaults):
    nutrition.log_food(db, "2026-11-08", "t", [{"name": "eggs", "calories": 210, "protein": 18},
                                               {"name": "toast", "calories": 150, "protein": 5}])
    s = nutrition.day_summary(db, "2026-11-08", defaults)
    assert s["totals"]["calories"] == 360
    assert s["calories_remaining"] == 2040 and s["protein_remaining"] == 157


def test_goal_override(db, defaults):
    db.set_setting("calorie_goal", 2000)
    assert nutrition.day_summary(db, "2026-11-08", defaults)["calorie_goal"] == 2000


def test_reminder_text(db, defaults):
    d = "2026-11-08"
    assert "Nothing logged" in nutrition.reminder_text(nutrition.day_summary(db, d, defaults), "22:00")
    nutrition.log_food(db, d, "t", [{"name": "x", "calories": 1800, "protein": 120}])
    msg = nutrition.reminder_text(nutrition.day_summary(db, d, defaults), "22:00")
    assert "600 cal" in msg and "60g protein" in msg
    nutrition.log_food(db, d, "t", [{"name": "y", "calories": 700, "protein": 70}])
    assert nutrition.reminder_text(nutrition.day_summary(db, d, defaults), "22:00") is None


def test_saved_meals(db):
    nutrition.save_meal(db, "Usual Breakfast", [{"name": "oats", "calories": 300, "protein": 10}])
    assert nutrition.get_saved_meal(db, "usual breakfast")[0]["name"] == "oats"
    assert nutrition.get_saved_meal(db, "breakfast") is not None


def test_weight_relog_overwrites(db):
    nutrition.log_weight(db, "2026-11-08", 185.0, "lb")
    nutrition.log_weight(db, "2026-11-08", 184.2, "lb")
    assert db.one("SELECT count(*) n, weight FROM weights")["weight"] == 184.2


def test_moving_average():
    pts = [("2026-11-01", 186), ("2026-11-04", 185), ("2026-11-07", 184)]
    assert nutrition.moving_average(pts, date(2026, 11, 7)) == 185.0
    assert nutrition.moving_average(pts, date(2026, 10, 1)) is None


def test_maintenance_estimate():
    # eating 2300 and losing 1 lb/week -> maintenance ~2800
    assert nutrition.estimate_maintenance(2300, -1.0, "lb") == 2800
    assert nutrition.estimate_maintenance(2300, 0, "lb") == 2300


def test_cut_stall_insight(db, defaults):
    today = date(2026, 11, 22)
    db.set_setting("weight_direction", "cut")
    for i in range(14):
        d = (today - timedelta(days=14 - i)).isoformat()
        nutrition.log_weight(db, d, 185.0, "lb")
        nutrition.log_food(db, d, "t", [{"name": "food", "calories": 2300, "protein": 150}])
    nutrition.log_weight(db, today.isoformat(), 185.0, "lb")
    t = nutrition.weight_trend(db, today, defaults)
    assert t["change_per_week"] == 0
    assert "not losing" in t["insight"] and "1800" in t["insight"]

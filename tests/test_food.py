from datetime import UTC, datetime, timedelta

import pytest

NOW = datetime.now(UTC)
MEAL = dict(request_id="r1", name="Гречка с курицей", eaten_at=NOW.strftime("%Y-%m-%dT00:00"), kcal=518, protein_g=42,
            fat_g=14, carbs_g=56, source="photo", confidence="medium", nutrients={"fiber_g": 6},
            items=[{"name": "Гречка", "grams": 200}])  # fmt: skip


@pytest.fixture
def access(hub):
    token = hub.connect()["access_token"]
    hub.run(hub.sync.refresh, hub.user()["id"])
    return token


def test_remaining_today(hub, access):
    hub.call(access, "set_targets", kcal_delta=-400, protein_g=150, fat_g=70)
    day = hub.call(access, "log_meal", **MEAL)["day"]
    # 1800 за полные сутки (не 900 набежавших) + 500 × 0,8 − 400 = 1800
    assert day["allowance_kcal"] == 1800
    assert day["remaining"]["kcal"] == 1282
    assert day["remaining"]["protein_g"] == 108 and day["remaining"]["fat_g"] == 56
    assert day["remaining"]["carbs_g"] == 142.5 - 56
    assert day["nutrients"]["fiber_g"] == {"total": 6, "known_meals": 1}


def test_repeat_does_not_duplicate(hub, access):
    first = hub.call(access, "log_meal", **MEAL)
    again = hub.call(access, "log_meal", **MEAL)
    assert again["already_saved"] and again["meal"]["id"] == first["meal"]["id"]
    assert again["day"]["eaten"]["kcal"] == 518


@pytest.mark.parametrize("change,message", [
    ({"kcal": 900}, "не сходятся"), ({"kcal": -1}, "от 0"), ({"nutrients": {"fiber": 1}}, "неизвестные"),
    ({"eaten_at": "вчера"}, "ISO"), ({"name": " "}, "name"),
    ({"eaten_at": (NOW + timedelta(days=2)).isoformat()}, "не наступило"),
])  # fmt: skip
def test_bad_meals_are_refused(hub, access, change, message):
    with pytest.raises(AssertionError, match=message):
        hub.call(access, "log_meal", **{**MEAL, **change})
    assert hub.call(access, "find_meals")["meals"] == []


def test_edit_find_delete(hub, access):
    meal_id = hub.call(access, "log_meal", **MEAL)["meal"]["id"]
    fixed = hub.call(access, "update_meal", meal_id=meal_id, kcal=608, fat_g=24)
    assert fixed["meal"]["kcal"] == 608 and fixed["meal"]["items"][0]["name"] == "Гречка"
    assert hub.call(access, "find_meals", query="ГРЕЧКА кур")["meals"][0]["id"] == meal_id
    assert "more" not in hub.call(access, "find_meals", limit=1)
    second = hub.call(access, "log_meal", **{**MEAL, "request_id": "second"})["meal"]["id"]
    cut = hub.call(access, "find_meals", limit=1)
    assert len(cut["meals"]) == 1 and cut["more"]
    hub.call(access, "delete_meal", meal_id=second)
    assert hub.call(access, "delete_meal", meal_id=meal_id)["day"]["eaten"]["kcal"] == 0


def test_people_do_not_see_each_other(hub, access):
    meal_id = hub.call(access, "log_meal", **MEAL)["meal"]["id"]
    hub.call(access, "manage_access", action="add", email="friend@example.com")
    friend = hub.connect("friend@example.com")["access_token"]
    assert hub.call(friend, "find_meals")["meals"] == []
    with pytest.raises(AssertionError, match="не найдена"):
        hub.call(friend, "delete_meal", meal_id=meal_id)


def test_finished_day_and_old_targets(hub, access):
    yesterday = str((NOW - timedelta(days=1)).date())
    hub.call(access, "log_meal", **{**MEAL, "eaten_at": f"{yesterday}T12:00"})
    hub.call(access, "set_targets", kcal_delta=300, active_factor=1)
    day = hub.call(access, "get_day_balance", day=yesterday)
    assert day["balance_kcal"] == 518 - 2200 and day["balance_kind"] == "deficit"
    assert not day["target"]["is_set"]


def test_factor_estimate_from_weight(hub, access):
    db, user = hub.db, hub.user()
    today = NOW.date()
    hub.run(hub.sync.store, user["id"], "summary", today - timedelta(days=28), today)
    for i in range(1, 29):
        day = today - timedelta(days=i)
        hub.call(access, "log_meal", **{**MEAL, "request_id": f"d{i}", "eaten_at": f"{day}T12:00", "kcal": 1600,
                                       "protein_g": 100, "fat_g": 66, "carbs_g": 150})  # fmt: skip
        # вес падает на 0,05 кг в день: реальный расход 1600 + 385 = 1985
        db.put_daily(user["id"], "weight", str(day), {"latestWeight": {"weight": 80 + 0.05 * i}})
    out = hub.call(access, "get_period_summary", start=str(today - timedelta(days=28)), end=str(today))
    assert out["days_counted"] == 28
    assert out["weight_trend_kg_per_week"] == pytest.approx(-0.35, abs=0.01)
    estimate = out["real_spend_estimate"]
    assert estimate["ready"] and estimate["real_daily_spend_kcal"] == pytest.approx(1985, abs=5)
    assert estimate["suggested_active_factor"] == pytest.approx(0.37, abs=0.01)


@pytest.fixture
def no_watch(hub, world):
    token = hub.connect(key=None)["access_token"]
    yield token
    assert world.garmin_paths() == []  # без ключа сервер к Garmin не обращается


def test_food_diary_works_without_garmin_and_norm(hub, no_watch):
    hub.call(no_watch, "set_targets", protein_g=100)
    day = hub.call(no_watch, "log_meal", **MEAL)["day"]
    assert day["eaten"]["kcal"] == 518 and "daily_burn_kcal" in day["problem"]
    assert day["remaining"] == {"kcal": None, "protein_g": 58, "fat_g": None, "carbs_g": None}
    assert hub.call(no_watch, "connection_status")["garmin"]["connected"] is False
    with pytest.raises(AssertionError, match="не подключён"):
        hub.call(no_watch, "sync_now")


def test_remaining_from_daily_norm(hub, no_watch):
    burn = hub.call(no_watch, "estimate_daily_burn", sex="female", age=35, height_cm=165, weight_kg=60,
                    activity="light")  # fmt: skip
    assert burn["resting_kcal"] == 1295 and burn["daily_burn_kcal"] == 1781
    hub.call(no_watch, "set_targets", daily_burn_kcal=1800, kcal_delta=-300, protein_g=100, fat_g=50)
    day = hub.call(no_watch, "log_meal", **MEAL)["day"]
    assert day["burned"] == {"source": "daily_burn", "total_kcal_used": 1800}
    assert day["remaining"]["kcal"] == 1500 - 518 and day["remaining"]["carbs_g"] == 162.5 - 56
    # смена одной цели не сбрасывает норму
    assert hub.call(no_watch, "set_targets", kcal_delta=0)["target"]["daily_burn_kcal"] == 1800


def test_watch_data_beats_daily_norm(hub, access):
    burned = hub.call(access, "set_targets", daily_burn_kcal=3000)["day"]["burned"]
    assert burned["source"] == "garmin" and burned["total_kcal_used"] == 2200


def test_norm_is_refined_from_weight_in_chat(hub, no_watch):
    today = NOW.date()
    for i in range(1, 29):
        day = str(today - timedelta(days=i))
        hub.call(no_watch, "log_meal", **{**MEAL, "request_id": f"d{i}", "eaten_at": f"{day}T12:00", "kcal": 1600,
                                         "protein_g": 100, "fat_g": 66, "carbs_g": 150})  # fmt: skip
        hub.call(no_watch, "log_weight", weight_kg=80 + 0.05 * i, day=day)
    out = hub.call(no_watch, "get_period_summary", start=str(today - timedelta(days=28)), end=str(today))
    assert out["real_spend_estimate"]["suggested_daily_burn_kcal"] == pytest.approx(1985, abs=5)
    assert "suggested_active_factor" not in out["real_spend_estimate"]
    week = hub.call(no_watch, "get_health_data", kind="weight", start=str(today - timedelta(days=7)), end=str(today))
    assert len(week["days"]) == 7


def test_schedule_only_backs_up_without_garmin(hub, no_watch, world):
    hub.call(no_watch, "log_meal", **MEAL)
    hub.call(no_watch, "log_weight", weight_kg=70)
    hub.run(hub.sync.tick, hub.user()["id"])
    assert hub.user()["garmin_error"] is None
    hub.call(no_watch, "backup_now")
    assert any(f["name"].endswith(".json.gz") for f in world.files.values())

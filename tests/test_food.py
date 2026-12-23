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
    assert out["days_with_food_and_garmin"] == 28
    assert out["weight_trend_kg_per_week"] == pytest.approx(-0.35, abs=0.01)
    estimate = out["active_factor_estimate"]
    assert estimate["ready"] and estimate["real_daily_spend_kcal"] == pytest.approx(1985, abs=5)
    assert estimate["suggested_active_factor"] == pytest.approx(0.37, abs=0.01)


def test_no_garmin_data_is_said_plainly(hub):
    token = hub.connect(key=None)["access_token"]
    day = hub.call(token, "log_meal", **MEAL)["day"]
    assert "remaining" not in day and "Нет данных Garmin" in day["problem"]

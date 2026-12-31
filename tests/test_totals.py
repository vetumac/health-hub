"""Итоги за любой период: сверяем с тем, что лежит в базе, и с балансом по дням."""

import json
from datetime import UTC, date, datetime, timedelta

import pytest

NOW = datetime.now(UTC).date()
YESTERDAY = NOW - timedelta(days=1)
MEAL = dict(name="Гречка", kcal=500, protein_g=40, fat_g=14, carbs_g=54, source="photo", confidence="medium")


@pytest.fixture
def access(hub):
    return hub.connect(key=None)["access_token"]


def workout(hub, number, day, kind="running", **fields):
    row = {"activityId": number, "activityType": {"typeKey": kind}, **fields}
    hub.db.run("INSERT INTO activities (user_id, id, day, payload) VALUES (?, ?, ?, ?)",
               hub.user()["id"], number, day, json.dumps(row))  # fmt: skip


def summary(hub, day, steps, active=500, resting=1800, **extra):
    hub.db.put_daily(hub.user()["id"], "summary", str(day), {
        "calories": {"burnedActive": active, "burnedResting": resting},
        "movement": {"steps": {"value": steps, "distanceInMeters": steps * 0.8}, "floorsAscended": {"value": 0}},
        **extra,
    })  # fmt: skip


def eat(hub, access, day, **fields):
    hub.call(access, "log_meal", request_id=f"m{day}{fields.get('kcal')}", eaten_at=f"{day}T00:00", **MEAL | fields)


def test_activities_for_all_time_by_month(hub, access):
    run = dict(
        distance=10_000.0, duration=3700.5, movingDuration=3600.0, elevationGain=50.0, calories=600, averageHR=140
    )
    hub.db.put_daily(hub.user()["id"], "activity_types", "2025-01-01",
                     [{"key": "running"}, {"key": "treadmill_running", "parent": "running"}])  # fmt: skip
    workout(hub, 1, "2019-12-31", **run)
    workout(hub, 2, "2024-02-01", **run)
    workout(hub, 3, "2024-02-29", "treadmill_running", distance=5000.0, duration=1800.0, calories=300)
    workout(hub, 4, "2024-03-01", "hiit", distance=0, duration=600.0, movingDuration=600.0, calories=60)
    workout(hub, 5, str(NOW), **run)
    out = hub.call(access, "get_totals", sections=["activities"], group_by="month")
    assert (out["from"], out["to"]) == ("2019-12-31", str(NOW))
    assert "today_not_included" not in out and "problem" not in out
    found = out["totals"]["activities"]
    assert found["all"] == {"count": 5, "duration": "3:45:02", "calories": 2160}
    running = found["by_sport"]["running"]
    assert running["types"]["treadmill_running"] == {
        "count": 1, "distance_km": 5.0, "duration": "0:30:00", "calories": 300}  # fmt: skip
    del running["types"]
    assert running == {"count": 4, "distance_km": 35.0, "duration": "3:35:02", "moving": "3:00:00",
                       "moving_unknown_count": 1, "elevation_gain_m": 150, "calories": 2100,
                       "moving_pace_min_per_km": "6:00", "average_hr": 140}  # fmt: skip
    assert "distance_km" not in found["by_sport"]["hiit"]
    assert [g["month"] for g in out["groups"]] == ["2019-12", "2024-02", "2024-03", str(NOW)[:7]]
    assert out["groups"][1]["activities"]["by_sport"]["running"]["count"] == 2
    leap = hub.call(access, "get_totals", sections=["activities"], start="2024-02-01", end="2024-02-29")
    assert leap["totals"]["activities"]["all"]["count"] == 2 and "groups" not in leap


def test_calories_match_daily_balance(hub, access):
    """Тот же баланс, что по дням: со старой целью, днём без еды, днём без часов и нормой вместо них."""
    user_id = hub.user()["id"]
    days = [YESTERDAY - timedelta(days=i) for i in range(5, -1, -1)]
    for i, day in enumerate(days[1:5]):
        summary(hub, day, 1000, active=500 + i)
    summary(hub, days[0], 0, active=0)  # часов ещё не было, Garmin отдал только пассивный расход
    summary(hub, NOW, 1000)
    for from_day, factor, burn in ((days[2], 0.5, None), (days[5], 1.0, 2100)):
        hub.db.run("INSERT INTO targets (user_id, from_day, kcal_delta, active_factor, daily_burn_kcal) "
                   "VALUES (?, ?, 0, ?, ?)", user_id, str(from_day), factor, burn)  # fmt: skip
    for day in (*days[1:3], *days[4:], NOW):
        eat(hub, access, day)
    ask = {"start": str(days[0]), "end": str(NOW)}
    out = hub.call(access, "get_totals", sections=["calories", "food"], group_by="year", **ask)
    daily = hub.call(access, "get_period_summary", **ask)["daily"]
    got, counted = out["totals"]["calories"], [d for d in daily if d["balance_kcal"] is not None]
    assert got["balance_kcal"]["days"] == len(counted) == 4
    assert got["balance_kcal"]["total"] == sum(d["balance_kcal"] for d in counted) < 0
    assert got["balance_kcal"]["kind"] == "deficit"
    assert got["spent_kcal"]["days"] == 5 and got["data_from"] == str(days[1])
    assert got["spent_kcal"]["total"] == sum(d["spent_kcal"] for d in daily[1:])
    assert got["garmin_kcal"]["days"] == 4 and got["garmin_kcal"]["active"]["total"] == 2006
    food = out["totals"]["food"]
    assert food["days_logged"] == 4 and food["kcal"] == {"total": 2000, "average_per_day": 500}
    assert out["today_not_included"] == ["calories", "food"]
    assert sum(g["food"]["meals"] for g in out["groups"] if "food" in g) == 4


def test_daily_measures(hub, access):
    user_id, before = hub.user()["id"], YESTERDAY - timedelta(days=1)
    summary(hub, before, 10_000, heartRate={"restingValue": 50}, stress={"avgLevel": -1})
    summary(hub, YESTERDAY, 20_000, heartRate={"restingValue": 53}, stress={"avgLevel": 30})
    summary(hub, before - timedelta(days=1), 0)  # часы не надевали
    summary(hub, NOW, 77_777)
    for day, hours in ((before, 7), (NOW, 8)):
        hub.db.put_daily(user_id, "sleep", str(day), {"sleepTimeSeconds": hours * 3600, "awakeSleepSeconds": 0})
    hub.db.put_daily(user_id, "vo2max", str(before), {"generic": {"vo2MaxPreciseValue": 47.5}, "cycling": None})
    hub.db.put_detail(user_id, "fitness_age", str(before), str(before), {"fitnessAge": 37.66})
    hub.db.put_daily(user_id, "hydration", str(before), {"valueInML": 2000})
    hub.call(access, "log_weight", weight_kg=80, day=str(NOW - timedelta(days=20)))
    hub.call(access, "log_weight", weight_kg=78, day=str(NOW))
    out = hub.call(access, "get_totals", sections=["steps", "sleep", "heart", "water", "weight", "fitness"])["totals"]
    assert out["steps"]["steps"] == {"days": 2, "total": 30_000, "average_per_day": 15_000, "max": 20_000}
    assert out["steps"]["distance_km"]["total"] == 24 and out["steps"]["floors"]["days"] == 2
    assert out["sleep"]["sleep"] == {"days": 2, "average": "7:30", "min": "7:00", "max": "8:00"}
    assert out["sleep"]["awake"]["average"] == "0:00" and "deep" not in out["sleep"]
    assert out["heart"]["resting_hr"]["average"] == 51.5 and out["heart"]["stress"]["days"] == 1
    assert out["water"]["water_ml"]["total"] == 2000
    assert out["weight"]["weight_kg"] | {"average": 0} == {
        "days": 2, "first": 80, "last": 78, "change": -2, "average": 0, "min": 78, "max": 80,
        "trend_per_week": -0.7}  # fmt: skip
    assert out["fitness"]["vo2max"]["last"] == 47.5 and out["fitness"]["fitness_age"]["last"] == 37.7


def test_nutrients_and_supplements(hub, access):
    eat(hub, access, YESTERDAY, nutrients={"iron_mg": 4})
    eat(hub, access, YESTERDAY - timedelta(days=400), nutrients={"iron_mg": 8})
    pill = hub.call(access, "save_supplement", request_id="s", name="Железо", unit="капсула", nutrients={"iron_mg": 10})
    hub.call(access, "log_supplements", request_id="t", taken_at=f"{YESTERDAY}T09:00",
             taken=[{"supplement_id": pill["supplement"]["id"], "amount": 2}])  # fmt: skip
    out = hub.call(access, "get_totals", sections=["nutrients", "supplements"], group_by="month")
    long = hub.call(access, "get_nutrient_report", start="2000-01-01", end=str(NOW))
    assert out["totals"]["nutrients"]["per_day"] == long["per_day"]
    assert long["per_day"]["iron_mg"]["total"] == 16
    assert [g["nutrients"]["per_day"]["iron_mg"] for g in out["groups"]] == [8, 24]
    assert out["totals"]["supplements"]["taken"] == [{"name": "Железо", "unit": "капсула", "amount": 2, "days": 1}]


def test_edges(hub, access):
    empty = hub.call(access, "get_totals", sections=["activities", "calories", "food", "nutrients", "supplements",
                     "steps", "sleep", "heart", "water", "weight", "fitness"], group_by="week")  # fmt: skip
    assert empty["from"] is None and empty["groups"] == []
    assert all("данных нет" in part["problem"] for part in empty["totals"].values())
    with pytest.raises(AssertionError, match="раньше начала"):
        hub.call(access, "get_totals", sections=["food"], start="2026-02-01", end="2026-01-01")
    with pytest.raises(AssertionError, match="не наступил"):
        hub.call(access, "get_totals", sections=["food"], start=str(NOW + timedelta(days=2)), end="2999-01-01")
    for i in range(300):
        workout(hub, i, str(date(2015, 1, 5) + timedelta(weeks=i)), duration=60.0, distance=100.0, movingDuration=60.0)
    weeks = hub.call(access, "get_totals", sections=["activities"], group_by="week")["groups"]
    assert len(weeks) == 300 and weeks[0]["week"] == "2015-01-05"
    for i in range(3000):
        summary(hub, date(2015, 1, 5) + timedelta(days=i), 100)
    with pytest.raises(AssertionError, match="group_by покрупнее"):
        hub.call(access, "get_totals", sections=["activities", "steps", "calories"], group_by="week")
    assert len(hub.call(access, "get_totals", sections=["steps", "calories"], group_by="month")["groups"]) == 99


def test_long_balance_has_no_daily_rows(hub, access):
    eat(hub, access, YESTERDAY - timedelta(days=300))
    eat(hub, access, YESTERDAY)
    hub.call(access, "set_targets", daily_burn_kcal=2000)
    out = hub.call(access, "get_period_summary", start="1990-01-01", end=str(NOW))
    assert out["days"] == 301 and "daily" not in out and "real_spend_estimate" in out


def test_loading_history_is_mentioned(hub):
    access = hub.connect()["access_token"]
    hub.db.run(
        "INSERT OR IGNORE INTO history (user_id, stream, cursor) VALUES (?, 'activities', '0')", hub.user()["id"]
    )
    hub.db.run("UPDATE history SET done = 0 WHERE stream = 'activities'")
    out = hub.call(access, "get_totals", sections=["activities", "food"])
    assert out["problem"].endswith("неполные: activities")


def test_child_totals(hub, access):
    kid_email = "kid@example.com"
    hub.call(access, "manage_access", action="add", email=kid_email)
    kid = hub.connect(kid_email, key=None)["access_token"]
    with pytest.raises(AssertionError, match="не привязан"):
        hub.call(access, "get_totals", sections=["food"], child=kid_email)
    hub.call(access, "manage_child", action="link", child_email=kid_email)
    eat(hub, kid, YESTERDAY)
    assert hub.call(access, "get_totals", sections=["food"], child=kid_email)["totals"]["food"]["meals"] == 1
    with pytest.raises(AssertionError, match="только food, nutrients"):
        hub.call(access, "get_totals", sections=["food", "weight"], child=kid_email)
    with pytest.raises(AssertionError, match="нет расхода"):
        hub.call(kid, "get_totals", sections=["calories"])

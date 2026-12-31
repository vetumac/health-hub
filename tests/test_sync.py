import asyncio
import gzip
import json
import time
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from conftest import FIRST_DAY

from healthhub import backup
from healthhub.catalog import ARCHIVE_DAYS, ARCHIVE_SERIES, ARCHIVE_SNAPSHOTS, ITEMS, RANGES, SNAPSHOTS
from healthhub.db import NO_CEILING


@pytest.fixture
def naps(monkeypatch):
    """Паузы клиента Garmin без настоящего ожидания."""
    slept = []

    async def nap(seconds):
        slept.append(seconds)

    monkeypatch.setattr("healthhub.garmin.sleep", nap)
    return slept


def load_all(hub, limit=1500):
    user_id = hub.user()["id"]
    for _ in range(limit):
        if not hub.run(hub.sync.history_step, user_id):
            return
    raise AssertionError("история не закончилась")


def test_history_reaches_first_day_and_stops(hub, world):
    access = hub.connect()["access_token"]
    load_all(hub)
    user_id = hub.user()["id"]
    for kind in ("summary", "sleep", "hrv", "weight"):
        row = hub.db.one(
            "SELECT MIN(day) AS first, COUNT(*) AS n FROM garmin_daily WHERE user_id = ? AND kind = ?", user_id, kind
        )
        assert row["first"] == str(FIRST_DAY)
        assert row["n"] == (datetime.now(UTC).date() - FIRST_DAY).days + 1, kind
    worn = (datetime.now(UTC).date() - FIRST_DAY).days  # сегодняшний день ещё не закончен
    for kind in ("sleep_detail", "heart_rate", "hrv_detail", "day_summary"):
        assert len(hub.db.detail(user_id, kind, "2000-01-01", "2100-01-01")) in (worn, worn - 1), kind
    history = hub.call(access, "connection_status")["garmin"]["history"]
    assert {k for k, v in history.items() if not v["done"]} <= {"profile"}
    assert all("last_error" not in v for v in history.values())
    assert history["fit"]["saved"] == 59 and history["fit"]["failed"] == 1
    assert len(list((hub.config.data_dir / "fit" / user_id).iterdir())) == 59


def test_one_broken_section_does_not_block_history(hub, world):
    access = hub.connect()["access_token"]
    world.status["/weight/range"] = 400
    load_all(hub)
    history = hub.call(access, "connection_status")["garmin"]["history"]
    assert "400" in history["weight"]["last_error"] and not history["weight"]["done"]
    assert history["hrv"]["done"] and history["fit"]["saved"] == 59


def test_history_loads_in_one_go_and_yields_to_fresh_data(hub, world):
    hub.connect()
    user_id = hub.user()["id"]

    async def scenario():
        hub.sync.keep_loading(user_id)
        task = hub.sync.loading[user_id]
        while len(world.garmin_paths()) < 30:
            await asyncio.sleep(0)
        await hub.sync.refresh(user_id)
        assert not task.done()  # свежая сводка не ждала конца загрузки
        hub.sync.keep_loading(user_id)
        assert hub.sync.loading[user_id] is task
        await task

    hub.run(scenario)
    assert hub.user()["budget_used"] > 400
    progress = hub.sync.progress(user_id)
    assert progress["history_minutes_left"] == 0 and progress["history"]["fit"]["saved"] == 59


def has_activity(hub, activity_id):
    return bool(hub.db.one("SELECT 1 FROM activities WHERE id = ?", activity_id))


def test_new_activity_arrives_with_hourly_summary(hub, world):
    hub.connect()
    user_id = hub.user()["id"]
    noon = datetime.now(UTC).replace(hour=12)
    world.deleted = {1000}  # тренировки ещё нет в Garmin
    hub.run(hub.sync._garmin_tick, hub.user(), noon, time.time())
    assert hub.user()["last_detail_slot"] and not has_activity(hub, 1000)
    world.deleted = set()
    hub.run(hub.sync._garmin_tick, hub.user(), noon, time.time())
    assert not has_activity(hub, 1000)  # час ещё не прошёл
    hub.db.update_user(user_id, last_sync_at=time.time() - 3700)
    hub.run(hub.sync._garmin_tick, hub.user(), noon.replace(hour=13), time.time())
    assert has_activity(hub, 1000)


def test_sync_now_is_not_refused_until_activities_are_checked(hub, world):
    access = hub.connect()["access_token"]
    world.status = {"search/activities": 403}
    assert "не отдал" in hub.call(access, "sync_now")["note"]
    user = hub.user()
    assert user["last_sync_at"] > 0 and user["last_activities_at"] == 0 and user["garmin_retry_at"] == 0
    world.status = {}
    assert hub.call(access, "sync_now")["note"] == "Обновлено"  # сводка свежая, тренировки нет
    assert has_activity(hub, 1000)
    assert "меньше 10 минут" in hub.call(access, "sync_now")["note"]


def test_closing_access_stops_loading(hub, world):
    hub.connect()
    user_id = hub.user()["id"]

    async def scenario():
        hub.sync.keep_loading(user_id)
        task = hub.sync.loading[user_id]
        await asyncio.sleep(0)
        schedule = asyncio.create_task(hub.sync.forever(lambda email: False))
        await asyncio.wait([task])
        assert task.cancelled()
        schedule.cancel()
        await asyncio.wait([schedule])

    hub.run(scenario)


def test_ceiling_after_refusal_limits_history_only(hub, world):
    hub.connect()
    user_id = hub.user()["id"]
    today = datetime.now(UTC).date().isoformat()
    hub.db.update_user(user_id, garmin_budget=100, budget_day=today, budget_used=0)
    hub.run(hub.sync.load_history, user_id)
    assert hub.user()["budget_used"] <= 100
    hub.db.update_user(user_id, budget_used=100)
    before = len(world.garmin_paths())
    hub.run(hub.sync.load_history, user_id)
    assert len(world.garmin_paths()) == before
    hub.run(hub.sync.refresh, user_id)
    assert len(world.garmin_paths()) == before + 2  # сводка и список тренировок


def test_ceiling_grows_only_after_full_quiet_day(hub):
    hub.connect()
    user_id = hub.user()["id"]
    hub.db.update_user(user_id, garmin_budget=120, budget_day="2026-01-01", budget_used=90)
    assert hub.sync.garmin.remaining(user_id) == 240
    hub.db.update_user(user_id, budget_day="2026-01-01", budget_used=20)
    assert hub.sync.garmin.remaining(user_id) == 240


def test_requests_keep_the_pace(hub, naps):
    hub.connect()
    user_id = hub.user()["id"]
    hub.sync.garmin.base_interval = 1.0

    async def together():
        await asyncio.gather(*(hub.sync.garmin.snapshot(user_id, "profile_settings") for _ in range(4)))

    hub.run(together)
    assert [round(n) for n in naps] == [1, 2, 3]


def test_429_pauses_requests(hub, world):
    hub.connect()
    user_id = hub.user()["id"]
    world.status["dailysummaries"] = 429
    hub.run(hub.sync.tick, user_id)
    before = len(world.garmin_paths())
    hub.run(hub.sync.tick, user_id)
    assert len(world.garmin_paths()) == before
    assert "ограничил" in hub.user()["garmin_error"]


def test_expired_token_is_renewed_once(hub, world):
    hub.connect()
    world.status["dailysummaries"] = 401
    with pytest.raises(Exception, match="401"):
        hub.run(hub.sync.refresh, hub.user()["id"])
    assert sum(p.endswith("/token") for p in world.garmin_paths()) == 2


def test_backup_and_restore(hub, world):
    access = hub.connect()["access_token"]
    load_all(hub)
    meal = dict(request_id="r1", name="Суп", eaten_at="2026-01-05T12:00", kcal=100, protein_g=5, fat_g=4, carbs_g=11,
                source="weighed", confidence="high")  # fmt: skip
    hub.call(access, "log_meal", **meal)
    result = hub.call(access, "backup_now")
    assert result["fit_files_uploaded"] == 59
    assert result["detail_months_uploaded"] >= 3
    assert hub.call(access, "backup_now")["detail_months_uploaded"] == 0
    details = [f for f in world.files.values() if f["name"].startswith("garmin-detail-")]
    kept = hub.db.one("SELECT COUNT(*) AS n FROM garmin_detail WHERE payload IS NOT NULL")["n"]
    copies = [f for f in world.files.values() if f["name"].endswith(".json.gz")]
    assert len(copies) == 1
    text = gzip.decompress(copies[0]["content"]).decode()
    assert "good-key" not in text and "garmin_key" not in text

    before = backup.dump(hub.db, hub.user()["id"])
    assert hub.call(access, "delete_my_data", confirm_email="owner@example.com")["deleted"]
    assert hub.rpc(access, "tools/list").status_code == 401
    assert hub.db.one("SELECT COUNT(*) AS n FROM garmin_daily")["n"] == 0
    hub.connect()
    backup.restore(hub.db, hub.user()["id"], copies[0]["content"])
    for copy in details:
        backup.restore(hub.db, hub.user()["id"], copy["content"])
    assert hub.db.one("SELECT COUNT(*) AS n FROM garmin_detail WHERE payload IS NOT NULL")["n"] == kept
    after = json.loads(gzip.decompress(backup.dump(hub.db, hub.user()["id"])))
    assert {k: v for k, v in after.items() if k != "created_at"} == {
        k: v for k, v in json.loads(gzip.decompress(before)).items() if k != "created_at"
    }


def audit(hub):
    """Прошёл месяц: списки перечитываются, а подробности изменившегося можно обновлять."""
    hub.db.run("UPDATE history SET finished_at = 0")
    hub.db.run("UPDATE garmin_detail SET fetched_at = fetched_at - 90000")
    hub.db.run("UPDATE garmin_daily SET changed_at = changed_at - 90000")
    hub.db.run("UPDATE activities SET changed_at = changed_at - 90000")
    hub.world.calls.clear()
    load_all(hub)


def test_monthly_audit_mirrors_late_edits_and_deletions(hub, world):
    access = hub.connect()["access_token"]
    load_all(hub)
    user_id, day = hub.user()["id"], str(FIRST_DAY + timedelta(days=5))
    fit = backup.fit_path(hub.config.data_dir, user_id, 1050)
    assert fit.exists()
    world.deleted |= {1050, 1059}  # из середины и самая старая
    world.edited[1040] = {"activityName": "Исправлено"}
    world.edited[1041] = {"ownerProfileImageUrlSmall": "https://new"}  # меняется само, это не правка
    world.deleted_weights.add(day)
    audit(hub)
    ids = {r["id"] for r in hub.db.all("SELECT id FROM activities")}
    assert ids == set(range(1000, 1060)) - {1050, 1059} and not fit.exists()
    assert not hub.db.one("SELECT 1 FROM garmin_detail WHERE key IN ('1050', '1059')")
    assert day not in hub.db.daily(user_id, "weight", day, day)
    asked = [p for p in world.garmin_paths() if p.startswith("/activity-service/activity/10")]
    assert "/activity-service/activity/1040" in asked and "/activity-service/activity/1041" not in asked
    full = hub.call(access, "get_activities", start=day, end=day, activity_id=1040)
    assert full["activity"]["activityName"] == "Исправлено" and full["detail"]["activityId"] == 1040
    # Подробности неизменившихся дней второй раз не запрашиваются.
    assert not [p for p in world.garmin_paths() if p.endswith(("dailySleep", "dailyHeartRate"))]


def test_year_of_activities_comes_in_one_answer(hub):
    access = hub.connect()["access_token"]
    user_id, now = hub.user()["id"], datetime.now(UTC).date()
    for i in range(500):
        kind = "hiit" if i % 100 == 0 else "running"
        day = str(now - timedelta(days=i // 2))  # по две тренировки в день
        row = {"activityId": i, "activityName": f"Минск: бег {i}", "startTimeLocal": f"{day} {20 - i % 2}:00:00",
               "distance": None if kind == "hiit" else 10012.34021, "duration": 3601.123456, "calories": 612.0,
               "movingDuration": 3590.123456, "bmrCalories": 71.0, "averageHR": 151.0, "maxHR": 171.0,
               "averageSpeed": 2.7801234567, "elevationGain": 41.0, "avgPower": 301.0, "steps": 9876,
               "aerobicTrainingEffect": 3.2000000476837, "anaerobicTrainingEffect": 0.1, "vO2MaxValue": 51.0,
               "activityType": {"typeKey": kind}, "ownerProfileImageUrlSmall": "https://x"}  # fmt: skip
        hub.db.run("INSERT INTO activities (user_id, id, day, payload) VALUES (?, ?, ?, ?)",
                   user_id, i, day, json.dumps(row))  # fmt: skip
    ask = {"start": str(now - timedelta(days=365)), "end": str(now)}
    out = hub.call(access, "get_activities", **ask)
    assert out["count"] == len(out["rows"]) == 500
    ids = out["columns"].index("activityId")
    assert [r[ids] for r in out["rows"]] == list(range(500))  # все по разу, сначала новые
    assert out["by_type"]["hiit"] == {"count": 5, "distance": 0, "duration": 18006, "calories": 3060}
    assert out["by_type"]["running"]["distance"] == round(495 * 10012.34021)
    assert (
        out["rows"][0][out["columns"].index("distance")] is None and "ownerProfileImageUrlSmall" not in out["columns"]
    )
    raw = hub.rpc(access, "tools/call", {"name": "get_activities", "arguments": ask}).json()["result"]
    assert len(raw["content"][0]["text"]) < 100_000  # больше чат может не принять
    empty = hub.call(access, "get_activities", start="2001-01-01", end="2001-01-02")
    assert empty == {"count": 0, "by_type": {}, "columns": [], "rows": []}


def test_page_shift_does_not_delete_living_activities(hub, world):
    hub.connect()
    load_all(hub)
    world.page_cap = 7
    audit(hub)
    assert hub.db.one("SELECT COUNT(*) AS n FROM activities")["n"] == 60


def test_glitch_does_not_delete_days(hub, world):
    hub.connect()
    load_all(hub)
    before = hub.db.one("SELECT COUNT(*) AS n FROM garmin_daily")["n"]
    world.status["/weight/range"] = 500
    world.status["dailySleepSummaries"] = 500
    audit(hub)
    assert hub.db.one("SELECT COUNT(*) AS n FROM garmin_daily")["n"] == before


def test_archive_survives_when_garmin_stops_returning_old_days(hub, world):
    hub.connect()
    load_all(hub)
    before = hub.db.one("SELECT COUNT(*) AS n FROM garmin_daily WHERE kind = 'weight'")["n"]
    now = datetime.now(UTC).date()
    world.deleted_weights = {str(now - timedelta(days=i)) for i in range(20, 100)}
    audit(hub)
    assert hub.db.one("SELECT COUNT(*) AS n FROM garmin_daily WHERE kind = 'weight'")["n"] == before


def test_changed_day_refreshes_its_details(hub, world):
    hub.connect()
    load_all(hub)
    user_id, day = hub.user()["id"], str(FIRST_DAY + timedelta(days=30))
    hub.db.run("UPDATE garmin_detail SET fetched_at = fetched_at - 90000")
    hub.db.put_daily(user_id, "sleep", day, {"calendarDate": day, "sleepTimeSeconds": 1})
    world.calls.clear()
    load_all(hub)
    asked = [c[3] for c in world.calls if c[2].endswith("/dailySleep")]
    assert {"date": day} in asked


def test_food_log_is_found_when_person_starts_using_it(hub, world):
    access = hub.connect()["access_token"]
    load_all(hub)
    now = datetime.now(UTC).date()
    world.food_days = {str(now - timedelta(days=i)) for i in range(0, 20)}
    week_ago = str(now - timedelta(days=7))
    hub.db.run("DELETE FROM garmin_detail WHERE kind = 'food_log' AND day >= ?", week_ago)
    hub.run(lambda: hub.sync.details(hub.user()["id"], evening=True))
    load_all(hub)
    days = hub.db.detail(hub.user()["id"], "food_log", "2000-01-01", "2100-01-01")
    assert set(days) == world.food_days
    shown = hub.call(access, "get_health_data", kind="food_log", start=str(now), end=str(now))
    assert shown["days"][str(now)]["mealDetails"]


def test_broken_item_section_pauses_and_keeps_others(hub, world):
    access = hub.connect()["access_token"]
    world.status["/dailyHeartRate"] = 500
    load_all(hub)
    assert sum(p.endswith("dailyHeartRate") for p in world.garmin_paths()) == 2
    history = hub.call(access, "connection_status")["garmin"]["history"]
    assert "500" in history["heart_rate"]["last_error"] and not history["heart_rate"]["done"]
    assert history["sleep_detail"]["done"]


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(429, headers={"retry-after": "20"}),
        httpx.Response(429, json={"limit": 100, "retryInSeconds": 20}),
    ],
)
def test_short_pause_is_waited_out(hub, world, naps, answer):
    hub.connect()
    world.once = [answer, answer]
    hub.run(hub.sync.refresh, hub.user()["id"])
    user = hub.user()
    assert naps[:2] == [21, 21] and user["last_sync_at"] > 0
    assert user["garmin_retry_at"] == 0 and user["garmin_budget"] == NO_CEILING
    assert hub.sync.garmin.interval(user["id"]) > 0.1  # темп стал реже


def test_endless_short_pauses_stop_requests_for_minutes(hub, world, naps):
    hub.connect()
    world.status["dailysummaries"] = (429, {"retry-after": "1"})
    hub.run(hub.sync.tick, hub.user()["id"])
    user = hub.user()
    assert sum("dailysummaries" in p for p in world.garmin_paths()) == 4
    assert 200 < user["garmin_retry_at"] - time.time() <= 300 and user["garmin_budget"] == NO_CEILING


def test_second_long_refusal_of_the_day_sets_ceiling(hub, world, naps):
    hub.connect()
    user_id = hub.user()["id"]
    world.status["dailysummaries"] = 429
    hub.db.update_user(user_id, budget_day=datetime.now(UTC).date().isoformat(), budget_used=999)
    hub.run(hub.sync.tick, user_id)
    user = hub.user()
    assert user["garmin_retry_at"] - time.time() <= 1800 and user["garmin_budget"] == NO_CEILING
    hub.db.update_user(user_id, garmin_retry_at=0)
    hub.run(hub.sync.tick, user_id)
    user = hub.user()
    assert user["garmin_retry_at"] - time.time() > 5 * 3600 and user["garmin_budget"] == 700


def test_single_outage_does_not_postpone_section(hub, world, naps):
    hub.connect()
    user_id = hub.user()["id"]
    hub.sync.start_history(user_id)
    world.once = [httpx.Response(503)]
    hub.run(hub.sync.history_step, user_id)
    assert naps == [5] and hub.db.one("SELECT error FROM history WHERE stream = 'summary'")["error"] is None
    world.once = [httpx.Response(503), httpx.Response(503)]
    hub.run(hub.sync.history_step, user_id)
    row = hub.db.one("SELECT error, retry_at FROM history WHERE error IS NOT NULL")
    assert "503" in row["error"] and row["retry_at"] - time.time() <= 3600


def test_every_kind_is_readable(hub):
    access = hub.connect()["access_token"]
    load_all(hub)
    hub.run(lambda: hub.sync.details(hub.user()["id"], evening=True))
    day = str(datetime.now(UTC).date() - timedelta(days=3))
    tools = hub.rpc(access, "tools/list").json()["result"]["tools"]
    kinds = next(t for t in tools if t["name"] == "get_health_data")["inputSchema"]["properties"]["kind"]["enum"]
    assert set(kinds) == set(RANGES) | set(ITEMS) - {"activity_detail", "activity_workouts"} | set(SNAPSHOTS) | (
        ARCHIVE_SERIES | ARCHIVE_DAYS | ARCHIVE_SNAPSHOTS
    )
    for kind in kinds:
        end = str(datetime.now(UTC).date()) if kind in SNAPSHOTS else day
        found = hub.call(access, "get_health_data", kind=kind, start=end, end=end)["days"]
        if kind in ("summary", "stress", "body_battery", "sleep_detail", "heart_rate", *SNAPSHOTS):
            assert found, kind


def test_lost_drive_access_is_reported(hub, world):
    access = hub.connect()["access_token"]
    world.drive_ok = False
    with pytest.raises(AssertionError, match="Переподключите"):
        hub.call(access, "backup_now")
    assert "отозван" in hub.call(access, "connection_status")["backup"]["error"]


def test_login_without_drive_checkbox(hub, world):
    world.scope = "openid email"
    assert "копии сохраняться не будут" in hub.begin("owner@example.com").text


def test_old_copies_keep_monthly():
    start = datetime(2026, 1, 1)
    days = [str((start + timedelta(days=i)).date()) for i in range(60)]
    files = [{"id": d, "name": f"health-hub-{d}.json.gz"} for d in days] + [{"id": "x", "name": "заметка.txt"}]
    old = {f["id"] for f in backup.expired(files, "2026-03-01")}
    assert "x" not in old and "2026-01-01" not in old and "2026-02-01" not in old
    assert "2026-01-02" in old and "2026-02-15" not in old


def test_series_purged_by_garmin_stay_in_archive(hub, world):
    hub.connect()
    load_all(hub)
    user_id, day = hub.user()["id"], FIRST_DAY + timedelta(days=5)
    before = {k: hub.db.detail(user_id, k, str(day), str(day)) for k in ("heart_rate", "body_battery")}
    assert all(before.values())
    now = datetime.now(UTC).date()
    world.once = [httpx.Response(200, json={"restingHeartRate": 50, "heartRateValues": None})]
    hub.run(hub.sync._fetch_item, user_id, "heart_rate", str(day), str(day), now)
    world.once = [httpx.Response(200, json=[{"date": str(day), "charged": None, "bodyBatteryValuesArray": None}])]
    hub.run(hub.sync.store, user_id, "body_battery", day, day)
    assert before == {k: hub.db.detail(user_id, k, str(day), str(day)) for k in before}


def test_old_days_missing_in_garmin_are_not_deleted(hub, world):
    hub.connect()
    user_id = hub.user()["id"]
    old = datetime.now(UTC).date() - timedelta(days=300)  # поддельный Garmin так давно ничего не помнит
    for kind in ("sleep", "hrv", "weight"):
        hub.db.put_daily(user_id, kind, str(old), {"x": 1})
        hub.run(hub.sync.store, user_id, kind, old, old)
    kept = {k for k in ("sleep", "hrv", "weight") if hub.db.daily(user_id, k, str(old), str(old))}
    assert kept == {"sleep", "hrv"}  # вес вводят и удаляют руками

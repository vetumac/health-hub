import gzip
import json
from datetime import UTC, datetime, timedelta

import pytest
from conftest import FIRST_DAY

from healthhub import backup
from healthhub.catalog import ITEMS, RANGES, SNAPSHOTS
from healthhub.sync import Sync


def load_all(hub, limit=1500):
    user_id = hub.user()["id"]
    hub.db.update_user(user_id, garmin_budget=10_000)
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


def test_tick_respects_daily_budget(hub, world):
    hub.connect()
    user_id = hub.user()["id"]
    for _ in range(200):
        hub.run(hub.sync.tick, user_id)
    user = hub.user()
    assert user["last_sync_at"] > 0
    assert user["budget_used"] <= user["garmin_budget"] - Sync.reserve(datetime.now(UTC)) + 1


def test_budget_grows_only_after_full_quiet_day(hub):
    hub.connect()
    user_id = hub.user()["id"]
    hub.db.update_user(user_id, budget_day="2026-01-01", budget_used=117)
    assert hub.sync.garmin.remaining(user_id) == 180
    hub.db.update_user(user_id, budget_day="2026-01-01", budget_used=20)
    assert hub.sync.garmin.remaining(user_id) == 180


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


def test_short_pause_does_not_cut_daily_budget(hub, world):
    hub.connect()
    user_id = hub.user()["id"]
    world.status["dailysummaries"] = (429, {"retry-after": "20"})
    hub.run(hub.sync.tick, user_id)
    user = hub.user()
    assert user["garmin_budget"] == hub.config.garmin_daily_budget and user["garmin_retry_at"] > 0


def test_every_kind_is_readable(hub):
    access = hub.connect()["access_token"]
    load_all(hub)
    hub.run(lambda: hub.sync.details(hub.user()["id"], evening=True))
    day = str(datetime.now(UTC).date() - timedelta(days=3))
    tools = hub.rpc(access, "tools/list").json()["result"]["tools"]
    kinds = next(t for t in tools if t["name"] == "get_health_data")["inputSchema"]["properties"]["kind"]["enum"]
    assert set(kinds) == set(RANGES) | set(ITEMS) - {"activity_detail", "activity_workouts"} | set(SNAPSHOTS)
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

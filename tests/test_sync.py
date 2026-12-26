import gzip
import json
from datetime import UTC, datetime, timedelta

import pytest
from conftest import FIRST_DAY

from healthhub import backup
from healthhub.sync import Sync


def load_all(hub, limit=400):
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
    history = hub.call(access, "connection_status")["garmin"]["history"]
    assert all(s["done"] for s in history.values())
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
    for _ in range(60):
        hub.run(hub.sync.tick, user_id)
    user = hub.user()
    assert user["last_sync_at"] > 0
    assert user["budget_used"] <= user["garmin_budget"] - Sync.reserve(datetime.now(UTC)) + 1


def test_budget_grows_only_after_full_quiet_day(hub):
    hub.connect()
    user_id = hub.user()["id"]
    hub.db.update_user(user_id, budget_day="2026-01-01", budget_used=37)
    assert hub.sync.garmin.remaining(user_id) == 50
    hub.db.update_user(user_id, budget_day="2026-01-01", budget_used=20)
    assert hub.sync.garmin.remaining(user_id) == 50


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
    hub.call(access, "backup_now")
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
    after = json.loads(gzip.decompress(backup.dump(hub.db, hub.user()["id"])))
    assert {k: v for k, v in after.items() if k != "created_at"} == {
        k: v for k, v in json.loads(gzip.decompress(before)).items() if k != "created_at"
    }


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

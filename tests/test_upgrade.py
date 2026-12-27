import gzip
import json
import sqlite3

from cryptography.fernet import Fernet

from healthhub import backup, balance
from healthhub.db import NO_CEILING, SCHEMA, Database

PARENT = ",\n  parent_id TEXT REFERENCES users(id) ON DELETE SET NULL"


def test_database_and_copy_of_first_version_still_work(tmp_path):
    path = tmp_path / "health.db"
    old = sqlite3.connect(path)
    old.executescript(SCHEMA.replace("  daily_burn_kcal REAL,\n  norm_kcal REAL,\n", "").replace(PARENT, ""))
    old.execute(
        "INSERT INTO users (id, google_sub, email, timezone, garmin_budget, created_at) "
        "VALUES ('u', 's', 'a@b.c', 'UTC', 40, 0)"
    )
    old.execute("INSERT INTO targets VALUES ('u', '2026-01-01', -400, 150, 70, NULL, 0.8)")
    old.commit()
    old.close()

    for _ in range(2):  # повторный запуск ничего не ломает
        db = Database(path, Fernet.generate_key().decode())
        target = balance.target_for(db, "u", "2026-02-01")
        assert db.user("u")["parent_id"] is None
        assert target["kcal_delta"] == -400 and target["daily_burn_kcal"] is None

    body = json.loads(gzip.decompress(backup.dump(db, "u")))
    del body["targets"][0]["daily_burn_kcal"]
    assert backup.restore(db, "u", gzip.compress(json.dumps(body).encode()))["targets"] == 1


def test_previous_version_moves_to_full_sync(tmp_path):
    """База, где пульс лежал в дневных сводках, а новых колонок ещё нет."""
    path = tmp_path / "health.db"
    schema = SCHEMA
    for line in ("  changed_at REAL,\n", "  finished_at REAL,\n", "  pass INTEGER NOT NULL DEFAULT 0,\n"):
        schema = schema.replace(line, "")
    old = sqlite3.connect(path)
    old.executescript(schema)
    old.execute("INSERT INTO users (id, google_sub, email, timezone, garmin_budget, created_at) "
                "VALUES ('u', 's', 'a@b.c', 'UTC', 40, 0)")  # fmt: skip
    old.execute("INSERT INTO garmin_daily VALUES ('u', 'heart_rate', '2026-01-01', '{\"heartRateValues\": [1]}', 5)")
    old.execute("INSERT INTO garmin_daily VALUES ('u', 'summary', '2026-01-01', '{}', 5)")
    old.execute("INSERT INTO history (user_id, stream, cursor, done) VALUES ('u', 'summary', '2020-01-01', 1)")
    old.commit()
    old.close()
    for _ in range(2):
        db = Database(path, Fernet.generate_key().decode())
        assert db.detail("u", "heart_rate", "2026-01-01", "2026-01-01")["2026-01-01"]["heartRateValues"] == [1]
        assert not db.daily("u", "heart_rate", "2026-01-01", "2026-01-01")
        assert db.user("u")["garmin_budget"] == NO_CEILING
        assert db.one("SELECT pass, finished_at FROM history") == {"pass": 0, "finished_at": None}


def test_old_ceiling_and_pauses_are_lifted_once(tmp_path):
    path, key = tmp_path / "health.db", Fernet.generate_key().decode()
    old = sqlite3.connect(path)
    old.executescript(SCHEMA)
    for name, error in (("limited", "Garmin ограничил число запросов"), ("rejected", "Garmin не принял ключ")):
        old.execute(
            "INSERT INTO users (id, google_sub, email, timezone, garmin_budget, garmin_error, garmin_retry_at, "
            "history_retry_at, created_at) VALUES (?1, ?1, ?1, 'UTC', 180, ?2, 9e9, 9e9, 0)", (name, error),
        )  # fmt: skip
    old.commit()
    old.close()
    db = Database(path, key)
    limited, rejected = db.user("limited"), db.user("rejected")
    assert limited["garmin_budget"] == NO_CEILING and limited["garmin_error"] is None
    assert limited["garmin_retry_at"] == limited["history_retry_at"] == 0
    assert rejected["garmin_retry_at"] == 9e9 and rejected["garmin_error"]

    db.update_user("limited", garmin_budget=300, history_retry_at=9e9)  # это уже решил сам Garmin
    db.close()
    limited = Database(path, key).user("limited")
    assert limited["garmin_budget"] == 300 and limited["history_retry_at"] == 9e9

import gzip
import json
import sqlite3

from cryptography.fernet import Fernet

from healthhub import backup, balance
from healthhub.db import SCHEMA, Database


def test_database_and_copy_of_first_version_still_work(tmp_path):
    path = tmp_path / "health.db"
    old = sqlite3.connect(path)
    old.executescript(SCHEMA.replace("  daily_burn_kcal REAL,\n", ""))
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
        assert target["kcal_delta"] == -400 and target["daily_burn_kcal"] is None

    body = json.loads(gzip.decompress(backup.dump(db, "u")))
    del body["targets"][0]["daily_burn_kcal"]
    assert backup.restore(db, "u", gzip.compress(json.dumps(body).encode()))["targets"] == 1

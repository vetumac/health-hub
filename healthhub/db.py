"""SQLite: одна база на сервер, данные людей разделены по user_id."""

import json
import sqlite3
import threading
import time
import zlib
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
  id TEXT PRIMARY KEY,
  google_sub TEXT NOT NULL UNIQUE,
  email TEXT NOT NULL,
  timezone TEXT NOT NULL,
  google_refresh TEXT,
  drive_folder TEXT,
  drive_fit_folder TEXT,
  garmin_key TEXT,
  garmin_token TEXT,
  garmin_token_exp REAL NOT NULL DEFAULT 0,
  garmin_error TEXT,
  garmin_retry_at REAL NOT NULL DEFAULT 0,
  history_retry_at REAL NOT NULL DEFAULT 0,
  garmin_budget INTEGER NOT NULL,
  budget_day TEXT,
  budget_used INTEGER NOT NULL DEFAULT 0,
  last_sync_at REAL NOT NULL DEFAULT 0,
  last_activities_at REAL NOT NULL DEFAULT 0,
  last_detail_slot TEXT,
  last_backup_day TEXT,
  last_backup_at REAL,
  backup_error TEXT,
  backup_retry_at REAL NOT NULL DEFAULT 0,
  created_at REAL NOT NULL,
  parent_id TEXT REFERENCES users(id) ON DELETE SET NULL
);
CREATE TABLE IF NOT EXISTS invites (email TEXT PRIMARY KEY, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS oauth_clients (id TEXT PRIMARY KEY, payload TEXT NOT NULL, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS oauth_grants (
  hash TEXT PRIMARY KEY,
  kind TEXT NOT NULL,
  user_id TEXT REFERENCES users(id) ON DELETE CASCADE,
  payload TEXT NOT NULL,
  expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS targets (
  user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  from_day TEXT NOT NULL,
  kcal_delta REAL NOT NULL,
  protein_g REAL,
  fat_g REAL,
  carbs_g REAL,
  active_factor REAL NOT NULL,
  daily_burn_kcal REAL,
  norm_kcal REAL,
  PRIMARY KEY (user_id, from_day)
);
CREATE TABLE IF NOT EXISTS meals (
  id TEXT PRIMARY KEY,
  user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  request_id TEXT NOT NULL,
  eaten_at TEXT NOT NULL,
  day TEXT NOT NULL,
  name TEXT NOT NULL,
  kcal REAL NOT NULL,
  protein_g REAL NOT NULL,
  fat_g REAL NOT NULL,
  carbs_g REAL NOT NULL,
  alcohol_g REAL NOT NULL DEFAULT 0,
  nutrients TEXT NOT NULL DEFAULT '{}',
  items TEXT NOT NULL DEFAULT '[]',
  source TEXT NOT NULL,
  confidence TEXT NOT NULL,
  note TEXT,
  updated_at REAL NOT NULL,
  dish_id TEXT,
  dish_grams REAL,
  dish_share REAL,
  meal_type TEXT,
  description TEXT,
  created_at REAL,
  UNIQUE (user_id, request_id)
);
CREATE TABLE IF NOT EXISTS dishes (
  id TEXT PRIMARY KEY,
  user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  request_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  name TEXT NOT NULL,
  cooked_on TEXT,
  weight_g REAL,
  kcal REAL NOT NULL,
  protein_g REAL NOT NULL,
  fat_g REAL NOT NULL,
  carbs_g REAL NOT NULL,
  alcohol_g REAL NOT NULL DEFAULT 0,
  nutrients TEXT NOT NULL DEFAULT '{}',
  items TEXT NOT NULL DEFAULT '[]',
  source TEXT NOT NULL,
  confidence TEXT NOT NULL,
  note TEXT,
  description TEXT,
  finished INTEGER NOT NULL DEFAULT 0,
  updated_at REAL NOT NULL,
  UNIQUE (user_id, request_id)
);
CREATE INDEX IF NOT EXISTS meals_day ON meals (user_id, day);
CREATE TABLE IF NOT EXISTS garmin_daily (
  user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  kind TEXT NOT NULL,
  day TEXT NOT NULL,
  payload TEXT NOT NULL,
  fetched_at REAL NOT NULL,
  changed_at REAL,
  PRIMARY KEY (user_id, kind, day)
);
CREATE TABLE IF NOT EXISTS supplements (
  id TEXT PRIMARY KEY,
  user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  request_id TEXT NOT NULL,
  name TEXT NOT NULL,
  brand TEXT,
  unit TEXT NOT NULL,
  nutrients TEXT NOT NULL DEFAULT '{}',
  other TEXT,
  daily_amount REAL,
  note TEXT,
  stopped INTEGER NOT NULL DEFAULT 0,
  updated_at REAL NOT NULL,
  UNIQUE (user_id, request_id)
);
CREATE TABLE IF NOT EXISTS supplement_intakes (
  id TEXT PRIMARY KEY,
  user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  request_id TEXT NOT NULL,
  supplement_id TEXT NOT NULL,
  taken_at TEXT NOT NULL,
  day TEXT NOT NULL,
  amount REAL NOT NULL,
  updated_at REAL NOT NULL,
  UNIQUE (user_id, request_id)
);
CREATE INDEX IF NOT EXISTS supplement_intakes_day ON supplement_intakes (user_id, day);
CREATE TABLE IF NOT EXISTS nutrient_profiles (
  user_id TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
  sex TEXT,
  birth_year INTEGER,
  goals TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS garmin_detail (
  user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  kind TEXT NOT NULL,
  key TEXT NOT NULL,
  day TEXT NOT NULL,
  payload BLOB,
  fetched_at REAL NOT NULL,
  changed_at REAL NOT NULL DEFAULT 0,
  retry_at REAL,
  PRIMARY KEY (user_id, kind, key)
);
CREATE INDEX IF NOT EXISTS garmin_detail_day ON garmin_detail (user_id, day);
CREATE TABLE IF NOT EXISTS detail_copies (
  user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  month TEXT NOT NULL,
  uploaded_at REAL NOT NULL,
  PRIMARY KEY (user_id, month)
);
CREATE TABLE IF NOT EXISTS activities (
  user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  id INTEGER NOT NULL,
  day TEXT NOT NULL,
  payload TEXT NOT NULL,
  fit_state TEXT NOT NULL DEFAULT 'pending',
  fit_drive_id TEXT,
  changed_at REAL,
  PRIMARY KEY (user_id, id)
);
CREATE INDEX IF NOT EXISTS activities_day ON activities (user_id, day);
CREATE TABLE IF NOT EXISTS history (
  user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  stream TEXT NOT NULL,
  cursor TEXT NOT NULL,
  empty_days INTEGER NOT NULL DEFAULT 0,
  done INTEGER NOT NULL DEFAULT 0,
  error TEXT,
  retry_at REAL NOT NULL DEFAULT 0,
  finished_at REAL,
  pass INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (user_id, stream)
);
"""


NO_CEILING = 100_000  # запросов в сутки: при обычном темпе столько не набирается


def pack(payload: Any) -> bytes:
    return zlib.compress(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode())


def unpack(blob: bytes) -> Any:
    return json.loads(zlib.decompress(blob))


class Database:
    def __init__(self, path: Path | str, encryption_key: str):
        self._fernet = Fernet(encryption_key)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.executescript(SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        """Добавить колонки, которых не было в базах, созданных прежними версиями."""
        for column in (
            ("targets", "daily_burn_kcal", "REAL"),
            ("garmin_daily", "changed_at", "REAL"),
            ("activities", "changed_at", "REAL"),
            ("history", "finished_at", "REAL"),
            ("history", "pass", "INTEGER NOT NULL DEFAULT 0"),
            ("meals", "dish_id", "TEXT"),
            ("meals", "dish_grams", "REAL"),
            ("meals", "dish_share", "REAL"),
            ("meals", "meal_type", "TEXT"),
            ("meals", "description", "TEXT"),
            ("meals", "created_at", "REAL"),
            ("users", "parent_id", "TEXT REFERENCES users(id) ON DELETE SET NULL"),
            ("targets", "norm_kcal", "REAL"),
            ("users", "last_activities_at", "REAL NOT NULL DEFAULT 0"),
        ):
            self._add_column(*column)
        if self._conn.execute("PRAGMA user_version").fetchone()[0] < 1:
            # Прежние версии сами держали 120–500 запросов в сутки. Снимаем этот потолок и его паузы один раз.
            self._conn.execute("UPDATE users SET garmin_budget = ?, history_retry_at = 0", (NO_CEILING,))
            self._conn.execute(
                "UPDATE users SET garmin_retry_at = 0, garmin_error = NULL WHERE garmin_error LIKE 'Суточный лимит%' "
                "OR garmin_error LIKE 'Garmin попросил%' OR garmin_error LIKE 'Garmin ограничил число%'"
            )
            self._conn.execute("PRAGMA user_version = 1")
        for row in self._conn.execute("SELECT * FROM garmin_daily WHERE kind = 'heart_rate'").fetchall():
            self._conn.execute(
                "INSERT OR IGNORE INTO garmin_detail (user_id, kind, key, day, payload, fetched_at) "
                "VALUES (?, 'heart_rate', ?, ?, ?, ?)",
                (row["user_id"], row["day"], row["day"], pack(json.loads(row["payload"])), row["fetched_at"]),
            )
        self._conn.execute("DELETE FROM garmin_daily WHERE kind = 'heart_rate'")

    def _add_column(self, table: str, name: str, kind: str) -> bool:
        if name in {r["name"] for r in self._conn.execute(f"PRAGMA table_info({table})")}:
            return False
        self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")
        return True

    def close(self) -> None:
        self._conn.close()

    def encrypt(self, value: str) -> str:
        return self._fernet.encrypt(value.encode()).decode()

    def decrypt(self, value: str) -> str:
        return self._fernet.decrypt(value.encode()).decode()

    def run(self, sql: str, *args: Any) -> int:
        """Выполнить запись и вернуть число изменённых строк."""
        with self._lock:
            return self._conn.execute(sql, args).rowcount

    def one(self, sql: str, *args: Any) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(sql, args).fetchone()
        return dict(row) if row else None

    def all(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, args).fetchall()]

    @contextmanager
    def transaction(self) -> Iterator[None]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            self._conn.execute("COMMIT")

    def user(self, user_id: str) -> dict[str, Any] | None:
        return self.one("SELECT * FROM users WHERE id = ?", user_id)

    def update_user(self, user_id: str, **fields: Any) -> None:
        # Имена колонок приходят только из кода, не от пользователя.
        assignments = ", ".join(f"{name} = ?" for name in fields)
        self.run(f"UPDATE users SET {assignments} WHERE id = ?", *fields.values(), user_id)

    def put_daily(self, user_id: str, kind: str, day: str, payload: Any) -> None:
        now = time.time()
        self.run(
            "INSERT INTO garmin_daily (user_id, kind, day, payload, fetched_at, changed_at) VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (user_id, kind, day) DO UPDATE SET "
            "changed_at = CASE WHEN payload = excluded.payload THEN changed_at ELSE excluded.changed_at END, "
            "payload = excluded.payload, fetched_at = excluded.fetched_at",
            user_id, kind, day, json.dumps(payload, ensure_ascii=False, sort_keys=True), now, now,
        )  # fmt: skip

    def put_detail(self, user_id: str, kind: str, key: str, day: str, payload: Any, retry_at: float | None = None):
        """Сохранить объёмный раздел. Без payload — отметка, что спрашивали и данных нет."""
        now = time.time()
        self.run(
            "INSERT INTO garmin_detail (user_id, kind, key, day, payload, fetched_at, changed_at, retry_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (user_id, kind, key) DO UPDATE SET "
            "changed_at = CASE WHEN payload IS excluded.payload THEN changed_at ELSE excluded.changed_at END, "
            "day = excluded.day, payload = excluded.payload, fetched_at = excluded.fetched_at, "
            "retry_at = excluded.retry_at",
            user_id, kind, key, day, None if payload is None else pack(payload), now, now, retry_at,
        )  # fmt: skip

    def detail(self, user_id: str, kind: str, start: str, end: str) -> dict[str, Any]:
        """Объёмный раздел по дням, а для тренировок по их номерам."""
        rows = self.all(
            "SELECT key, payload FROM garmin_detail WHERE user_id = ? AND kind = ? AND day BETWEEN ? AND ? "
            "AND payload IS NOT NULL ORDER BY day",
            user_id, kind, start, end,
        )  # fmt: skip
        return {r["key"]: unpack(r["payload"]) for r in rows}

    def daily(self, user_id: str, kind: str, start: str, end: str) -> dict[str, dict[str, Any]]:
        rows = self.all(
            "SELECT day, payload FROM garmin_daily WHERE user_id = ? AND kind = ? AND day BETWEEN ? AND ? "
            "ORDER BY day",
            user_id, kind, start, end,
        )  # fmt: skip
        return {r["day"]: json.loads(r["payload"]) for r in rows}

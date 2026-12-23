"""Расписание: свежие данные Garmin, постепенная загрузка истории и ночные копии."""

import asyncio
import json
import logging
import shutil
import time
from collections import defaultdict
from collections.abc import Callable
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from . import backup
from .balance import today
from .db import Database
from .garmin import Garmin, GarminError, Unavailable
from .google import Google, GoogleError

log = logging.getLogger(__name__)

HOURLY = 3600
AWAKE = range(7, 24)
DETAIL_HOURS = (10, 22)  # утром готов сон, вечером тренировки
BACKUP_HOUR = 4
RESERVE = 25  # столько запросов в день держим для свежих данных
HISTORY_PER_TICK = 4
FLOOR = date(2005, 1, 1)
PAGE = 50

# Дней в одном запросе и сколько пустых дней подряд считать концом истории.
WINDOWS = {"summary": (180, 720), "weight": (180, 1080), "sleep": (28, 364), "hrv": (28, 364)}
STREAMS = ("summary", "weight", "activities", "sleep", "hrv", "fit")


class Sync:
    def __init__(self, db: Database, garmin: Garmin, google: Google, data_dir: Path):
        self.db, self.garmin, self.google, self.data_dir = db, garmin, google, data_dir
        self.locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self.fetchers = {
            "summary": garmin.summaries, "weight": garmin.weight, "sleep": garmin.sleep,
            "hrv": garmin.hrv, "heart_rate": garmin.heart_rate,
        }  # fmt: skip

    async def store(self, user_id: str, kind: str, start: date, end: date) -> int:
        rows = await self.fetchers[kind](user_id, start.isoformat(), end.isoformat())
        for day, payload in rows.items():
            self.db.put_daily(user_id, kind, day, payload)
        return len(rows)

    async def store_activities(self, user_id: str, offset: int, limit: int) -> int:
        rows = await self.garmin.activities(user_id, offset, limit)
        for a in rows:
            self.db.run(
                "INSERT INTO activities (user_id, id, day, payload) VALUES (?, ?, ?, ?) "
                "ON CONFLICT (user_id, id) DO UPDATE SET day = excluded.day, payload = excluded.payload",
                user_id, a["activityId"], a["startTimeLocal"][:10], json.dumps(a, ensure_ascii=False),
            )  # fmt: skip
        return len(rows)

    async def refresh(self, user_id: str, *, with_activities: bool = False) -> None:
        """Сводка за три дня одним запросом: часы могли синхронизироваться с опозданием."""
        async with self.locks[user_id]:
            user = self.db.user(user_id)
            if user is None:
                return
            now = today(user)
            await self.store(user_id, "summary", now - timedelta(days=2), now)
            if with_activities:
                await self.store_activities(user_id, 0, 20)
            self.db.update_user(user_id, last_sync_at=time.time(), garmin_error=None)

    async def details(self, user_id: str) -> None:
        async with self.locks[user_id]:
            user = self.db.user(user_id)
            if user is None:
                return
            now = today(user)
            week, yesterday = now - timedelta(days=6), now - timedelta(days=1)
            jobs = [self.store_activities(user_id, 0, 20)]
            jobs += [self.store(user_id, kind, week, now) for kind in ("sleep", "hrv", "weight")]
            if not self.db.daily(user_id, "heart_rate", str(yesterday), str(yesterday)):
                jobs.append(self.store(user_id, "heart_rate", yesterday, yesterday))
            failure = None
            for job in jobs:
                if failure:
                    job.close()
                    continue
                try:
                    await job
                except GarminError as e:
                    # Один недоступный раздел не мешает остальным, общий отказ останавливает всё.
                    if self._stopped(user_id, e):
                        failure = e
                    else:
                        log.warning("Garmin, пользователь %s: %s", user_id, e)
            if failure:
                raise failure

    def _stopped(self, user_id: str, error: GarminError) -> bool:
        user = self.db.user(user_id)
        return not isinstance(error, Unavailable) or user is None or user["garmin_retry_at"] > time.time()

    # --- история ---

    def start_history(self, user_id: str) -> None:
        user = self.db.user(user_id)
        assert user is not None
        for stream in STREAMS:
            cursor = "0" if stream in ("activities", "fit") else today(user).isoformat()
            self.db.run("INSERT OR IGNORE INTO history (user_id, stream, cursor) VALUES (?, ?, ?)",
                        user_id, stream, cursor)  # fmt: skip

    def history_status(self, user_id: str) -> dict[str, Any]:
        rows = {r["stream"]: r for r in self.db.all("SELECT * FROM history WHERE user_id = ?", user_id)}
        files = {r["fit_state"]: r["n"] for r in self.db.all(
            "SELECT fit_state, COUNT(*) AS n FROM activities WHERE user_id = ? GROUP BY fit_state",
            user_id)}  # fmt: skip
        out: dict[str, Any] = {}
        for stream in STREAMS:
            if row := rows.get(stream):
                out[stream] = {"done": bool(row["done"])}
                if stream in WINDOWS:
                    out[stream]["loaded_back_to"] = row["cursor"]
                if row["error"]:
                    out[stream]["last_error"] = row["error"]
        if "fit" in out:
            pending = files.get("pending", 0)
            out["fit"].update(saved=files.get("saved", 0), pending=pending, failed=files.get("failed", 0))
            out["fit"]["done"] = pending == 0 and bool(rows["activities"]["done"])
        return out

    async def history_step(self, user_id: str) -> bool:
        """Один запрос за прошлыми данными. False — сейчас делать нечего."""
        async with self.locks[user_id]:
            rows = {r["stream"]: r for r in self.db.all(
                "SELECT * FROM history WHERE user_id = ? AND done = 0 AND retry_at <= ?",
                user_id, time.time())}  # fmt: skip
            stream = next((s for s in STREAMS if s in rows), None)
            if stream is None:
                return False
            try:
                if stream == "fit":
                    return await self._fit_step(user_id)
                if stream == "activities":
                    await self._activities_step(user_id, rows[stream])
                else:
                    await self._window_step(user_id, stream, rows[stream])
            except GarminError as e:
                if self._stopped(user_id, e):
                    raise
                self.db.run("UPDATE history SET error = ?, retry_at = ? WHERE user_id = ? AND stream = ?",
                            str(e), time.time() + 6 * HOURLY, user_id, stream)  # fmt: skip
            return True

    async def _window_step(self, user_id: str, stream: str, row: dict[str, Any]) -> None:
        size, stop_after = WINDOWS[stream]
        end = date.fromisoformat(row["cursor"])
        start = max(FLOOR, end - timedelta(days=size - 1))
        found = await self.store(user_id, stream, start, end)
        empty = 0 if found else row["empty_days"] + size
        done = start == FLOOR or empty >= stop_after
        self.db.run(
            "UPDATE history SET cursor = ?, empty_days = ?, done = ?, error = NULL WHERE user_id = ? AND stream = ?",
            str(max(FLOOR, start - timedelta(days=1))), empty, int(done), user_id, stream,
        )  # fmt: skip

    async def _activities_step(self, user_id: str, row: dict[str, Any]) -> None:
        offset = int(row["cursor"])
        found = await self.store_activities(user_id, offset, PAGE)
        self.db.run(
            "UPDATE history SET cursor = ?, done = ?, error = NULL WHERE user_id = ? AND stream = 'activities'",
            str(offset + found), int(found < PAGE), user_id,
        )  # fmt: skip

    async def _fit_step(self, user_id: str) -> bool:
        row = self.db.one(
            "SELECT id FROM activities WHERE user_id = ? AND fit_state = 'pending' ORDER BY day DESC LIMIT 1",
            user_id,
        )
        if row is None:
            return False
        try:
            content = await self.garmin.activity_file(user_id, row["id"])
        except Unavailable as e:
            if e.status not in (400, 404):
                raise
            content = b""  # у тренировок, введённых вручную, файла нет
        state = "saved" if content else "failed"
        if content:
            path = backup.fit_path(self.data_dir, user_id, row["id"])
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        self.db.run("UPDATE activities SET fit_state = ? WHERE user_id = ? AND id = ?", state, user_id, row["id"])
        return True

    def remove_files(self, user_id: str) -> None:
        shutil.rmtree(self.data_dir / "fit" / user_id, ignore_errors=True)

    # --- расписание ---

    async def tick(self, user_id: str) -> None:
        user = self.db.user(user_id)
        if user is None:
            return
        local, now = datetime.now(ZoneInfo(user["timezone"])), time.time()
        if user["garmin_key"] and user["garmin_retry_at"] <= now:
            try:
                await self._garmin_tick(user, local, now)
            except GarminError as e:
                log.warning("Garmin, пользователь %s: %s", user_id, e)
                self.db.update_user(user_id, garmin_error=str(e))
                current = self.db.user(user_id)
                if current and current["garmin_retry_at"] <= now:
                    self.db.update_user(user_id, garmin_retry_at=now + 900)
        due = local.hour >= BACKUP_HOUR and user["last_backup_day"] != local.date().isoformat()
        if user["google_refresh"] and due and user["backup_retry_at"] <= now:
            try:
                async with self.locks[user_id]:
                    await backup.run(self.db, self.google, self.data_dir, user_id)
            except GoogleError as e:
                log.warning("Копия, пользователь %s: %s", user_id, e)

    async def _garmin_tick(self, user: dict[str, Any], local: datetime, now: float) -> None:
        user_id = user["id"]
        if user["last_sync_at"] == 0 or (local.hour in AWAKE and now - user["last_sync_at"] >= HOURLY):
            await self.refresh(user_id)
        passed = [h for h in DETAIL_HOURS if local.hour >= h]
        slot = f"{local.date()}T{passed[-1]}" if passed else None
        if slot and user["last_detail_slot"] != slot:
            # Отмечаем заранее: сбой одного раздела не должен повторять все запросы каждую минуту.
            self.db.update_user(user_id, last_detail_slot=slot)
            await self.details(user_id)
        if user["history_retry_at"] > now:
            return
        for _ in range(HISTORY_PER_TICK):
            if self.garmin.remaining(user_id) <= self.reserve(local):
                return
            if not await self.history_step(user_id):
                return

    @staticmethod
    def reserve(local: datetime) -> int:
        """Запас на остаток суток UTC: ближе к их концу его можно отдать истории."""
        hours_left = 24 - local.astimezone(ZoneInfo("UTC")).hour
        return max(3, round(RESERVE * hours_left / 24))

    async def forever(self, allowed: Callable[[str], bool]) -> None:
        while True:
            for row in self.db.all("SELECT id, email FROM users"):
                if not allowed(row["email"]):
                    continue  # доступ закрыт: данные лежат, но новых запросов от его имени нет
                try:
                    await self.tick(row["id"])
                except Exception:
                    log.exception("Сбой расписания, пользователь %s", row["id"])
            self.db.run("DELETE FROM oauth_grants WHERE expires_at < ?", time.time())
            await asyncio.sleep(60)

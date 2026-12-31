"""Расписание: свежие данные Garmin, загрузка истории, повторная сверка и ночные копии.

Как копия догоняет Garmin:
- история загружается подряд отдельной задачей на человека, в темпе из garmin.py;
- сводка за три дня и последние тренировки читаются каждый час, остальные разделы за неделю — утром и вечером;
- раз в месяц история перечитывается целиком, так находятся поздние правки и удаления;
- если сводка дня изменилась, подробные ряды этого дня запрашиваются заново.
"""

import asyncio
import json
import logging
import math
import shutil
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from . import backup
from .balance import today
from .catalog import ACTIVITY_ITEMS, DETAILED, ITEMS, PROBED, PURGED, RANGES, SNAPSHOTS, poorer
from .db import Database, unpack
from .garmin import RESERVE, Garmin, GarminError, Unavailable
from .google import Google, GoogleError

log = logging.getLogger(__name__)

HOURLY = 3600
AWAKE = range(7, 24)
DETAIL_HOURS = (10, 22)  # утром готов сон, вечером остальное за день
BACKUP_HOUR = 4
FLOOR = date(2005, 1, 1)
PAGE = 40
AUDIT_EVERY = 30 * 86_400  # как часто перечитывать историю целиком
MIRROR_DAYS = 120  # давнее Garmin убирает сам: пропажу старого дня не считаем удалением
RECHECK_AFTER = 20 * HOURLY  # не чаще перезапрашивать подробности изменившегося дня
MORNING = ("sleep", "hrv", "weight")
EVENING = tuple(k for k in RANGES if k != "summary")
LISTS = ("summary", "weight", "activities", *(k for k in RANGES if k not in ("summary", "weight")))
LATE = ("day_summary",)
STREAMS = (*LISTS, "fit", *(k for k in ITEMS if k not in LATE), *LATE, "profile")

# День, за который часы что-то записали. Пустые дни до покупки часов подробно не запрашиваем.
WORN = ("(COALESCE(b.payload ->> '$.calories.burnedActive', 0) > 0 "
        "OR COALESCE(b.payload ->> '$.movement.steps.value', 0) > 0 "
        "OR COALESCE(b.payload ->> '$.heartRate.maxValue', 0) > 0)")  # fmt: skip
# Из какого списка брать дни для подробного раздела.
BASES = {
    "sleep_detail": "b.kind = 'sleep'",
    "heart_rate": f"b.kind = 'summary' AND {WORN}",
    "hrv_detail": "b.kind = 'hrv'",
    "spo2": f"b.kind = 'summary' AND {WORN}",
    "day_summary": f"b.kind = 'summary' AND {WORN}",
}
SPO2_ASLEEP = "b.kind = 'sleep' AND COALESCE(b.payload ->> '$.averageSpO2Value', 0) > 0"


def _essence(activity: dict[str, Any]) -> dict[str, Any]:
    """Тренировка без полей, которые меняются сами: ссылок на фото и сведений о владельце."""
    return {k: v for k, v in activity.items() if not k.startswith("owner") and "url" not in k.lower()}


class Sync:
    def __init__(self, db: Database, garmin: Garmin, google: Google, data_dir: Path):
        self.db, self.garmin, self.google, self.data_dir = db, garmin, google, data_dir
        self.locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self.loading: dict[str, asyncio.Task[None]] = {}

    # --- запись в базу ---

    async def store(self, user_id: str, kind: str, start: date, end: date) -> dict[str, Any]:
        rows = await self.garmin.days(user_id, kind, str(start), str(end))
        rows = {d: p for d, p in rows.items() if str(start) <= d <= str(end)}
        if RANGES[kind].deletable:
            known = {r["day"] for r in self.db.all(
                "SELECT day FROM garmin_daily WHERE user_id = ? AND kind = ? AND day BETWEEN ? AND ?",
                user_id, kind, str(start), str(end))}  # fmt: skip
            if known - rows.keys():
                # День пропал из ответа. Спрашиваем ещё раз, чтобы не удалить данные из-за сбоя.
                again = await self.garmin.days(user_id, kind, str(start), str(end))
                rows |= {d: p for d, p in again.items() if d in known}
                gone = known - rows.keys()
                if not RANGES[kind].manual:
                    gone = {d for d in gone if d >= str(date.today() - timedelta(days=MIRROR_DAYS))}
                if len(gone) > 3 and len(gone) > len(known) // 2:
                    # Столько руками не удаляют: скорее Garmin перестал отдавать старое. Архив бережём.
                    log.warning("Garmin, пользователь %s, %s: пропало %d дней с %s, оставляем у себя",
                                user_id, kind, len(gone), start)  # fmt: skip
                    gone = set()
                for day in gone:
                    self.db.run("DELETE FROM garmin_daily WHERE user_id = ? AND kind = ? AND day = ?",
                                user_id, kind, day)  # fmt: skip
                    if kind in ("sleep", "hrv"):
                        self.db.run("DELETE FROM garmin_detail WHERE user_id = ? AND kind = ? AND key = ?",
                                    user_id, f"{kind}_detail", day)  # fmt: skip
        for day, payload in rows.items():
            if kind in DETAILED:
                self._put_detail(user_id, kind, day, day, payload)
            else:
                self.db.put_daily(user_id, kind, day, payload)
        return rows

    def _put_detail(self, user_id: str, kind: str, key: str, day: str, payload: Any) -> None:
        """Записать подробности. Если Garmin свои ряды уже убрал, сохранённые остаются."""
        if kind in PURGED:
            old = self.db.one("SELECT payload FROM garmin_detail WHERE user_id = ? AND kind = ? AND key = ? "
                              "AND payload IS NOT NULL", user_id, kind, key)  # fmt: skip
            if old and poorer(payload, unpack(old["payload"])):
                self.db.run("UPDATE garmin_detail SET fetched_at = ?, retry_at = NULL "
                            "WHERE user_id = ? AND kind = ? AND key = ?", time.time(), user_id, kind, key)  # fmt: skip
                return
        self.db.put_detail(user_id, kind, key, day, payload)

    async def store_activities(self, user_id: str, offset: int, limit: int) -> int:
        rows = await self.garmin.activities(user_id, offset, limit)
        for a in rows:
            old = self.db.one("SELECT payload FROM activities WHERE user_id = ? AND id = ?", user_id, a["activityId"])
            changed = old is None or _essence(json.loads(old["payload"])) != _essence(a)
            self.db.run(
                "INSERT INTO activities (user_id, id, day, payload, changed_at) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT (user_id, id) DO UPDATE SET day = excluded.day, payload = excluded.payload, "
                "changed_at = COALESCE(excluded.changed_at, changed_at)",
                user_id, a["activityId"], a["startTimeLocal"][:10], json.dumps(a, ensure_ascii=False),
                time.time() if changed else None,
            )  # fmt: skip
        await self._drop_deleted(user_id, rows, offset)
        return len(rows)

    async def _drop_deleted(self, user_id: str, rows: list[dict[str, Any]], offset: int) -> None:
        """Убрать тренировки, удалённые в Garmin: у нас они есть, а в списке между соседями их нет."""
        if not rows:
            return
        starts = [a["startTimeLocal"] for a in rows]
        newest = "9" if offset == 0 else max(starts)
        oldest = "" if self._last_page(offset, len(rows)) else min(starts)
        listed = {a["activityId"] for a in rows}
        missing = [r["id"] for r in self.db.all(
            "SELECT id FROM activities WHERE user_id = ? AND payload ->> '$.startTimeLocal' > ? "
            "AND payload ->> '$.startTimeLocal' < ? ORDER BY day DESC", user_id, oldest, newest)
            if r["id"] not in listed]  # fmt: skip
        for activity_id in missing[:5]:
            if await self.garmin.activity_exists(user_id, activity_id):
                continue
            self.db.run("DELETE FROM activities WHERE user_id = ? AND id = ?", user_id, activity_id)
            for kind in ACTIVITY_ITEMS:
                self.db.run("DELETE FROM garmin_detail WHERE user_id = ? AND kind = ? AND key = ?",
                            user_id, kind, str(activity_id))  # fmt: skip
            backup.fit_path(self.data_dir, user_id, activity_id).unlink(missing_ok=True)

    @staticmethod
    def _last_page(offset: int, found: int) -> bool:
        """Страницы перекрываются на одну запись. Длине страницы не верим: Garmin может отдавать меньше, чем просили."""
        return found == 0 or (offset > 0 and found == 1)

    # --- свежие данные ---

    async def refresh(self, user_id: str) -> None:
        """Сводка за три дня и последние тренировки: часы могли синхронизироваться с опозданием."""
        async with self.locks[user_id]:
            user = self.db.user(user_id)
            if user is None:
                return
            now = today(user)
            await self.store(user_id, "summary", now - timedelta(days=2), now)
            self.db.update_user(user_id, last_sync_at=time.time(), garmin_error=None)
            try:
                await self.store_activities(user_id, 0, PAGE)
            except GarminError as e:
                # Сводка уже получена. Отказ одного списка тренировок не должен её задерживать.
                if self._stopped(user_id, e):
                    raise
                log.warning("Garmin, пользователь %s, тренировки: %s", user_id, e)
            else:
                self.db.update_user(user_id, last_activities_at=time.time())

    async def details(self, user_id: str, *, evening: bool = False) -> None:
        """Остальные разделы за неделю. Тренировки приходят каждый час вместе со сводкой."""
        async with self.locks[user_id]:
            user = self.db.user(user_id)
            if user is None:
                return
            now = today(user)
            week = now - timedelta(days=6)
            jobs: list[Callable[[], Awaitable[Any]]] = [
                partial(self.store, user_id, kind, week, now) for kind in (EVENING if evening else MORNING)
            ]
            if evening:
                jobs += [partial(self._probe_recent, user_id, kind, now) for kind in PROBED]
                jobs.append(lambda: self._snapshots(user_id, now))
            for job in jobs:
                try:
                    await job()
                except GarminError as e:
                    # Один недоступный раздел не мешает остальным, общий отказ останавливает всё.
                    if self._stopped(user_id, e):
                        raise
                    log.warning("Garmin, пользователь %s: %s", user_id, e)

    async def _probe_recent(self, user_id: str, kind: str, now: date) -> None:
        """Дневник еды и подобное: если человек им пользуется — последние дни, если нет — проверка раз в неделю."""
        _, step, _ = PROBED[kind]
        last = self.db.one("SELECT MAX(day) AS day FROM garmin_detail WHERE user_id = ? AND kind = ?", user_id, kind)
        used = self._used(user_id, kind)
        days = [now]
        if step > 1 or not used:
            if last and last["day"] and last["day"] > str(now - timedelta(days=7)):
                return
        else:
            days += [now - timedelta(days=1), now - timedelta(days=2)]
        for day in days:
            await self._fetch_item(user_id, kind, str(day), str(day), now)
        if not used and self._used(user_id, kind):
            # Человек начал пользоваться разделом: ищем его записи и в прошлом.
            self.db.run("UPDATE history SET done = 0, cursor = ?, empty_days = 0 WHERE user_id = ? AND stream = ?",
                        str(now - timedelta(days=1)), user_id, kind)  # fmt: skip

    def _used(self, user_id: str, kind: str) -> bool:
        return bool(self.db.one("SELECT 1 FROM garmin_detail WHERE user_id = ? AND kind = ? AND payload IS NOT NULL "
                                "LIMIT 1", user_id, kind))  # fmt: skip

    async def _snapshots(self, user_id: str, now: date) -> None:
        row = self.db.one("SELECT cursor FROM history WHERE user_id = ? AND stream = 'profile'", user_id)
        if row and row["cursor"] > str(now - timedelta(days=7)):
            return
        for kind in SNAPSHOTS:
            try:
                body = await self.garmin.snapshot(user_id, kind)
            except Unavailable as e:
                if self._stopped(user_id, e):
                    raise
                log.warning("Garmin, пользователь %s, %s: %s", user_id, kind, e)
                continue
            last = self.db.one("SELECT payload FROM garmin_daily WHERE user_id = ? AND kind = ? "
                               "ORDER BY day DESC LIMIT 1", user_id, kind)  # fmt: skip
            if body and (last is None or json.loads(last["payload"]) != body):
                self.db.put_daily(user_id, kind, str(now), body)
        self.db.run("UPDATE history SET cursor = ?, done = 1 WHERE user_id = ? AND stream = 'profile'",
                    str(now), user_id)  # fmt: skip

    def _stopped(self, user_id: str, error: GarminError) -> bool:
        user = self.db.user(user_id)
        return not isinstance(error, Unavailable) or user is None or user["garmin_retry_at"] > time.time()

    # --- история ---

    def start_history(self, user_id: str) -> None:
        user = self.db.user(user_id)
        assert user is not None
        for stream in STREAMS:
            cursor = {"activities": "0", "fit": "0", "profile": ""}.get(stream, today(user).isoformat())
            self.db.run("INSERT OR IGNORE INTO history (user_id, stream, cursor) VALUES (?, ?, ?)",
                        user_id, stream, cursor)  # fmt: skip

    def history_status(self, user_id: str) -> dict[str, Any]:
        """Что уже скачано: списки по дням, подробности и файлы тренировок."""
        user = self.db.user(user_id)
        rows = {r["stream"]: r for r in self.db.all("SELECT * FROM history WHERE user_id = ?", user_id)}
        if user is None or not rows:
            return {}
        stored = {r["kind"]: r for r in self.db.all(
            "SELECT kind, MIN(day) AS first, COUNT(*) AS n FROM garmin_daily WHERE user_id = ?1 GROUP BY kind "
            "UNION ALL SELECT kind, MIN(day), COUNT(*) FROM garmin_detail "
            "WHERE user_id = ?1 AND payload IS NOT NULL GROUP BY kind", user_id)}  # fmt: skip
        files = {r["fit_state"]: r["n"] for r in self.db.all(
            "SELECT fit_state, COUNT(*) AS n FROM activities WHERE user_id = ? GROUP BY fit_state",
            user_id)}  # fmt: skip
        listed = all(rows[s]["done"] or rows[s]["pass"] for s in ("summary", "sleep", "hrv", "activities") if s in rows)
        out: dict[str, Any] = {}
        for stream, row in rows.items():
            info: dict[str, Any] = {"done": bool(row["done"] or row["pass"])}
            if stream == "fit":
                pending = files.get("pending", 0)
                info = {"done": listed and pending == 0, "saved": files.get("saved", 0), "pending": pending,
                        "failed": files.get("failed", 0)}  # fmt: skip
            elif stream in BASES or stream in ACTIVITY_ITEMS or stream == "menstrual_summary":
                pending = self._due(user_id, stream, today(user), count=True)
                info = {"done": listed and pending == 0, "pending": pending}
            if stream in stored:
                info.update(loaded_back_to=stored[stream]["first"], records=stored[stream]["n"])
            if row["error"]:
                info["last_error"] = row["error"]
            out[stream] = info
        return out

    async def history_step(self, user_id: str) -> bool:
        """Один шаг за прошлыми данными. False — сейчас делать нечего."""
        async with self.locks[user_id]:
            user = self.db.user(user_id)
            if user is None:
                return False
            now = time.time()
            for stream in LISTS:
                self.db.run(
                    "UPDATE history SET done = 0, pass = pass + 1, cursor = ?, empty_days = 0 "
                    "WHERE user_id = ? AND stream = ? AND done = 1 AND COALESCE(finished_at, 0) < ?",
                    "0" if stream == "activities" else str(today(user)), user_id, stream, now - AUDIT_EVERY,
                )  # fmt: skip
            rows = {r["stream"]: r for r in self.db.all(
                "SELECT * FROM history WHERE user_id = ? AND retry_at <= ?", user_id, now)}  # fmt: skip
            stream = next((s for s in LISTS if s in rows and not rows[s]["done"]), None)
            try:
                if stream == "activities":
                    await self._activities_step(user_id, rows[stream])
                elif stream:
                    await self._window_step(user_id, stream, rows[stream])
                else:
                    work = self._next_item(user_id, rows, today(user))
                    if work is None:
                        return False
                    day, stream, key = work
                    if stream == "fit":
                        await self._fit_step(user_id, int(key))
                    else:
                        await self._item_step(user_id, stream, key, day, rows[stream], today(user))
            except GarminError as e:
                if self._stopped(user_id, e):
                    raise
                # Отказ 4xx сам не пройдёт, поэтому такой раздел проверяем раз в неделю.
                refused = isinstance(e, Unavailable) and e.status is not None and e.status < 500
                pause = 168 if refused else 1 if isinstance(e, Unavailable) and e.temporary else 6
                self.db.run("UPDATE history SET error = ?, retry_at = ? WHERE user_id = ? AND stream = ?",
                            str(e), now + pause * HOURLY, user_id, stream)  # fmt: skip
            return True

    async def _window_step(self, user_id: str, stream: str, row: dict[str, Any]) -> None:
        spec = RANGES[stream]
        floor = self._floor(user_id, stream)
        end = date.fromisoformat(row["cursor"])
        start = max(floor, end - timedelta(days=spec.window - 1))
        found = await self.store(user_id, stream, start, end) if start <= end else {}
        worn = self._first_worn(user_id) if stream == "summary" else None
        filled = bool(worn and worn <= end) if stream == "summary" and found else bool(found)
        empty = 0 if filled else row["empty_days"] + spec.window
        table = "garmin_detail" if stream in DETAILED else "garmin_daily"
        first = self.db.one(f"SELECT MIN(day) AS day FROM {table} WHERE user_id = ? AND kind = ?", user_id, stream)
        # При повторной сверке пустой промежуток — не конец: дальше могут лежать уже скачанные дни.
        older = stream != "summary" and first and first["day"] and first["day"] < str(start)
        done = start <= floor or (empty >= spec.stop_after and not older)
        self.db.run(
            "UPDATE history SET cursor = ?, empty_days = ?, done = ?, finished_at = ?, error = NULL "
            "WHERE user_id = ? AND stream = ?",
            str(max(FLOOR, start - timedelta(days=1))), empty, int(done), time.time() if done else None,
            user_id, stream,
        )  # fmt: skip

    def _first_worn(self, user_id: str) -> date | None:
        row = self.db.one(f"SELECT MIN(day) AS day FROM garmin_daily b WHERE user_id = ? AND kind = 'summary' "
                          f"AND {WORN}", user_id)  # fmt: skip
        return date.fromisoformat(row["day"]) if row and row["day"] else None

    def _floor(self, user_id: str, stream: str) -> date:
        """Раньше первого дня с часами искать нечего, кроме того, что человек вводит руками."""
        summary = self.db.one("SELECT done, pass FROM history WHERE user_id = ? AND stream = 'summary'", user_id)
        if stream == "summary" or (stream in RANGES and RANGES[stream].manual) or not summary:
            return FLOOR
        return (self._first_worn(user_id) or FLOOR) if summary["done"] or summary["pass"] else FLOOR

    async def _activities_step(self, user_id: str, row: dict[str, Any]) -> None:
        offset = int(row["cursor"])
        found = await self.store_activities(user_id, offset, PAGE)
        done = self._last_page(offset, found)
        self.db.run(
            "UPDATE history SET cursor = ?, done = ?, finished_at = ?, error = NULL "
            "WHERE user_id = ? AND stream = 'activities'",
            str(offset + max(found - 1, 1)), int(done), time.time() if done else None, user_id,
        )  # fmt: skip

    # --- подробности: один запрос на день или тренировку ---

    def _next_item(self, user_id: str, rows: dict[str, Any], now: date) -> tuple[str, str, str] | None:
        """Самый свежий незаполненный день среди всех разделов: сначала недавнее, потом старое."""
        found = []
        for stream in (s for s in STREAMS if s in rows and s not in LISTS and s not in LATE and s != "profile"):
            if work := self._pending(user_id, stream, rows[stream], now):
                found.append((work[1], stream, work[0]))
        if found:
            return max(found, key=lambda w: w[0])
        for stream in (s for s in LATE if s in rows):
            if work := self._pending(user_id, stream, rows[stream], now):
                return work[1], stream, work[0]
        return None

    def _pending(self, user_id: str, stream: str, row: dict[str, Any], now: date) -> tuple[str, str] | None:
        """Ключ и день следующего запроса раздела."""
        if stream == "fit":
            fit = self.db.one("SELECT id, day FROM activities WHERE user_id = ? AND fit_state = 'pending' "
                              "ORDER BY day DESC LIMIT 1", user_id)  # fmt: skip
            return (str(fit["id"]), fit["day"]) if fit else None
        if stream not in PROBED:
            return self._due(user_id, stream, now)
        if not row["done"]:
            return row["cursor"], row["cursor"]
        again = self.db.one(
            "SELECT key, day FROM garmin_detail WHERE user_id = ? AND kind = ? "
            "AND (retry_at <= ? OR (payload IS NOT NULL AND fetched_at < ?)) ORDER BY day DESC LIMIT 1",
            user_id, stream, time.time(), time.time() - AUDIT_EVERY,
        )  # fmt: skip
        return (again["key"], again["day"]) if again else None

    def _due(self, user_id: str, stream: str, now: date, *, count: bool = False) -> Any:
        """Дни и тренировки, у которых нет подробностей или основная запись с тех пор изменилась."""
        if stream in ACTIVITY_ITEMS:
            base, key, where = "activities", "CAST(b.id AS TEXT)", "1"
        elif stream == "menstrual_summary":
            base, key, where = "garmin_detail", "b.day", "b.kind = 'menstrual_day' AND b.payload IS NOT NULL"
        else:
            base, key, where = "garmin_daily", "b.day", BASES[stream]
            if stream == "spo2" and self._always_empty(user_id, stream):
                where = SPO2_ASLEEP
        # Вчерашний день берём после десяти утра: ночью часы ещё могли не передать его целиком.
        local = datetime.now(ZoneInfo(self.db.user(user_id)["timezone"]))  # type: ignore[index]
        last = now - timedelta(days=1 if local.hour >= DETAIL_HOURS[0] else 2)
        changed = "COALESCE(b.fetched_at, 0)" if stream == "menstrual_summary" else "COALESCE(b.changed_at, 0)"
        sql = (
            f"FROM {base} b LEFT JOIN garmin_detail d ON d.user_id = b.user_id AND d.kind = ? AND d.key = {key} "
            f"WHERE b.user_id = ? AND b.day <= ? AND {where} AND (d.key IS NULL OR d.retry_at <= ? "
            f"OR ({changed} > d.fetched_at AND d.fetched_at < ?))"
        )
        moment = time.time()
        until = str(now) if stream in ACTIVITY_ITEMS else str(last)
        args = (stream, user_id, until, moment, moment - RECHECK_AFTER)
        if count:
            return self.db.one(f"SELECT COUNT(*) AS n {sql}", *args)["n"]  # type: ignore[index]
        row = self.db.one(f"SELECT {key} AS key, b.day AS day {sql} ORDER BY b.day DESC LIMIT 1", *args)
        return (row["key"], row["day"]) if row else None

    def _always_empty(self, user_id: str, kind: str) -> bool:
        """Тридцать дней подряд пусто: датчик, скорее всего, выключен."""
        rows = self.db.all("SELECT payload IS NOT NULL AS filled FROM garmin_detail WHERE user_id = ? AND kind = ? "
                           "ORDER BY day DESC LIMIT 30", user_id, kind)  # fmt: skip
        return len(rows) == 30 and not any(r["filled"] for r in rows)

    async def _fetch_item(self, user_id: str, kind: str, key: str, day: str, now: date) -> bool:
        body = await self.garmin.item(user_id, kind, key, str(now))
        self._put_detail(user_id, kind, key, day, body)
        return body is not None

    async def _item_step(
        self, user_id: str, stream: str, key: str, day: str, row: dict[str, Any], now: date
    ) -> None:  # fmt: skip
        walking = stream in PROBED and not row["done"]
        filled, failure = False, None
        try:
            filled = await self._fetch_item(user_id, stream, key, day, now)
        except Unavailable as e:
            if e.temporary or self._stopped(user_id, e):
                raise
            # Отложить сбойный день на неделю и идти дальше. Уже сохранённые данные остаются.
            failure = e
            self.db.run(
                "INSERT INTO garmin_detail (user_id, kind, key, day, fetched_at, retry_at) VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (user_id, kind, key) DO UPDATE SET fetched_at = excluded.fetched_at, "
                "retry_at = excluded.retry_at",
                user_id, stream, key, day, time.time(), time.time() + 168 * HOURLY,
            )  # fmt: skip
        if walking:
            _, step, stop_after = PROBED[stream]
            empty = 0 if filled else row["empty_days"] + (failure is None)
            before = date.fromisoformat(key) - timedelta(days=step)
            done = empty >= stop_after or before < self._floor(user_id, stream)
            self.db.run("UPDATE history SET cursor = ?, empty_days = ?, done = ? WHERE user_id = ? AND stream = ?",
                        str(before), empty, int(done), user_id, stream)  # fmt: skip
        if failure and row["error"]:
            raise failure  # второй отказ подряд: дело в разделе, а не в этом дне
        self.db.run("UPDATE history SET error = ? WHERE user_id = ? AND stream = ?",
                    str(failure) if failure else None, user_id, stream)  # fmt: skip

    async def _fit_step(self, user_id: str, activity_id: int) -> None:
        try:
            content = await self.garmin.activity_file(user_id, activity_id)
        except Unavailable as e:
            if e.status not in (400, 404):
                raise
            content = b""  # у тренировок, введённых вручную, файла нет
        if content:
            path = backup.fit_path(self.data_dir, user_id, activity_id)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        self.db.run("UPDATE activities SET fit_state = ? WHERE user_id = ? AND id = ?",
                    "saved" if content else "failed", user_id, activity_id)  # fmt: skip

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
                self._failed(user_id, e)
        due = local.hour >= BACKUP_HOUR and user["last_backup_day"] != local.date().isoformat()
        if user["google_refresh"] and due and user["backup_retry_at"] <= now:
            try:
                async with self.locks[user_id]:
                    await backup.run(self.db, self.google, self.data_dir, user_id)
            except GoogleError as e:
                log.warning("Копия, пользователь %s: %s", user_id, e)

    def _failed(self, user_id: str, error: GarminError) -> None:
        log.warning("Garmin, пользователь %s: %s", user_id, error)
        user, now = self.db.user(user_id), time.time()
        if user:
            retry_at = user["garmin_retry_at"] if user["garmin_retry_at"] > now else now + 900
            self.db.update_user(user_id, garmin_error=str(error), garmin_retry_at=retry_at)

    async def _garmin_tick(self, user: dict[str, Any], local: datetime, now: float) -> None:
        user_id = user["id"]
        if user["last_sync_at"] == 0 or (local.hour in AWAKE and now - user["last_sync_at"] >= HOURLY):
            await self.refresh(user_id)
        passed = [h for h in DETAIL_HOURS if local.hour >= h]
        slot = f"{local.date()}T{passed[-1]}" if passed else None
        if slot and user["last_detail_slot"] != slot:
            # Отмечаем заранее: сбой одного раздела не должен повторять все запросы каждую минуту.
            self.db.update_user(user_id, last_detail_slot=slot)
            await self.details(user_id, evening=passed[-1] == DETAIL_HOURS[-1])

    async def load_history(self, user_id: str) -> None:
        """Качать прошлое подряд, пока оно не кончится или Garmin не попросит остановиться.

        Замок человека свободен между шагами, поэтому свежие данные и чат не ждут конца загрузки.
        """
        self.start_history(user_id)  # после обновления сервера могли появиться новые разделы
        try:
            while self._can_load(user_id) and await self.history_step(user_id):
                await asyncio.sleep(0)
        except GarminError as e:
            self._failed(user_id, e)
        except Exception:
            log.exception("Сбой загрузки истории, пользователь %s", user_id)

    def _can_load(self, user_id: str) -> bool:
        user = self.db.user(user_id)
        if user is None or not user["garmin_key"]:
            return False
        if max(user["garmin_retry_at"], user["history_retry_at"]) > time.time():
            return False
        return self.garmin.remaining(user_id) > self.reserve(datetime.now(ZoneInfo(user["timezone"])))

    def keep_loading(self, user_id: str) -> None:
        """Запустить загрузку истории, если она не идёт."""
        task = self.loading.get(user_id)
        if (task is None or task.done()) and self._can_load(user_id):
            self.loading[user_id] = asyncio.create_task(self.load_history(user_id))

    def stop_loading(self, user_id: str) -> None:
        if task := self.loading.pop(user_id, None):
            task.cancel()

    def progress(self, user_id: str) -> dict[str, Any]:
        """Прошлые данные для чата. Минуты известны, когда скачаны списки дней и тренировок."""
        user, history = self.db.user(user_id), self.history_status(user_id)
        if user is None or not history:
            return {}
        paused = max(user["garmin_retry_at"], user["history_retry_at"])
        requests = sum(info.get("pending", 0) for info in history.values())
        listed = all(history[s]["done"] for s in ("summary", "sleep", "hrv", "activities") if s in history)
        return {
            "history_minutes_left": math.ceil(requests * max(self.garmin.interval(user_id), 1) / 60)
            if listed
            else None,
            "history_paused_until": paused if paused > time.time() else None,
            "history": history,
        }

    @staticmethod
    def reserve(local: datetime) -> int:
        """Запас на остаток суток UTC: ближе к их концу его можно отдать истории."""
        hours_left = 24 - local.astimezone(ZoneInfo("UTC")).hour
        return max(3, round(RESERVE * hours_left / 24))

    async def forever(self, allowed: Callable[[str], bool]) -> None:
        try:
            while True:
                for row in self.db.all("SELECT id, email FROM users"):
                    if not allowed(row["email"]):
                        self.stop_loading(row["id"])
                        continue  # доступ закрыт: данные лежат, но новых запросов от его имени нет
                    try:
                        await self.tick(row["id"])
                        self.keep_loading(row["id"])
                    except Exception:
                        log.exception("Сбой расписания, пользователь %s", row["id"])
                self.db.run("DELETE FROM oauth_grants WHERE expires_at < ?", time.time())
                await asyncio.sleep(60)
        finally:
            tasks = list(self.loading.values())
            for user_id in list(self.loading):
                self.stop_loading(user_id)
            await asyncio.gather(*tasks, return_exceptions=True)

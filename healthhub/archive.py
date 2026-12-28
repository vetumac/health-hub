"""Загрузка полного архива Garmin (Request Data Export).

Через API Garmin отдаёт подробные ряды только за последние месяцы, а в архиве лежат файлы самих часов за всё время.
Архив только дополняет базу: то, что уже получено через API, не меняется. Повторная загрузка безопасна.
"""

import asyncio
import json
import logging
import re
import shutil
import tempfile
import time
import zipfile
from array import array
from collections import defaultdict
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from .balance import today
from .db import Database, unpack
from .fit import EPOCH, BadFit, messages

log = logging.getLogger(__name__)

MAX_ARCHIVE = 1024**3
MAX_JSON = 64 * 1024**2
MAX_FIT = 32 * 1024**2
MAX_UNPACKED = 4 * 1024**3  # всего распакованных данных за одну загрузку
SPARE_DISK = 500 * 1024**2
FRESH_DAYS = 7  # последние дни берём через API: в архиве они могут быть неполными

# Виды записей в файлах часов.
MONITORING, MONITORING_INFO, STRESS, RESPIRATION, SLEEP_LEVEL, EVENT = 55, 103, 227, 297, 275, 21
WANTED = {MONITORING, MONITORING_INFO, STRESS, RESPIRATION, SLEEP_LEVEL, EVENT}
SLEEP_EVENT = 74
# Фазы в файле: 1 — без сна, 2 — лёгкий, 3 — глубокий, 4 — быстрый. В API: 0 — глубокий, 1, 2 — быстрый, 3 — без сна.
STAGES = {1: 3.0, 2: 1.0, 3: 0.0, 4: 2.0}

Night = tuple[int, int, list[tuple[int, int]]]


class BadArchive(Exception):
    """Архив не подошёл; текст можно показать человеку."""


class Series:
    """Замеры одного вида: секунды FIT и значения. Миллионы замеров в обычных списках не поместились бы в память."""

    def __init__(self) -> None:
        self.at, self.values = array("I"), array("h")

    def add(self, at: int, value: int) -> None:
        self.at.append(at)
        self.values.append(value)

    def days(self, windows: list[tuple[str, int, int]]) -> Iterator[tuple[str, dict[int, int]]]:
        """Разложить по местным суткам. Одинаковые замеры из разных файлов сливаются."""
        order = array("I", sorted(range(len(self.at)), key=self.at.__getitem__))
        i = 0
        for day, start, end in windows:
            while i < len(order) and self.at[order[i]] < start:
                i += 1
            found = {}
            while i < len(order) and self.at[order[i]] < end:
                found[(self.at[order[i]] + EPOCH) * 1000] = self.values[order[i]]
                i += 1
            if found:
                yield day, found


def _seconds(stamp: str) -> int:
    """Время Garmin по Гринвичу («2026-06-10T22:00:00.0») в секундах FIT."""
    return int(datetime.fromisoformat(stamp).replace(tzinfo=UTC).timestamp()) - EPOCH


def _stamp(seconds: int) -> str:
    return datetime.fromtimestamp(seconds + EPOCH, UTC).strftime("%Y-%m-%dT%H:%M:%S.0")


class Reader:
    """Содержимое архива. Имена папок и файлов Garmin менял, поэтому ищем по окончанию имени."""

    def __init__(self, path: Path):
        try:
            self.zip = zipfile.ZipFile(path)
        except zipfile.BadZipFile as e:
            raise BadArchive("Это не ZIP или файл загрузился не целиком") from e
        self.work, self.left = path.parent, MAX_UNPACKED
        if not self._find(r"UDSFile_[^/]*\.json"):
            self.zip.close()
            raise BadArchive("Это не полный архив Garmin: в нём нет дневных сводок (файлов UDSFile)")

    def _find(self, pattern: str) -> list[zipfile.ZipInfo]:
        return [i for i in self.zip.infolist() if re.search(rf"(?:^|[/_]){pattern}$", i.filename)]

    def _take(self, info: zipfile.ZipInfo, limit: int) -> None:
        self.left -= info.file_size
        if info.file_size > limit or self.left < 0:
            raise BadArchive("Файл внутри архива слишком большой")

    def raw(self, pattern: str) -> Iterator[bytes]:
        for info in self._find(pattern):
            self._take(info, MAX_JSON)
            yield self.zip.read(info)

    def rows(self, pattern: str) -> Iterator[dict[str, Any]]:
        for content in self.raw(pattern):
            body = json.loads(content)
            yield from (r for r in (body if isinstance(body, list) else [body]) if isinstance(r, dict))

    def fits(self) -> Iterator[bytes]:
        """Файлы часов. Они лежат в отдельных ZIP внутри архива."""
        for info in self._find(r"UploadedFiles[^/]*\.zip"):
            self._take(info, MAX_ARCHIVE)
            with tempfile.TemporaryFile(dir=self.work) as copy:
                with self.zip.open(info) as source:
                    shutil.copyfileobj(source, copy)
                with zipfile.ZipFile(copy) as inner:
                    for item in inner.infolist():
                        if item.filename.lower().endswith(".fit"):
                            self._take(item, MAX_FIT)
                            yield inner.read(item)


class Loader:
    def __init__(self, db: Database, user_id: str, path: Path):
        self.db, self.user_id, self.reader = db, user_id, Reader(path)
        self.series: dict[str, Series] = defaultdict(Series)
        self.nights: list[Night] = []
        self.added: dict[str, list[str]] = defaultdict(list)
        self.broken = 0
        user = db.user(user_id)
        if user is None:
            raise BadArchive("Аккаунта больше нет")
        self.last = str(today(user) - timedelta(days=FRESH_DAYS)) if user["garmin_key"] else str(date.max)

    def run(self) -> dict[str, Any]:
        with self.reader.zip:
            days = {r["calendarDate"]: r for r in self.reader.rows(r"UDSFile_[^/]*\.json") if r.get("calendarDate")}
            for content in self.reader.fits():
                try:
                    self._read_fit(content)
                except BadFit:
                    self.broken += 1
            self._put_series({d: r for d, r in sorted(days.items()) if d <= self.last})
            self._put_nights()
            self._put_days()
            self._put_snapshots()
            ids = {int(i) for body in self.reader.raw(r"summarizedActivities\.json")
                   for i in re.findall(rb'"activityId"\s*:\s*(\d+)', body)}  # fmt: skip
        known = {r["id"] for r in self.db.all("SELECT id FROM activities WHERE user_id = ?", self.user_id)}
        summaries = {r["day"] for r in self.db.all("SELECT day FROM garmin_daily WHERE user_id = ? "
                                                   "AND kind = 'summary'", self.user_id)}  # fmt: skip
        return {
            "archive_from": min(days, default=None), "archive_to": max(days, default=None),
            "added": {k: {"records": len(v), "from": min(v), "to": max(v)} for k, v in self.added.items() if v},
            "damaged_files": self.broken,
            # Сводки и тренировки приходят через API в другом виде, поэтому здесь только сверяем, всё ли пришло.
            "days_missing_in_summary": len(days.keys() - summaries),
            "activities_missing": len(ids - known), "activities_in_archive": len(ids),
        }  # fmt: skip

    # --- файлы часов ---

    def _read_fit(self, content: bytes) -> None:
        clock, start, levels = 0, None, []
        for kind, f in messages(content, WANTED):
            if kind == MONITORING:
                if 253 in f:
                    clock = int(f[253])
                elif 26 in f:  # короткое время: младшие 16 бит
                    clock += (int(f[26]) - clock) & 0xFFFF
                if clock and 0 < f.get(27, 0) < 255:
                    self.series["heart_rate"].add(clock, int(f[27]))
            elif kind == MONITORING_INFO:
                clock = int(f.get(253, clock))
            elif kind == STRESS and 1 in f:
                if abs(f.get(0, 0x7FFF)) <= 100:
                    self.series["stress"].add(int(f[1]), int(f[0]))
                if 0 <= f.get(3, -1) <= 100:
                    self.series["body_battery"].add(int(f[1]), int(f[3]))
            elif kind == RESPIRATION and 253 in f and 0 < f.get(0, 0) < 10_000:
                self.series["respiration"].add(int(f[253]), int(f[0]))
            elif kind == SLEEP_LEVEL and 253 in f and 0 in f:
                levels.append((int(f[253]), int(f[0])))
            elif kind == EVENT and f.get(0) == SLEEP_EVENT and f.get(1) == 0 and 253 in f:
                start = int(f[253])
        if start and levels:
            levels.sort()
            self.nights.append((start, levels[-1][0], levels))

    # --- запись ---

    def _fill(self, kind: str, day: str, payload: dict[str, Any], main: str) -> None:
        """Дописать ряд, если его ещё нет. Поля, полученные через API, важнее."""
        with self.db.transaction():
            row = self.db.one("SELECT payload FROM garmin_detail WHERE user_id = ? AND kind = ? AND key = ?",
                              self.user_id, kind, day)  # fmt: skip
            old = unpack(row["payload"]) if row and row["payload"] else {}
            if not isinstance(old, dict) or old.get(main):
                return
            kept = {k: v for k, v in old.items() if v not in (None, [], {})}
            self.db.put_detail(self.user_id, kind, day, day, {**payload, **kept})
        self.added[kind].append(day)

    def _put_series(self, days: dict[str, dict[str, Any]]) -> None:
        windows = [
            (day, _seconds(r["wellnessStartTimeGmt"]), _seconds(r["wellnessEndTimeGmt"]))
            for day, r in days.items()
            if r.get("wellnessStartTimeGmt") and r.get("wellnessEndTimeGmt")
        ]
        for day, found in self.series["heart_rate"].days(windows):
            row = days[day]
            self._fill("heart_rate", day, {
                "calendarDate": day, "startTimestampGMT": row["wellnessStartTimeGmt"],
                "endTimestampGMT": row["wellnessEndTimeGmt"], "startTimestampLocal": row.get("wellnessStartTimeLocal"),
                "endTimestampLocal": row.get("wellnessEndTimeLocal"), "maxHeartRate": row.get("maxHeartRate"),
                "minHeartRate": row.get("minHeartRate"), "restingHeartRate": row.get("restingHeartRate"),
                "heartRateValueDescriptors": [{"key": "timestamp", "index": 0}, {"key": "heartrate", "index": 1}],
                "heartRateValues": [[t, v] for t, v in found.items()],
            }, "heartRateValues")  # fmt: skip
        for day, found in self.series["body_battery"].days(windows):
            total = days[day].get("bodyBattery") or {}
            self._fill("body_battery_detail", day, {
                "date": day, "charged": total.get("chargedValue"), "drained": total.get("drainedValue"),
                "bodyBatteryValuesArray": [[t, v] for t, v in found.items()],
            }, "bodyBatteryValuesArray")  # fmt: skip
        for day, found in self.series["stress"].days(windows):
            values = [[t, v] for t, v in found.items()]
            self._fill("stress_detail", day, {"calendarDate": day, "stressValuesArray": values}, "stressValuesArray")
        for day, found in self.series["respiration"].days(windows):
            values = [[t, v / 100] for t, v in found.items()]
            self._fill("respiration", day, {"calendarDate": day, "respirationValuesArray": values},
                       "respirationValuesArray")  # fmt: skip

    def _put_nights(self) -> None:
        """Фазы сна. Файл часов относим к той ночи из архива, с которой он больше всего совпадает по времени."""
        self.nights.sort(key=lambda n: n[0])
        for row in self.reader.rows(r"sleepData\.json"):
            day = row.get("calendarDate")
            if (
                not day
                or day > self.last
                or not row.get("sleepStartTimestampGMT")
                or not row.get("sleepEndTimestampGMT")
            ):
                continue
            start, end = _seconds(row["sleepStartTimestampGMT"]), _seconds(row["sleepEndTimestampGMT"])
            overlap, night = max(((min(end, n[1]) - max(start, n[0]), n) for n in self.nights),
                                 key=lambda pair: pair[0], default=(0, None))  # fmt: skip
            if night is None or overlap <= 0:
                continue
            levels, since = [], night[0]
            for until, stage in night[2]:  # время в файле — конец фазы
                if stage in STAGES and until > since:
                    levels.append({"startGMT": _stamp(since), "endGMT": _stamp(until), "activityLevel": STAGES[stage]})
                since = max(since, until)
            if levels:
                self._fill("sleep_detail", day, {"dailySleepDTO": row, "sleepLevels": levels}, "sleepLevels")

    def _put_days(self) -> None:
        """То, чего нет в API: калории из MyFitnessPal и каждая запись о воде."""
        for row in self.reader.rows(r"nutritionLogs\.json"):
            food = row.get("mfpCalorie") or {}
            if row.get("calendarDate") and food.get("calorie"):
                eaten = {"source": "MyFitnessPal", "kcal": food["calorie"], "goal_kcal": food.get("calorieGoal")}
                self._put_day("nutrition_daily", row["calendarDate"], eaten)
        water, seen = defaultdict(list), set()
        for row in self.reader.rows(r"HydrationLogFile_[^/]*\.json"):
            # День на стыке двух файлов Garmin кладёт в оба, записи узнаём по их номеру.
            number = json.dumps(row.get("uuid"))
            if row.get("calendarDate") and (number == "null" or number not in seen):
                seen.add(number)
                fields = ("timestampLocal", "valueInML", "hydrationSource", "estimatedSweatLossInML", "activityId")
                water[row["calendarDate"]].append({k: row[k] for k in fields if row.get(k) is not None})
        for day, records in water.items():
            self._put_day("hydration_log", day, sorted(records, key=lambda r: r.get("timestampLocal", "")))

    def _put_day(self, kind: str, day: str, payload: Any) -> None:
        # Других источников у этих разделов нет, поэтому более новый архив заменяет прежний.
        self.db.put_daily(self.user_id, kind, day, payload)
        self.added[kind].append(day)

    def _put_snapshots(self) -> None:
        for kind, pattern in (("personal_records", r"personalRecord\.json"), ("gear", r"gear\.json")):
            if rows := list(self.reader.rows(pattern)):
                self._put_day(kind, date.today().isoformat(), rows[0] if len(rows) == 1 else rows)


class Archives:
    """Загрузка в фоне: одна на человека."""

    def __init__(self, db: Database, data_dir: Path):
        self.db, self.dir = db, data_dir / "archives"
        shutil.rmtree(self.dir, ignore_errors=True)  # остатки загрузок, прерванных перезапуском
        self.busy: set[str] = set()
        self.tasks: set[asyncio.Task[None]] = set()

    def path(self, user_id: str) -> Path:
        self.dir.mkdir(parents=True, exist_ok=True)
        return self.dir / f"{user_id}.zip"

    def room_for(self, size: int) -> bool:
        """Рядом с архивом временно лежит распакованная копия его части."""
        self.dir.mkdir(parents=True, exist_ok=True)
        return shutil.disk_usage(self.dir).free > 2 * size + SPARE_DISK

    def start(self, user_id: str) -> None:
        """Разобрать принятый файл. Вызывающий уже отметил человека в busy."""
        task = asyncio.create_task(self._load(user_id))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def _load(self, user_id: str) -> None:
        try:
            started = time.monotonic()
            result = await asyncio.to_thread(self._work, user_id)
            result["seconds"] = round(time.monotonic() - started)
        except BadArchive as e:
            result = {"error": str(e)}
        except Exception:
            log.exception("Сбой загрузки архива, пользователь %s", user_id)
            result = {"error": "Архив не удалось разобрать. Уже загруженное сохранено, попробуйте ещё раз"}
        finally:
            self.path(user_id).unlink(missing_ok=True)
            self.busy.discard(user_id)
        if self.db.user(user_id):
            self.db.put_daily(user_id, "archive_import", datetime.now(UTC).date().isoformat(), result)

    def _work(self, user_id: str) -> dict[str, Any]:
        return Loader(self.db, user_id, self.path(user_id)).run()

    def status(self, user_id: str) -> dict[str, Any]:
        """Итог последней загрузки для чата и страницы."""
        if user_id in self.busy:
            return {"state": "loading"}
        row = self.db.one("SELECT day, payload FROM garmin_daily WHERE user_id = ? AND kind = 'archive_import' "
                          "ORDER BY day DESC LIMIT 1", user_id)  # fmt: skip
        if row is None:
            return {"state": "none"}
        result = json.loads(row["payload"])
        return {"state": "failed" if "error" in result else "done", "day": row["day"], **result}

"""Что сервер забирает из Garmin Personal API и как: все разделы, которые отвечают на GET.

Не забираем только /weight-service/weight/all: по отзывам разработчиков он всегда отвечает ошибкой 400,
а те же данные есть в /weight/range. Garmin не описывает пределы периодов полностью, поэтому окна взяты с запасом.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from typing import Any

Params = dict[str, Any]
Request = tuple[str, Params]


@dataclass(frozen=True)
class Range:
    """Раздел, который отдаёт сразу много дней."""

    request: Callable[[str, str], Request]
    window: int  # дней в одном запросе
    stop_after: int  # сколько пустых дней подряд считать концом истории
    field: str | None = None  # где в ответе лежит список
    manual: bool = False  # человек вводит сам, поэтому данные бывают и раньше первых часов
    deletable: bool = False  # исчезнувший в Garmin день удаляем и у себя
    many: bool = False  # записей за день может быть несколько


@dataclass(frozen=True)
class Item:
    """Раздел, который отдаёт один день или одну тренировку за запрос."""

    request: Callable[[str, str], Request]  # ключ (дата или номер тренировки) и сегодняшняя дата
    filled: Callable[[Any], bool] = bool  # есть ли в ответе данные, а не пустая заготовка


def _period(start: str, end: str) -> Params:
    return {"startDate": start, "endDate": end}


def _any(*fields: str) -> Callable[[Any], bool]:
    return lambda body: isinstance(body, dict) and any(body.get(f) for f in fields)


def _food(body: Any) -> bool:
    return isinstance(body, dict) and any(m.get("loggedFoods") for m in body.get("mealDetails") or [])


def _cycle_day(body: Any) -> bool:
    if not isinstance(body, dict):
        return False
    return any((body.get("dayLog") or {}).values()) or _any("startDate", "dayInCycle")(body.get("daySummary"))


RANGES = {
    "summary": Range(lambda a, b: ("/usersummary-service/v2/dailysummaries", _period(a, b)), 180, 720, "data"),
    "weight": Range(lambda a, b: (f"/weight-service/weight/range/{a}/{b}", {"includeAll": "true"}), 180, 1080,
                    "dailyWeightSummaries", manual=True, deletable=True),
    "sleep": Range(lambda a, b: ("/sleep-service/sleep/dailySleepSummariesByDate", _period(a, b)), 28, 364,
                   deletable=True),
    "hrv": Range(lambda a, b: (f"/hrv-service/hrv/daily/{a}/{b}", {}), 180, 720, "hrvSummaries", deletable=True),
    "body_battery": Range(lambda a, b: ("/wellness-service/wellness/bodyBattery/reports/daily", _period(a, b)),
                          28, 364),
    "stress": Range(lambda a, b: (f"/usersummary-service/stats/stress/daily/{a}/{b}", {}), 28, 364),
    "steps": Range(lambda a, b: (f"/usersummary-service/stats/steps/daily/{a}/{b}", {}), 28, 364),
    "hydration": Range(lambda a, b: (f"/usersummary-service/stats/hydration/daily/{a}/{b}", {}), 28, 364, manual=True),
    "wellness_activity": Range(lambda a, b: (f"/wellnessactivity-service/activity/summary/range/{a}/{b}", {}),
                               180, 720, deletable=True, many=True),
    "weight_goal": Range(lambda a, b: (f"/goal-service/goal/user/effective/weightgoal/{a}/{b}", {}), 180, 720,
                         manual=True),
    # Раздела нет в описании API, но его вызывает клиент самого Garmin.
    "vo2max": Range(lambda a, b: (f"/metrics-service/metrics/maxmet/daily/{a}/{b}", {}), 28, 364),
}  # fmt: skip

# Дни, за которые есть сводка, сон или HRV: список дней уже известен из RANGES.
DAY_ITEMS = {
    "sleep_detail": Item(lambda d, _: ("/sleep-service/sleep/dailySleep", {"date": d})),
    "heart_rate": Item(lambda d, _: ("/wellness-service/wellness/dailyHeartRate", {"date": d}),
                       _any("heartRateValues")),
    "hrv_detail": Item(lambda d, _: (f"/hrv-service/hrv/{d}", {}), _any("hrvSummary", "hrvReadings")),
    "spo2": Item(lambda d, _: (f"/wellness-service/wellness/daily/spo2acclimation/{d}", {}),
                 _any("averageSpO2", "lowestSpO2", "latestSpO2", "avgSleepSpO2", "spO2HourlyAverages")),
    "menstrual_summary": Item(lambda d, _: (f"/periodichealth-service/menstrualcycle/summary/{d}", {}),
                              _any("startDate", "dayInCycle")),
    # Дневная сводка в прежнем формате Garmin. Почти повторяет summary, поэтому забираем в последнюю очередь.
    "day_summary": Item(lambda d, _: ("/usersummary-service/usersummary/daily", {"calendarDate": d})),
}  # fmt: skip

# Дни, о которых заранее неизвестно, есть ли там данные: идём назад, пока не кончатся.
# Второе число — шаг в днях, третье — сколько пустых ответов подряд считать концом.
PROBED = {
    "food_log": (Item(lambda d, _: (f"/nutrition-service/food/logs/{d}", {}), _food), 1, 60),
    "menstrual_day": (Item(lambda d, today: (f"/periodichealth-service/menstrualcycle/dayview/{d}",
                                             {"todayDate": today}), _cycle_day), 1, 60),
    "fitness_age": (Item(lambda d, _: (f"/fitnessage-service/fitnessage/v2/{d}", {}), _any("fitnessAge")), 7, 10),
}  # fmt: skip

ACTIVITY_ITEMS = {
    "activity_detail": Item(lambda i, _: (f"/activity-service/activity/{i}", {})),
    "activity_workouts": Item(lambda i, _: (f"/activity-service/activity/{i}/workouts", {})),
}

# Настройки без даты: храним каждое изменившееся значение.
SNAPSHOTS = {
    "profile_settings": "/userprofile-service/userprofile/settings",
    "heart_rate_zones": "/biometric-service/heartRateZones/v2",
    "activity_types": "/activity-service/activity/activityTypes/simple",
}

ITEMS = {**DAY_ITEMS, **{k: v[0] for k, v in PROBED.items()}, **ACTIVITY_ITEMS}
# Есть только в полном архиве Garmin, API этого не отдаёт (см. archive.py).
# В body_battery из API лишь несколько точек за день, поэтому частый ряд из архива лежит отдельно.
ARCHIVE_SERIES = {"stress_detail", "respiration", "body_battery_detail"}
ARCHIVE_DAYS = {"nutrition_daily", "hydration_log"}
ARCHIVE_SNAPSHOTS = {"personal_records", "gear"}
# Объёмные ряды лежат сжатыми отдельно от дневных сводок.
DETAILED = {"body_battery", *ITEMS, *ARCHIVE_SERIES}
# Ряды за день Garmin со временем убирает и отдаёт вместо них пустую заготовку, поэтому наша копия важнее ответа.
PURGED = {"heart_rate", "hrv_detail", "spo2", "sleep_detail", "body_battery"}
DATE_FIELDS = ("calendarDate", "summaryDate", "date", "startTimestampLocal", "startDate", "effectiveDate")


def day_of(row: Any) -> str | None:
    """Дата записи. Garmin пишет её строкой, списком [год, месяц, день] или прячет на уровень глубже."""
    if not isinstance(row, dict):
        return None
    for name in DATE_FIELDS:
        value = row.get(name)
        try:
            if isinstance(value, str):
                return date.fromisoformat(value[:10]).isoformat()
            if isinstance(value, list) and len(value) >= 3:
                return date(*value[:3]).isoformat()
        except (ValueError, TypeError):
            continue
    return next((d for v in row.values() if isinstance(v, dict) and (d := day_of(v))), None)


def by_day(kind: str, body: Any) -> dict[str, Any]:
    """Разложить ответ за период по дням."""
    spec = RANGES[kind]
    rows = body.get(spec.field) if spec.field and isinstance(body, dict) else body
    if isinstance(rows, dict):
        rows = next((v for v in rows.values() if isinstance(v, list)), [rows])
    out: dict[str, Any] = {}
    for row in rows or []:
        day = day_of(row)
        # Без измерений сна Garmin отдаёт пустую заготовку дня.
        if day is None or (kind == "sleep" and not row.get("sleepTimeSeconds")):
            continue
        if spec.many:
            out.setdefault(day, []).append(row)
        else:
            out[day] = row
    return out


def poorer(new: Any, old: Any) -> bool:
    """В новом ответе пусто там, где в сохранённом были данные."""
    if not new or not isinstance(old, dict) or not isinstance(new, dict):
        return bool(old) and not new
    return any(v and not new.get(k) for k, v in old.items() if isinstance(v, (list, dict)))

"""Готовые итоги за любой период: чат получает числа и ничего не складывает сам."""

import json
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date, timedelta
from statistics import mean
from typing import Any

from . import balance, micronutrients, nutrition
from .db import Database
from .sync import WORN

SECTIONS = ("activities", "calories", "food", "nutrients", "supplements", "steps", "sleep", "heart", "water",
            "weight", "fitness")  # fmt: skip
CHILD_SECTIONS = ("food", "nutrients")  # что о ребёнке видит родитель
# Эти числа за сегодня ещё растут или меняются, поэтому берём только законченные дни.
FINISHED_ONLY = ("calories", "food", "nutrients", "steps", "heart", "water")
MAX_CHARS = 90_000  # больше чат может не принять
TREND_DAYS = 14  # за меньший срок колебания воды в теле заметнее изменения веса
STREAMS = {"activities": ("activities",), "calories": ("summary",), "steps": ("summary",), "sleep": ("sleep",),
           "heart": ("summary", "hrv"), "water": ("hydration",), "weight": ("weight",),
           "fitness": ("vo2max", "fitness_age")}  # fmt: skip

Series = list[tuple[str, float]]  # день и значение


class TooLong(ValueError):
    pass


# --- Показатели по дням ---


@dataclass(frozen=True)
class Metric:
    kind: str
    path: str
    how: str  # sum — складываем, mean — усредняем, trend — ещё и показываем начало и конец
    scale: float = 1
    clock: bool = False  # секунды показываем как часы:минуты
    zero: bool = False  # ноль — это настоящее значение, а не «нет данных»
    gate: str | None = None  # без этого поля день не записан, и его нули ничего не значат


_STEPS = "$.movement.steps.value"
METRICS: dict[str, dict[str, Metric]] = {
    "steps": {
        "steps": Metric("summary", _STEPS, "sum"),
        "distance_km": Metric("summary", "$.movement.steps.distanceInMeters", "sum", 0.001),
        "floors": Metric("summary", "$.movement.floorsAscended.value", "sum", zero=True, gate=_STEPS),
        "moderate_minutes": Metric("summary", "$.intensityMinutes.moderate", "sum", zero=True, gate=_STEPS),
        "vigorous_minutes": Metric("summary", "$.intensityMinutes.vigorous", "sum", zero=True, gate=_STEPS),
    },
    "sleep": {
        "sleep": Metric("sleep", "$.sleepTimeSeconds", "mean", clock=True),
        "deep": Metric("sleep", "$.deepSleepSeconds", "mean", clock=True),
        "light": Metric("sleep", "$.lightSleepSeconds", "mean", clock=True),
        "rem": Metric("sleep", "$.remSleepSeconds", "mean", clock=True),
        "awake": Metric("sleep", "$.awakeSleepSeconds", "mean", clock=True, zero=True, gate="$.sleepTimeSeconds"),
        "score": Metric("sleep", "$.sleepScores.overall.value", "mean"),
    },
    "heart": {
        "resting_hr": Metric("summary", "$.heartRate.restingValue", "mean"),
        "hrv_night_ms": Metric("hrv", "$.lastNightAvg", "mean"),
        "stress": Metric("summary", "$.stress.avgLevel", "mean"),
        "body_battery_max": Metric("summary", "$.bodyBattery.maxValue", "mean"),
        "body_battery_charged": Metric("summary", "$.bodyBattery.chargedValue", "mean"),
    },
    "water": {"water_ml": Metric("hydration", "$.valueInML", "sum")},
    "fitness": {
        "vo2max": Metric("vo2max", "$.generic.vo2MaxPreciseValue", "trend"),
        "vo2max_cycling": Metric("vo2max", "$.cycling.vo2MaxPreciseValue", "trend"),
    },
}


def _series(db: Database, user_id: str, metric: Metric, start: str, end: str) -> Series:
    rows = db.all(
        "SELECT day, payload ->> ? AS value, payload ->> ? AS gate FROM garmin_daily "
        "WHERE user_id = ? AND kind = ? AND day BETWEEN ? AND ? ORDER BY day",
        metric.path, metric.gate or metric.path, user_id, metric.kind, start, end,
    )  # fmt: skip
    # Отрицательный стресс и нулевой пульс у Garmin означают «не измерено».
    return [
        (r["day"], r["value"] * metric.scale)
        for r in rows
        if isinstance(r["value"], int | float) and (r["value"] > 0 or (metric.zero and r["value"] == 0 and r["gate"]))
    ]


def _clock(seconds: float, with_seconds: bool = False) -> str:
    if with_seconds:
        whole = round(seconds)
        return f"{whole // 3600}:{whole // 60 % 60:02}:{whole % 60:02}"
    minutes = round(seconds / 60)
    return f"{minutes // 60}:{minutes % 60:02}"


def _stat(series: Series, how: str, clock: bool = False) -> dict[str, Any]:
    values = [v for _, v in series]

    def show(value: float) -> Any:
        return _clock(value) if clock else round(value, 1)

    out: dict[str, Any] = {"days": len(values)}
    if how == "sum":
        out |= {"total": show(sum(values)), "average_per_day": show(mean(values)), "max": show(max(values))}
    else:
        out |= {"average": show(mean(values)), "min": show(min(values)), "max": show(max(values))}
    if how == "trend":
        out |= {"first": show(values[0]), "last": show(values[-1])}
    return out


# --- Разделы. Каждый загружает данные один раз и умеет посчитать итог для любой части дней. ---


@dataclass
class Section:
    days: list[str]  # дни, за которые есть данные
    total: Callable[[Callable[[str], bool], bool], dict[str, Any]]  # отбор дней и нужен ли подробный итог


def _measured(db: Database, user: dict[str, Any], name: str, start: str, end: str) -> Section:
    found = {key: (m, _series(db, user["id"], m, start, end)) for key, m in METRICS[name].items()}
    if name == "fitness":
        ages = db.detail(user["id"], "fitness_age", start, end)
        found["fitness_age"] = (Metric("fitness_age", "", "trend"),
                                [(d, p["fitnessAge"]) for d, p in ages.items() if p.get("fitnessAge")])  # fmt: skip

    def total(chosen: Callable[[str], bool], full: bool) -> dict[str, Any]:
        out = {}
        for key, (metric, series) in found.items():
            if part := [x for x in series if chosen(x[0])]:
                out[key] = _stat(part, metric.how, metric.clock)
        return out

    return Section([d for _, series in found.values() for d, _ in series], total)


def _weight(db: Database, user: dict[str, Any], start: str, end: str) -> Section:
    kilos = balance.weights(db, user["id"], start, end)

    def total(chosen: Callable[[str], bool], full: bool) -> dict[str, Any]:
        part = {d: kg for d, kg in kilos.items() if chosen(d)}
        if not part:
            return {}
        values = list(part.values())
        out = {"days": len(part), "first": values[0], "last": values[-1], "change": round(values[-1] - values[0], 2),
               "average": round(mean(values), 2), "min": min(values), "max": max(values)}  # fmt: skip
        points = [(float(date.fromisoformat(d).toordinal()), kg) for d, kg in part.items()]
        if points[-1][0] - points[0][0] >= TREND_DAYS:
            out["trend_per_week"] = round(balance.slope(points) * 7, 2)
        return {"weight_kg": out}

    return Section(list(kilos), total)


def _sum_activities(rows: list[dict[str, Any]]) -> dict[str, Any]:
    distance = sum(r["distance"] or 0 for r in rows)
    moving = [r for r in rows if r["moving"]]
    paced = [r for r in moving if r["distance"]]
    pulse = [r for r in rows if r["hr"] and r["duration"]]
    out: dict[str, Any] = {"count": len(rows)}
    if distance:
        out["distance_km"] = round(distance / 1000, 2)
    out["duration"] = _clock(sum(r["duration"] or 0 for r in rows), True)
    if moving:
        out["moving"] = _clock(sum(r["moving"] for r in moving), True)
        if len(moving) < len(rows):
            out["moving_unknown_count"] = len(rows) - len(moving)
    if any(r["climb"] is not None for r in rows):
        out["elevation_gain_m"] = round(sum(r["climb"] or 0 for r in rows))
    out["calories"] = round(sum(r["calories"] or 0 for r in rows))
    if paced and (metres := sum(r["distance"] for r in paced)) >= 100:
        seconds = round(sum(r["moving"] for r in paced) / metres * 1000)
        out["moving_pace_min_per_km"] = f"{seconds // 60}:{seconds % 60:02}"
    if pulse:
        out["average_hr"] = round(sum(r["hr"] * r["duration"] for r in pulse) / sum(r["duration"] for r in pulse))
    return out


def _parents(db: Database, user_id: str) -> dict[str, str]:
    """К какому виду спорта Garmin относит тип тренировки: treadmill_running — это running."""
    row = db.one("SELECT payload FROM garmin_daily WHERE user_id = ? AND kind = 'activity_types' "
                 "ORDER BY day DESC LIMIT 1", user_id)  # fmt: skip
    types = json.loads(row["payload"]) if row else []
    if not isinstance(types, list):
        return {}
    return {t["key"]: t["parent"] for t in types if isinstance(t, dict) and t.get("key") and t.get("parent")}


def _activities(db: Database, user: dict[str, Any], start: str, end: str) -> Section:
    rows = db.all(
        "SELECT day, COALESCE(payload ->> '$.activityType.typeKey', 'unknown') AS type, "
        "payload ->> '$.distance' AS distance, payload ->> '$.duration' AS duration, "
        "payload ->> '$.movingDuration' AS moving, payload ->> '$.elevationGain' AS climb, "
        "payload ->> '$.calories' AS calories, payload ->> '$.averageHR' AS hr "
        "FROM activities WHERE user_id = ? AND day BETWEEN ? AND ? ORDER BY day",
        user["id"], start, end,
    )  # fmt: skip
    parents = _parents(db, user["id"])

    def total(chosen: Callable[[str], bool], full: bool) -> dict[str, Any]:
        part = [r for r in rows if chosen(r["day"])]
        if not part:
            return {}
        sports: dict[str, dict[str, list[dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))
        for r in part:
            sports[parents.get(r["type"], r["type"])][r["type"]].append(r)
        by_sport = {}
        for sport, types in sports.items():
            by_sport[sport] = _sum_activities([r for found in types.values() for r in found])
            if set(types) != {sport}:
                by_sport[sport]["types"] = {t: _sum_activities(found) for t, found in types.items()}
        everything = {k: v for k, v in _sum_activities(part).items() if k in ("count", "duration", "calories")}
        return {"all": everything, "by_sport": by_sport}

    return Section([r["day"] for r in rows], total)


def _food_days(db: Database, user_id: str, start: str, end: str) -> dict[str, dict[str, float]]:
    fields = ", ".join(f"SUM({f}) AS {f}" for f in nutrition.MACROS)
    rows = db.all(f"SELECT day, COUNT(*) AS meals, {fields} FROM meals WHERE user_id = ? AND day BETWEEN ? AND ? "
                  "GROUP BY day ORDER BY day", user_id, start, end)  # fmt: skip
    return {r.pop("day"): r for r in rows}


def _food(db: Database, user: dict[str, Any], start: str, end: str) -> Section:
    days = _food_days(db, user["id"], start, end)

    def total(chosen: Callable[[str], bool], full: bool) -> dict[str, Any]:
        part = [v for d, v in days.items() if chosen(d)]
        if not part:
            return {}
        out: dict[str, Any] = {"days_logged": len(part), "meals": sum(v["meals"] for v in part)}
        for field in nutrition.MACROS:
            amount = sum(v[field] for v in part)
            if amount or field != "alcohol_g":
                out[field] = {"total": round(amount, 1), "average_per_day": round(amount / len(part), 1)}
        return out

    return Section(list(days), total)


def _calories(db: Database, user: dict[str, Any], start: str, end: str) -> Section:
    """Расход и баланс за те же законченные дни и по тем же правилам, что в day_balance."""
    food = _food_days(db, user["id"], start, end)
    worn = db.one(f"SELECT MIN(day) AS day FROM garmin_daily b WHERE user_id = ? AND kind = 'summary' AND {WORN}",
                  user["id"])["day"]  # fmt: skip
    # Раньше первого дня с часами Garmin отдаёт пассивный расход, который ничего не измеряет.
    since = max(start, worn or str(date.max))
    watch = {r["day"]: r for r in db.all(
        "SELECT day, payload ->> '$.calories.burnedActive' AS burnedActive, "
        "payload ->> '$.calories.burnedResting' AS burnedResting FROM garmin_daily "
        "WHERE user_id = ? AND kind = 'summary' AND day BETWEEN ? AND ?", user["id"], since, end)
    }  # fmt: skip
    targets = db.all("SELECT * FROM targets WHERE user_id = ? ORDER BY from_day", user["id"])
    first = min([*food, *watch, *(max(start, t["from_day"]) for t in targets)], default=None)
    spent: dict[str, dict[str, Any]] = {}
    day, current = date.fromisoformat(first or end), balance.DEFAULT_TARGET
    while first and day <= date.fromisoformat(end):
        key = str(day)
        while targets and targets[0]["from_day"] <= key:
            current = targets.pop(0)
        calories = watch.get(key, {})
        burned = balance.burned_from(calories, calories.get("burnedResting"), "reported", current)
        if burned["source"]:
            spent[key] = burned
        day += timedelta(days=1)

    def amount(values: list[float]) -> dict[str, Any]:
        return {"total": round(sum(values)), "average_per_day": round(mean(values))}

    def total(chosen: Callable[[str], bool], full: bool) -> dict[str, Any]:
        part = {d: b for d, b in spent.items() if chosen(d)}
        if not part:
            return {}
        out: dict[str, Any] = {
            "spent_kcal": {"days": len(part), **amount([b["total_kcal_used"] for b in part.values()])}
        }
        if watched := [b for b in part.values() if b["source"] == "garmin"]:
            active, resting = [b["active_kcal_garmin"] or 0 for b in watched], [b["resting_kcal"] for b in watched]
            out["garmin_kcal"] = {"days": len(watched), "active": amount(active), "resting": amount(resting)}
        if both := [d for d in part if d in food]:
            # Дни без записей о еде в баланс не входят: «не записано» не значит «не ел».
            eaten, used = [food[d]["kcal"] for d in both], [part[d]["total_kcal_used"] for d in both]
            result = amount([round(round(e, 1) - s) for e, s in zip(eaten, used, strict=True)])
            out["balance_kcal"] = {"days": len(both), **result, "kind": "deficit" if result["total"] < 0 else "surplus",
                                   "eaten_average": round(mean(eaten)), "spent_average": round(mean(used))}  # fmt: skip
        return out

    return Section(list(spent), total)


def _nutrients(db: Database, user: dict[str, Any], start: str, end: str) -> Section:
    days = sorted({r["day"] for table in ("meals", "supplement_intakes") for r in db.all(
        f"SELECT DISTINCT day FROM {table} WHERE user_id = ? AND day BETWEEN ? AND ?", user["id"], start, end)
    })  # fmt: skip

    def total(chosen: Callable[[str], bool], full: bool) -> dict[str, Any]:
        part = [d for d in days if chosen(d)]
        if not part:
            return {}
        found = micronutrients.report(db, user, date.fromisoformat(part[0]), date.fromisoformat(part[-1]))
        if full:
            return {k: found[k] for k in ("days_counted", "summary", "per_day", "problem") if k in found}
        return {"days_counted": found["days_counted"], "per_day": {k: v["total"] for k, v in found["per_day"].items()}}

    return Section(days, total)


def _supplements(db: Database, user: dict[str, Any], start: str, end: str) -> Section:
    taken = micronutrients.intakes(db, user["id"], start, end)

    def total(chosen: Callable[[str], bool], full: bool) -> dict[str, Any]:
        found: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for intake in taken:
            if chosen(intake["day"]):
                found[intake["supplement_id"]].append(intake)
        return {"taken": [
            {"name": rows[0]["name"], "unit": rows[0]["unit"], "amount": round(sum(r["amount"] for r in rows), 2),
             "days": len({r["day"] for r in rows})} for rows in found.values()
        ]} if found else {}  # fmt: skip

    return Section([i["day"] for i in taken], total)


LOADERS = {"activities": _activities, "calories": _calories, "food": _food, "nutrients": _nutrients,
           "supplements": _supplements, "weight": _weight}  # fmt: skip


# --- Итог ---


def _bucket(day: str, group_by: str) -> str:
    if group_by == "week":
        moment = date.fromisoformat(day)
        return str(moment - timedelta(days=moment.weekday()))
    return day[:4] if group_by == "year" else day[:7]


def _unfinished(db: Database, user: dict[str, Any], names: Iterable[str]) -> list[str]:
    """Разделы, прошлое которых ещё загружается из Garmin."""
    loading = {r["stream"] for r in db.all("SELECT stream FROM history WHERE user_id = ? AND done = 0 AND pass = 0",
                                          user["id"])}  # fmt: skip
    return [n for n in names if loading & set(STREAMS.get(n, ()))] if user["garmin_key"] else []


def totals(
    db: Database, user: dict[str, Any], names: Iterable[str], start: date | None, end: date, group_by: str | None
) -> dict[str, Any]:
    now = balance.today(user)
    names, last = list(dict.fromkeys(names)), str(min(end, now))
    finished = str(min(end, now - timedelta(days=1)))
    loaded: dict[str, Section] = {}
    for name in names:
        bounds = (str(start or date.min), finished if name in FINISHED_ONLY else last)
        loaded[name] = LOADERS[name](db, user, *bounds) if name in LOADERS else _measured(db, user, name, *bounds)
    known = [d for section in loaded.values() for d in section.days]
    out: dict[str, Any] = {"from": str(start) if start else min(known, default=None), "to": last, "totals": {}}
    for name, section in loaded.items():
        out["totals"][name] = (
            {"data_from": min(section.days), "data_to": max(section.days), **section.total(lambda _: True, True)}
            if section.days
            else {"problem": "За этот период данных нет"}
        )
    if last == str(now) and (skipped := [n for n in names if n in FINISHED_ONLY]):
        out["today_not_included"] = skipped
    if loading := _unfinished(db, user, names):
        out["problem"] = f"История из Garmin ещё загружается, итоги неполные: {', '.join(loading)}"
    if group_by:
        out["group_by"], out["groups"] = group_by, []
        for key in sorted({_bucket(d, group_by) for d in known}):
            parts = {name: section.total(lambda d, key=key: _bucket(d, group_by) == key, False)
                     for name, section in loaded.items()}  # fmt: skip
            out["groups"].append({group_by: key, **{n: p for n, p in parts.items() if p}})
        if len(json.dumps(out, ensure_ascii=False)) > MAX_CHARS:
            raise TooLong("Разбивка не помещается в один ответ. Возьми group_by покрупнее или меньше разделов "
                          "за раз: сам период сокращать не нужно")  # fmt: skip
    return out

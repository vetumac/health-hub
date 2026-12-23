"""Баланс калорий и остаток на день. Только формулы, без обращений к сети."""

from datetime import date, datetime, timedelta
from statistics import mean, median
from typing import Any
from zoneinfo import ZoneInfo

from . import nutrition
from .db import Database

DEFAULT_TARGET = {"kcal_delta": 0.0, "protein_g": None, "fat_g": None, "carbs_g": None, "active_factor": 0.8}
KCAL_PER_KG = 7700


def today(user: dict[str, Any]) -> date:
    return datetime.now(ZoneInfo(user["timezone"])).date()


def target_for(db: Database, user_id: str, day: str) -> dict[str, Any]:
    """Цели, действовавшие в этот день: смена цели не переписывает прошлое."""
    row = db.one(
        "SELECT * FROM targets WHERE user_id = ? AND from_day <= ? ORDER BY from_day DESC LIMIT 1",
        user_id,
        day,
    )
    if row is None:
        return {**DEFAULT_TARGET, "is_set": False}
    return {**{k: row[k] for k in DEFAULT_TARGET}, "is_set": True}


def _calories(summary: dict[str, Any] | None) -> dict[str, Any]:
    return (summary or {}).get("calories") or {}


def full_day_resting(db: Database, user_id: str, day: date, reported: float | None) -> tuple[float | None, str]:
    """Пассивный расход за полные сутки для ещё не закончившегося дня."""
    past = db.daily(user_id, "summary", str(day - timedelta(days=14)), str(day - timedelta(days=1)))
    values = [v for s in past.values() if (v := _calories(s).get("burnedResting"))][-7:]
    if values:
        # Garmin может отдавать пассивные калории нарастающим итогом, поэтому берём прошлые полные дни.
        return max(median(values), reported or 0), "median_of_previous_days"
    return reported, "reported_so_far"


def day_balance(db: Database, user: dict[str, Any], day: date) -> dict[str, Any]:
    iso, now = day.isoformat(), today(user)
    target = target_for(db, user["id"], iso)
    meals = nutrition.between(db, user["id"], iso, iso)
    eaten = nutrition.totals(meals)
    burned = _calories(db.daily(user["id"], "summary", iso, iso).get(iso))
    active, resting = burned.get("burnedActive"), burned.get("burnedResting")
    in_progress = day >= now
    basis = "reported"
    if in_progress:
        resting, basis = full_day_resting(db, user["id"], day, resting)

    out: dict[str, Any] = {
        "day": iso,
        "status": "in_progress" if in_progress else "finished",
        "eaten": eaten,
        "burned": {
            "resting_kcal": resting,
            "resting_basis": basis,
            "active_kcal_garmin": active,
            "active_factor": target["active_factor"],
        },
        "target": target,
        "meals": [{k: m[k] for k in ("id", "eaten_at", "name", *nutrition.MACROS, "confidence")} for m in meals],
        "nutrients": nutrition.nutrient_totals(meals),
    }
    if resting is None:
        out["problem"] = "Нет данных Garmin о расходе за этот день, баланс посчитать нельзя."
        return out

    spent = resting + (active or 0) * target["active_factor"]
    allowance = spent + target["kcal_delta"]
    out["burned"]["total_kcal_used"] = round(spent)
    out["allowance_kcal"] = round(allowance)
    if in_progress:
        out["remaining"] = {
            "kcal": round(allowance - eaten["kcal"]),
            **_remaining_macros(target, eaten, allowance),
        }
    else:
        balance = round(eaten["kcal"] - spent)
        out["balance_kcal"] = balance
        out["balance_kind"] = "deficit" if balance < 0 else "surplus"
        if not meals:
            out["problem"] = "За этот день не записана еда, баланс не отражает реальность."
    return out


def _remaining_macros(target: dict[str, Any], eaten: dict[str, float], allowance: float) -> dict[str, float | None]:
    protein, fat, carbs = target["protein_g"], target["fat_g"], target["carbs_g"]
    if carbs is None and protein is not None and fat is not None:
        carbs = max(0, (allowance - protein * 4 - fat * 9) / 4)  # углеводы забирают остаток калорий
    goals = {"protein_g": protein, "fat_g": fat, "carbs_g": carbs}
    return {k: None if goal is None else round(goal - eaten[k], 1) for k, goal in goals.items()}


def weights(db: Database, user_id: str, start: str, end: str) -> dict[str, float]:
    """Последнее взвешивание каждого дня в килограммах."""
    out = {}
    for day, payload in db.daily(user_id, "weight", start, end).items():
        value = (payload.get("latestWeight") or {}).get("weight") or payload.get("maxWeight")
        if value:
            # Спецификация обещает килограммы, а на практике приходят граммы. Различить их легко.
            out[day] = round(value / 1000 if value > 1000 else value, 2)
    return out


def slope(points: list[tuple[float, float]]) -> float:
    mx, my = mean(p[0] for p in points), mean(p[1] for p in points)
    spread = sum((x - mx) ** 2 for x, _ in points)
    return sum((x - mx) * (y - my) for x, y in points) / spread if spread else 0.0


def period(db: Database, user: dict[str, Any], start: date, end: date) -> dict[str, Any]:
    end = min(end, today(user) - timedelta(days=1))  # незаконченный день исказил бы средние
    days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
    balances = [day_balance(db, user, d) for d in days]
    full = [b for b in balances if b["meals"] and "balance_kcal" in b]
    kilos = weights(db, user["id"], str(start), str(end))
    out: dict[str, Any] = {
        "from": str(start), "to": str(end), "days": len(days), "days_with_food_and_garmin": len(full),
        "daily": [
            {"day": b["day"], "eaten_kcal": b["eaten"]["kcal"] if b["meals"] else None,
             "spent_kcal": b["burned"].get("total_kcal_used"),
             "balance_kcal": b.get("balance_kcal") if b["meals"] else None, "weight_kg": kilos.get(b["day"])}
            for b in balances
        ],
    }  # fmt: skip
    if full:
        out["average"] = {
            "balance_kcal": round(mean(b["balance_kcal"] for b in full)),
            "spent_kcal": round(mean(b["burned"]["total_kcal_used"] for b in full)),
            **{f: round(mean(b["eaten"][f] for b in full), 1) for f in nutrition.MACROS},
        }
    if len(kilos) >= 2:
        points = [((date.fromisoformat(d) - start).days, kg) for d, kg in kilos.items()]
        out["weight_trend_kg_per_week"] = round(slope(points) * 7, 2)
    out["active_factor_estimate"] = _estimate_factor(days, full, kilos, start)
    return out


def _estimate_factor(days: list[date], full: list[dict], kilos: dict[str, float], start: date) -> dict[str, Any]:
    """Сравнить съеденное с изменением веса и понять, насколько часы завышают активные калории."""
    if len(days) < 21 or len(full) < 0.8 * len(days) or len(kilos) < 6:
        return {"ready": False, "need": "от 21 дня, еда записана минимум в 80% дней, от 6 взвешиваний"}
    points = [((date.fromisoformat(d) - start).days, kg) for d, kg in kilos.items()]
    if points[-1][0] - points[0][0] < 14:
        return {"ready": False, "need": "взвешивания должны охватывать хотя бы 14 дней"}
    active = mean(b["burned"]["active_kcal_garmin"] or 0 for b in full)
    if active < 100:
        return {"ready": False, "need": "в среднем от 100 активных ккал в день"}
    real_spend = mean(b["eaten"]["kcal"] for b in full) - slope(points) * KCAL_PER_KG
    factor = (real_spend - mean(b["burned"]["resting_kcal"] for b in full)) / active
    return {
        "ready": True,
        "suggested_active_factor": round(min(1.5, max(0.0, factor)), 2),
        "real_daily_spend_kcal": round(real_spend),
        "note": "Грубая оценка: на неё влияют пропуски в дневнике и колебания воды в теле.",
    }

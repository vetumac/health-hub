"""Баланс калорий и остаток на день. Только формулы, без обращений к сети."""

from datetime import date, datetime, timedelta
from statistics import mean, median
from typing import Any
from zoneinfo import ZoneInfo

from . import nutrition
from .db import Database

DEFAULT_TARGET = {
    "kcal_delta": 0.0,
    "protein_g": None,
    "fat_g": None,
    "carbs_g": None,
    "active_factor": 0.8,
    "daily_burn_kcal": None,
}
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


def child_day(db: Database, user: dict[str, Any], day: date) -> dict[str, Any]:
    """День ребёнка: съеденное и остаток от нормы родителя. Расхода, дефицита и цели по весу здесь нет."""
    iso = day.isoformat()
    row = db.one("SELECT * FROM targets WHERE user_id = ? AND from_day <= ? ORDER BY from_day DESC LIMIT 1",
                 user["id"], iso)  # fmt: skip
    # Строки без norm_kcal остались от времени, когда аккаунт был обычным.
    kcal = row["norm_kcal"] if row else None
    norm = {
        "kcal": kcal,
        **{k: row[k] if row and kcal is not None else None for k in ("protein_g", "fat_g", "carbs_g")},
    }
    meals = nutrition.between(db, user["id"], iso, iso)
    eaten = nutrition.totals(meals)
    in_progress = day >= today(user)
    out: dict[str, Any] = {
        "child_profile": user["email"],
        "day": iso,
        "status": "in_progress" if in_progress else "finished",
        "eaten": eaten,
        "norm": norm,
        "meals": _brief(meals),
        "nutrients": nutrition.nutrient_totals(meals),
    }
    if kcal is None:
        out["problem"] = "На этот день норма не задана. Её задаёт родитель из своего аккаунта через set_child_norm."
    elif in_progress:
        out["remaining"] = {"kcal": round(kcal - eaten["kcal"]), **_remaining_macros(norm, eaten, kcal)}
    elif meals:
        out["eaten_minus_norm_kcal"] = round(eaten["kcal"] - kcal)
    if not in_progress and not meals:
        out["problem"] = "За этот день еда не записана."
    return out


def _brief(meals: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{k: m[k] for k in ("id", "eaten_at", "name", *nutrition.MACROS, "confidence")} for m in meals]


def day_balance(db: Database, user: dict[str, Any], day: date) -> dict[str, Any]:
    if user["parent_id"]:
        return child_day(db, user, day)
    iso, now = day.isoformat(), today(user)
    target = target_for(db, user["id"], iso)
    meals = nutrition.between(db, user["id"], iso, iso)
    eaten = nutrition.totals(meals)
    in_progress = day >= now
    burned = _burned(db, user["id"], day, target, in_progress)
    out: dict[str, Any] = {
        "day": iso,
        "status": "in_progress" if in_progress else "finished",
        "eaten": eaten,
        "burned": burned,
        "target": target,
        "meals": _brief(meals),
        "nutrients": nutrition.nutrient_totals(meals),
    }
    if burned["source"] is None:
        out["problem"] = (
            "Нет данных Garmin о расходе за этот день и не задана дневная норма расхода (daily_burn_kcal). "
            "Еда записана, но остаток и баланс посчитать не из чего."
        )
        if in_progress:
            out["remaining"] = {"kcal": None, **_remaining_macros(target, eaten, None)}
        return out

    spent = burned["total_kcal_used"]
    allowance = spent + target["kcal_delta"]
    out["allowance_kcal"] = round(allowance)
    if in_progress:
        out["remaining"] = {"kcal": round(allowance - eaten["kcal"]), **_remaining_macros(target, eaten, allowance)}
    else:
        balance = round(eaten["kcal"] - spent)
        out["balance_kcal"] = balance
        out["balance_kind"] = "deficit" if balance < 0 else "surplus"
        if not meals:
            out["problem"] = "За этот день не записана еда, баланс не отражает реальность."
    return out


def _burned(db: Database, user_id: str, day: date, target: dict[str, Any], in_progress: bool) -> dict[str, Any]:
    """Расход за день: по часам Garmin, а без них по дневной норме, которую задал человек."""
    iso = day.isoformat()
    calories = _calories(db.daily(user_id, "summary", iso, iso).get(iso))
    resting, basis = calories.get("burnedResting"), "reported"
    if in_progress:
        resting, basis = full_day_resting(db, user_id, day, resting)
    return burned_from(calories, resting, basis, target)


def burned_from(calories: dict[str, Any], resting: float | None, basis: str, target: dict[str, Any]) -> dict[str, Any]:
    active = calories.get("burnedActive")
    if resting is not None:
        return {
            "source": "garmin",
            "resting_kcal": resting,
            "resting_basis": basis,
            "active_kcal_garmin": active,
            "active_factor": target["active_factor"],
            "total_kcal_used": round(resting + (active or 0) * target["active_factor"]),
        }
    if target["daily_burn_kcal"] is not None:
        return {"source": "daily_burn", "total_kcal_used": round(target["daily_burn_kcal"])}
    return {"source": None}


ACTIVITY_LEVELS = {"sedentary": 1.2, "light": 1.375, "moderate": 1.55, "high": 1.725, "very_high": 1.9}


def estimate_burn(sex: str, age: int, height_cm: float, weight_kg: float, activity: str) -> dict[str, int]:
    """Формула Миффлина — Сан-Жеора, умноженная на обычный коэффициент активности."""
    resting = 10 * weight_kg + 6.25 * height_cm - 5 * age + (5 if sex == "male" else -161)
    return {"resting_kcal": round(resting), "daily_burn_kcal": round(resting * ACTIVITY_LEVELS[activity])}


def _remaining_macros(
    target: dict[str, Any], eaten: dict[str, float], allowance: float | None
) -> dict[str, float | None]:
    protein, fat, carbs = target["protein_g"], target["fat_g"], target["carbs_g"]
    if carbs is None and None not in (protein, fat, allowance):
        carbs = max(0, (allowance - protein * 4 - fat * 9) / 4)  # углеводы забирают остаток калорий
    goals = {"protein_g": protein, "fat_g": fat, "carbs_g": carbs}
    return {k: None if goal is None else round(goal - eaten[k], 1) for k, goal in goals.items()}


def weights(db: Database, user_id: str, start: str, end: str) -> dict[str, float]:
    """Последнее взвешивание каждого дня в килограммах. Весы Garmin важнее записи из чата."""
    out = {d: p["weight_kg"] for d, p in db.daily(user_id, "weight_manual", start, end).items()}
    for day, payload in db.daily(user_id, "weight", start, end).items():
        value = (payload.get("latestWeight") or {}).get("weight") or payload.get("maxWeight")
        if value:
            # Спецификация обещает килограммы, а на практике приходят граммы. Различить их легко.
            out[day] = round(value / 1000 if value > 1000 else value, 2)
    return dict(sorted(out.items()))


def slope(points: list[tuple[float, float]]) -> float:
    mx, my = mean(p[0] for p in points), mean(p[1] for p in points)
    spread = sum((x - mx) ** 2 for x, _ in points)
    return sum((x - mx) * (y - my) for x, y in points) / spread if spread else 0.0


DAILY_ROWS = 180  # в более длинном периоде строки по дням не помещаются в ответ, остаётся только итог


def _first_day(db: Database, user_id: str) -> date | None:
    row = db.one("SELECT MIN(day) AS day FROM (SELECT day FROM meals WHERE user_id = ?1 "
                 "UNION ALL SELECT day FROM garmin_daily WHERE user_id = ?1)", user_id)  # fmt: skip
    return date.fromisoformat(row["day"]) if row and row["day"] else None


def period(db: Database, user: dict[str, Any], start: date, end: date) -> dict[str, Any]:
    end = min(end, today(user) - timedelta(days=1))  # незаконченный день исказил бы средние
    if (end - start).days >= DAILY_ROWS:
        start = min(end, max(start, _first_day(db, user["id"]) or end))  # до первой записи считать нечего
    long = (end - start).days >= DAILY_ROWS
    days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
    balances = [day_balance(db, user, d) for d in days]
    if user["parent_id"]:
        out = _child_period(user, start, end, balances)
        if long:
            del out["daily"]
        return out
    full = [b for b in balances if b["meals"] and "balance_kcal" in b]
    kilos = weights(db, user["id"], str(start), str(end))
    out: dict[str, Any] = {
        "from": str(start), "to": str(end), "days": len(days), "days_counted": len(full),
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
    out["real_spend_estimate"] = _estimate_spend(days, balances, kilos, start)
    if long:
        del out["daily"]
    return out


def _child_period(user: dict[str, Any], start: date, end: date, days: list[dict[str, Any]]) -> dict[str, Any]:
    fed = [d for d in days if d["meals"]]
    out: dict[str, Any] = {
        "child_profile": user["email"], "from": str(start), "to": str(end), "days": len(days), "days_counted": len(fed),
        "daily": [
            {"day": d["day"], "eaten_kcal": d["eaten"]["kcal"] if d["meals"] else None, "norm_kcal": d["norm"]["kcal"]}
            for d in days
        ],
    }  # fmt: skip
    if fed:
        out["average"] = {f: round(mean(d["eaten"][f] for d in fed), 1) for f in nutrition.MACROS}
    return out


def _estimate_spend(days: list[date], balances: list[dict], kilos: dict[str, float], start: date) -> dict[str, Any]:
    """Настоящий расход по съеденному и изменению веса. Из него следует поправка к часам или новая норма."""
    fed = [b for b in balances if b["meals"]]
    if len(days) < 21 or len(fed) < 0.8 * len(days) or len(kilos) < 6:
        return {"ready": False, "need": "от 21 дня, еда записана минимум в 80% дней, от 6 взвешиваний"}
    points = [((date.fromisoformat(d) - start).days, kg) for d, kg in kilos.items()]
    if points[-1][0] - points[0][0] < 14:
        return {"ready": False, "need": "взвешивания должны охватывать хотя бы 14 дней"}
    real = mean(b["eaten"]["kcal"] for b in fed) - slope(points) * KCAL_PER_KG
    out = {
        "ready": True,
        "real_daily_spend_kcal": round(real),
        "note": "Грубая оценка: на неё влияют пропуски в дневнике и колебания воды в теле.",
    }
    watch = [b["burned"] for b in fed if b["burned"]["source"] == "garmin"]
    if len(watch) >= 0.8 * len(fed):
        active = mean(b["active_kcal_garmin"] or 0 for b in watch)
        if active >= 100:
            factor = (real - mean(b["resting_kcal"] for b in watch)) / active
            out["suggested_active_factor"] = round(min(1.5, max(0.0, factor)), 2)
    else:
        out["suggested_daily_burn_kcal"] = round(real)
    return out

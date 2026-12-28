"""Витамины и минералы: добавки человека, нормы для взрослых и сводка, чего хватает.

Нормы — RDA и AI Национальных академий США (Dietary Reference Intakes, 2019):
https://nap.nationalacademies.org/read/25353/chapter/28
EPA и DHA — адекватное потребление EFSA. Верхние пределы — EFSA, а где у неё предела нет, Национальные академии:
https://www.efsa.europa.eu/sites/default/files/2024-05/ul-summary-report.pdf
"""

import json
import time
import uuid
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from . import nutrition
from .balance import today
from .db import Database
from .nutrition import NUTRIENTS, InvalidMeal, number

ADULT = 19
# Вещество: (мужчины, женщины). Возрастные поправки — в norms().
NORMS = {
    "vitamin_a_mcg": (900, 700), "vitamin_c_mg": (90, 75), "vitamin_d_mcg": (15, 15), "vitamin_e_mg": (15, 15),
    "vitamin_k_mcg": (120, 90), "vitamin_b1_mg": (1.2, 1.1), "vitamin_b2_mg": (1.3, 1.1), "vitamin_b3_mg": (16, 14),
    "vitamin_b5_mg": (5, 5), "vitamin_b6_mg": (1.3, 1.3), "biotin_mcg": (30, 30), "folate_mcg": (400, 400),
    "vitamin_b12_mcg": (2.4, 2.4), "choline_mg": (550, 425), "calcium_mg": (1000, 1000), "iron_mg": (8, 18),
    "magnesium_mg": (420, 320), "zinc_mg": (11, 8), "phosphorus_mg": (700, 700), "potassium_mg": (3400, 2600),
    "iodine_mcg": (150, 150), "selenium_mcg": (55, 55), "copper_mcg": (900, 900), "manganese_mg": (2.3, 1.8),
    "chromium_mcg": (35, 25), "molybdenum_mcg": (45, 45), "epa_dha_mg": (250, 250), "fiber_g": (38, 25),
}  # fmt: skip
LIMITS = {
    "vitamin_c_mg": 2000, "vitamin_d_mcg": 100, "vitamin_b6_mg": 12, "choline_mg": 3500, "calcium_mg": 2500,
    "iron_mg": 40, "zinc_mg": 25, "phosphorus_mg": 4000, "iodine_mcg": 600, "selenium_mcg": 255, "copper_mcg": 5000,
    "manganese_mg": 8, "molybdenum_mcg": 600, "sodium_mg": 2300, "caffeine_mg": 400,
}  # fmt: skip
# Здесь предел относится к добавленным формам, а не к обычной еде. У витамина A он про ретинол: сколько в еде
# ретинола, а сколько каротина, мы не знаем. Фолат записан в DFE, 1000 мкг фолиевой кислоты — это 1667 мкг DFE.
SUPPLEMENT_LIMITS = {
    "vitamin_a_mcg": 3000, "vitamin_e_mg": 300, "vitamin_b3_mg": 35, "folate_mcg": 1667, "magnesium_mg": 250,
}  # fmt: skip
ENOUGH_DATA = 0.8  # доля калорий, для которой вещество должно быть известно, чтобы говорить о нехватке
UNITS_LIMIT = 100


def norms(sex: str, age: int) -> dict[str, float]:
    out = {k: v[0 if sex == "male" else 1] for k, v in NORMS.items()}
    if age <= 30:
        out["magnesium_mg"] = 400 if sex == "male" else 310
    if age > 50:
        out |= {"vitamin_b6_mg": 1.7, "chromium_mcg": 30, "fiber_g": 30} if sex == "male" else {
            "vitamin_b6_mg": 1.5, "chromium_mcg": 20, "fiber_g": 21, "iron_mg": 8, "calcium_mg": 1200}  # fmt: skip
    if age > 70:
        out |= {"vitamin_d_mcg": 20, "calcium_mg": 1200}
    return out


def _known(nutrients: dict[str, Any] | None, limit: float) -> dict[str, float]:
    nutrients = nutrients or {}
    unknown = sorted(set(nutrients) - set(NUTRIENTS))
    if unknown:
        raise InvalidMeal(f"Неизвестные вещества {unknown}. Доступны: {', '.join(NUTRIENTS)}")
    return {k: number(v, k, limit) for k, v in nutrients.items() if v is not None}


# --- Личные нормы ---


def profile(db: Database, user_id: str) -> dict[str, Any]:
    row = db.one("SELECT sex, birth_year, goals FROM nutrient_profiles WHERE user_id = ?", user_id)
    return {**row, "goals": json.loads(row["goals"])} if row else {"sex": None, "birth_year": None, "goals": {}}


def set_profile(
    db: Database, user: dict[str, Any], sex: str | None, birth_year: int | None, goals: dict[str, float] | None
) -> dict[str, Any]:
    """Меняется только переданное. Ноль в goals убирает личную норму вещества."""
    with db.transaction():
        new = profile(db, user["id"])
        if sex is not None:
            new["sex"] = sex
        if birth_year is not None:
            if not 1900 <= birth_year <= today(user).year:
                raise InvalidMeal("birth_year: нужен год рождения")
            new["birth_year"] = birth_year
        new["goals"] = {k: v for k, v in {**new["goals"], **_known(goals, 100_000)}.items() if v > 0}
        db.run("INSERT OR REPLACE INTO nutrient_profiles (user_id, sex, birth_year, goals) VALUES (?, ?, ?, ?)",
               user["id"], new["sex"], new["birth_year"], json.dumps(new["goals"]))  # fmt: skip
    return new


def _rules(
    db: Database, user: dict[str, Any], day: date
) -> tuple[dict[str, float], dict[str, float], dict[str, float], str | None]:
    """Нормы, общие пределы, пределы для добавок и чего не хватает, чтобы их знать."""
    mine = profile(db, user["id"])
    if user["parent_id"]:
        return (
            {},
            {},
            {},
            "Нормы и пределы здесь только для взрослых. Норму для ребёнка спроси у педиатра.",
        )
    age = day.year - mine["birth_year"] if mine["birth_year"] else None
    if age is not None and age < ADULT:
        return mine["goals"], {}, {}, f"Нормы и пределы здесь только для взрослых, с {ADULT} лет."
    limits = {**LIMITS, "phosphorus_mg": 3000} if age and age > 70 else LIMITS
    if age is None or mine["sex"] is None:
        problem = "Неизвестны пол и год рождения, поэтому норм нет. Спроси и сохрани через set_nutrient_norms."
        return mine["goals"], limits, SUPPLEMENT_LIMITS, problem
    return {**norms(mine["sex"], age), **mine["goals"]}, limits, SUPPLEMENT_LIMITS, None


# --- Добавки ---


def _get(db: Database, user_id: str, supplement_id: str) -> dict[str, Any]:
    row = db.one("SELECT * FROM supplements WHERE id = ? AND user_id = ?", supplement_id, user_id)
    if row is None:
        raise InvalidMeal(f"Добавка {supplement_id} не найдена")
    return row


def _public(row: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in row.items() if k not in ("user_id", "request_id", "updated_at") and v is not None}
    return {**out, "nutrients": json.loads(row["nutrients"]), "stopped": bool(row["stopped"])}


def _clean(db: Database, user_id: str, given: dict[str, Any], own_id: str | None) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, limit in (("name", 200), ("unit", 50)):
        out[key] = str(given.get(key) or "").strip()
        if not 1 <= len(out[key]) <= limit:
            raise InvalidMeal(f"{key}: нужна строка до {limit} символов")
    for key, limit in (("brand", 200), ("other", 1000), ("note", 1000)):
        out[key] = str(given[key]).strip()[:limit] if given.get(key) else None
    out["nutrients"] = json.dumps(_known(given.get("nutrients"), 100_000))
    if out["nutrients"] == "{}" and not out["other"]:
        raise InvalidMeal("Укажи состав: nutrients на одну единицу или other для веществ, которых нет в списке")
    daily = given.get("daily_amount")
    out["daily_amount"] = number(daily, "daily_amount", UNITS_LIMIT) or None if daily is not None else None
    out["stopped"] = int(bool(given.get("stopped")))
    if not out["stopped"]:
        key = (out["name"].casefold(), (out["brand"] or "").casefold())
        for other in db.all("SELECT id, name, brand FROM supplements WHERE user_id = ? AND stopped = 0", user_id):
            if other["id"] != own_id and (other["name"].casefold(), (other["brand"] or "").casefold()) == key:
                raise InvalidMeal(f"«{other['name']}» уже сохранено (supplement_id {other['id']})")
    return out


def _check_request(request_id: str) -> None:
    if not 1 <= len(request_id) <= 90:
        raise InvalidMeal("request_id: нужна строка до 90 символов")


def save(db: Database, user: dict[str, Any], request_id: str, given: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Сохранить добавку. Повтор с тем же request_id возвращает прежнюю."""
    _check_request(request_id)
    with db.transaction():
        old = db.one("SELECT * FROM supplements WHERE user_id = ? AND request_id = ?", user["id"], request_id)
        if old:
            if old["name"] != str(given["name"]).strip():
                raise InvalidMeal(f"request_id уже занят добавкой «{old['name']}». Возьми новый случайный код")
            return _public(old), False
        row = {"id": uuid.uuid4().hex[:12], "user_id": user["id"], "request_id": request_id,
               **_clean(db, user["id"], given, None), "updated_at": time.time()}  # fmt: skip
        db.run(f"INSERT INTO supplements ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", *row.values())
        return _public(_get(db, user["id"], row["id"])), True


def update(db: Database, user: dict[str, Any], supplement_id: str, changes: dict[str, Any]) -> dict[str, Any]:
    """Исправить добавку. Приёмы хранят только количество, поэтому исправление состава действует и на прошлые."""
    with db.transaction():
        old = _get(db, user["id"], supplement_id)
        merged = {**old, "nutrients": json.loads(old["nutrients"]), **changes}
        clean = {**_clean(db, user["id"], merged, supplement_id), "updated_at": time.time()}
        db.run(f"UPDATE supplements SET {', '.join(f'{k} = ?' for k in clean)} WHERE id = ? AND user_id = ?",
               *clean.values(), supplement_id, user["id"])  # fmt: skip
        return _public(_get(db, user["id"], supplement_id))


def take(
    db: Database, user: dict[str, Any], request_id: str, taken: list[dict[str, Any]], taken_at: str | None
) -> tuple[list[dict[str, Any]], bool, date]:
    """Записать приём одной или нескольких добавок: либо все, либо ни одной."""
    _check_request(request_id)
    if not 1 <= len(taken) <= 30:
        raise InvalidMeal("taken: от 1 до 30 добавок")
    now = datetime.now(ZoneInfo(user["timezone"]))
    moment = nutrition.parse_eaten_at(taken_at, user["timezone"]) if taken_at else now
    with db.transaction():
        # Номер в списке делает код каждой строки уникальным, а повтор вызова — безвредным.
        old = db.all("SELECT * FROM supplement_intakes WHERE user_id = ? AND substr(request_id, 1, ?) = ? "
                     "ORDER BY rowid", user["id"], len(request_id) + 1, f"{request_id}#")  # fmt: skip
        if old:
            if [r["supplement_id"] for r in old] != [t.get("supplement_id") for t in taken]:
                raise InvalidMeal("request_id уже занят другим приёмом. Возьми новый случайный код")
            day = date.fromisoformat(old[0]["day"])
            ids = {r["id"] for r in old}
            return [i for i in intakes(db, user["id"], str(day), str(day)) if i["id"] in ids], False, day
        ids = set()
        for n, item in enumerate(taken):
            supplement = _get(db, user["id"], str(item.get("supplement_id")))
            amount = item.get("amount")
            if amount is None:
                amount = supplement["daily_amount"] or 1
            amount = number(amount, "amount", UNITS_LIMIT)
            if amount == 0:
                raise InvalidMeal("amount: количество должно быть больше нуля")
            row = {"id": uuid.uuid4().hex[:12], "user_id": user["id"], "request_id": f"{request_id}#{n}",
                   "supplement_id": supplement["id"], "taken_at": moment.isoformat(timespec="minutes"),
                   "day": moment.date().isoformat(), "amount": amount, "updated_at": time.time()}  # fmt: skip
            db.run(f"INSERT INTO supplement_intakes ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                   *row.values())  # fmt: skip
            ids.add(row["id"])
        day = moment.date()
        return [i for i in intakes(db, user["id"], str(day), str(day)) if i["id"] in ids], True, day


def delete_intake(db: Database, user_id: str, intake_id: str) -> dict[str, Any]:
    row = db.one("SELECT id, day, taken_at, amount FROM supplement_intakes WHERE id = ? AND user_id = ?",
                 intake_id, user_id)  # fmt: skip
    if row is None:
        raise InvalidMeal(f"Приём {intake_id} не найден")
    db.run("DELETE FROM supplement_intakes WHERE id = ? AND user_id = ?", intake_id, user_id)
    return row


def intakes(db: Database, user_id: str, start: str, end: str) -> list[dict[str, Any]]:
    return db.all(
        "SELECT i.id, i.supplement_id, i.day, i.taken_at, i.amount, s.unit, s.name FROM supplement_intakes i "
        "JOIN supplements s ON s.id = i.supplement_id AND s.user_id = i.user_id "
        "WHERE i.user_id = ? AND i.day BETWEEN ? AND ? ORDER BY i.taken_at, i.rowid",
        user_id, start, end,
    )  # fmt: skip


def listing(db: Database, user: dict[str, Any], start: date, end: date, include_stopped: bool) -> dict[str, Any]:
    rows = db.all("SELECT * FROM supplements WHERE user_id = ? ORDER BY stopped, name", user["id"])
    now = str(today(user))
    taken_today = {i["supplement_id"] for i in intakes(db, user["id"], now, now)}
    return {
        "supplements": [_public(r) for r in rows if include_stopped or not r["stopped"]],
        "intakes": intakes(db, user["id"], str(start), str(end)),
        "daily_not_logged_today": [
            r["name"] for r in rows if r["daily_amount"] and not r["stopped"] and r["id"] not in taken_today
        ],
    }


# --- Сводка ---


def _from_supplements(db: Database, user_id: str, taken: list[dict[str, Any]]) -> dict[str, float]:
    content = {r["id"]: json.loads(r["nutrients"])
               for r in db.all("SELECT id, nutrients FROM supplements WHERE user_id = ?", user_id)}  # fmt: skip
    out: dict[str, float] = {}
    for intake in taken:
        for name, value in content[intake["supplement_id"]].items():
            out[name] = out.get(name, 0) + value * intake["amount"]
    return out


def _coverage(meals: list[dict[str, Any]], name: str) -> float:
    """Для какой доли съеденных калорий вещество указано. Вода и чай без калорий ничего не решают."""
    kcal = sum(m["kcal"] for m in meals)
    if not kcal:
        return sum(name in m["nutrients"] for m in meals) / len(meals) if meals else 0
    return sum(m["kcal"] for m in meals if name in m["nutrients"]) / kcal


def report(db: Database, user: dict[str, Any], start: date, end: date) -> dict[str, Any]:
    """Среднее за день из еды и добавок рядом с нормой.

    Пропуск вещества в записи — это «неизвестно», поэтому о нехватке говорим, только когда данных достаточно.
    """
    now = today(user)
    so_far = start == end == now
    if not so_far:
        end = min(end, now - timedelta(days=1))  # незаконченный день занизил бы среднее
    meals = nutrition.between(db, user["id"], str(start), str(end))
    taken = intakes(db, user["id"], str(start), str(end))
    # Дни без еды в дневнике — это «не записано». Добавки за них тоже не считаем, иначе среднее не сойдётся.
    days = {m["day"] for m in meals} or {i["day"] for i in taken}
    out: dict[str, Any] = {"from": str(start), "to": str(end), "days_counted": len(days),
                           "status": "in_progress" if so_far else "finished"}  # fmt: skip
    if not days:
        return {**out, "problem": "За этот период нет записей о еде и добавках."}
    food = {k: v["total"] for k, v in nutrition.nutrient_totals(meals).items()}
    extra = _from_supplements(db, user["id"], [i for i in taken if i["day"] in days])
    goals, limits, supplement_limits, problem = _rules(db, user, end)
    personal = profile(db, user["id"])["goals"]
    summary: dict[str, list[str]] = {"enough": [], "low": [], "not_enough_data": [], "above_limit": []}
    rows = {}
    for name in NUTRIENTS:
        if name not in food and name not in extra and name not in goals:
            continue
        from_food, from_extra = food.get(name, 0) / len(days), extra.get(name, 0) / len(days)
        total, coverage = from_food + from_extra, _coverage(meals, name)
        row: dict[str, Any] = {"from_food": round(from_food, 2), "from_supplements": round(from_extra, 2),
                               "total": round(total, 2), "food_data_share": round(coverage, 2)}  # fmt: skip
        if goal := goals.get(name):
            row |= {"norm": goal, "percent": round(total / goal * 100)}
            if name in personal:
                row["norm_is_personal"] = True
            if total >= goal:
                summary["enough"].append(name)
            elif coverage < ENOUGH_DATA:
                summary["not_enough_data"].append(name)
            else:
                summary["low"].append(name)
        if name in supplement_limits:
            row |= {"limit": supplement_limits[name], "limit_applies_to": "supplements"}
            above = from_extra > supplement_limits[name]
        elif name in limits:
            row["limit"] = limits[name]
            above = total > limits[name]
        else:
            above = False
        if above:
            summary["above_limit"].append(name)
        rows[name] = row
    summary["low"].sort(key=lambda n: rows[n]["percent"])
    if so_far:
        summary["left_for_today"] = summary.pop("low")  # день не закончен, нехватка ещё не нехватка
    out |= {"average_kcal": round(sum(m["kcal"] for m in meals) / len(days)), "summary": summary, "per_day": rows}
    if problem:
        out["problem"] = problem
    # Хром или биотин мало где известны, поэтому дополнять предлагаем только записи, где нет больше половины веществ.
    missing = {m["id"]: sum(n not in m["nutrients"] for n in NORMS) for m in meals}
    gaps = [m for m in meals if missing[m["id"]] > len(NORMS) / 2]
    if gaps:
        out["meals_with_gaps_total"] = len(gaps)
        out["meals_with_gaps"] = [
            {"id": m["id"], "day": m["day"], "name": m["name"], "missing": missing[m["id"]],
             **({"dish_id": m["dish_id"]} if m.get("dish_id") else {})}
            for m in sorted(gaps, key=lambda m: -m["kcal"])[:15]
        ]  # fmt: skip
    return out


def above_limit(db: Database, user: dict[str, Any], day: date) -> dict[str, Any]:
    """Что за этот день уже выше предела: сказать об этом полезно сразу после записи добавки."""
    found = report(db, user, day, day)
    names = found.get("summary", {}).get("above_limit", [])
    return {n: {k: v for k, v in found["per_day"][n].items() if k != "food_data_share"} for n in names}

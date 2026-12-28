"""Дневник питания: проверка и хранение готовых чисел. Никаких догадок о еде здесь нет."""

import json
import math
import time
import uuid
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .db import Database

SOURCES = ("photo", "description", "weighed", "label")
CONFIDENCE = ("low", "medium", "high")
# Единица измерения входит в имя, чтобы граммы не спутали с миллиграммами.
NUTRIENTS = (
    "fiber_g", "sugar_g", "added_sugar_g", "saturated_fat_g", "trans_fat_g", "omega3_g",
    "cholesterol_mg", "sodium_mg", "potassium_mg", "calcium_mg", "iron_mg", "magnesium_mg", "zinc_mg",
    "phosphorus_mg", "iodine_mcg", "selenium_mcg", "vitamin_a_mcg", "vitamin_c_mg", "vitamin_d_mcg",
    "vitamin_e_mg", "vitamin_k_mcg", "vitamin_b1_mg", "vitamin_b2_mg", "vitamin_b3_mg", "vitamin_b6_mg",
    "folate_mcg", "vitamin_b12_mcg", "caffeine_mg", "vitamin_b5_mg", "biotin_mcg", "choline_mg", "copper_mcg",
    "manganese_mg", "chromium_mcg", "molybdenum_mcg", "epa_dha_mg",
)  # fmt: skip
DISH_LINK = ("dish_id", "dish_grams", "dish_share")
MEAL_TYPES = ("breakfast", "lunch", "dinner", "snack")
ITEM_TEXT = ("brand", "note")
OPTIONAL = (*DISH_LINK, "meal_type", "description")
MACROS = ("kcal", "protein_g", "fat_g", "carbs_g", "alcohol_g")
LIMITS = {"kcal": 10_000, "protein_g": 1000, "fat_g": 1000, "carbs_g": 2000, "alcohol_g": 500}


class InvalidMeal(ValueError):
    pass


def number(value: Any, name: str, limit: float) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise InvalidMeal(f"{name}: нужно число")
    if not 0 <= value <= limit:
        raise InvalidMeal(f"{name}: значение должно быть от 0 до {limit:g}")
    return float(value)


def parse_eaten_at(value: str, timezone: str) -> datetime:
    try:
        moment = datetime.fromisoformat(value)
    except ValueError as e:
        raise InvalidMeal("eaten_at: нужен формат ISO 8601, например 2026-12-23T13:40") from e
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=ZoneInfo(timezone))
    if moment > datetime.now(moment.tzinfo) + timedelta(hours=1):
        raise InvalidMeal("eaten_at: время ещё не наступило")
    return moment


def clean_items(items: list[dict[str, Any]] | None, scale: float = 1) -> str:
    items = items or []
    if len(items) > 50:
        raise InvalidMeal("items: не больше 50 продуктов")
    parsed = []
    for item in items:
        if not str(item.get("name", "")).strip():
            raise InvalidMeal("items: у каждого продукта нужно name")
        entry: dict[str, Any] = {"name": str(item["name"]).strip()[:200]}
        for key in ("grams", *MACROS):
            if item.get(key) is not None:
                entry[key] = number(item[key], f"items.{key}", 10_000 * scale)
        for key in ITEM_TEXT:
            if item.get(key):
                entry[key] = str(item[key]).strip()[:500]
        parsed.append(entry)
    return json.dumps(parsed, ensure_ascii=False)


def validate_food(food: dict[str, Any], scale: float = 1, check_energy: bool = True) -> dict[str, Any]:
    """Проверить название, числа и состав. Общее для приёма пищи и сохранённого блюда."""
    out: dict[str, Any] = {}
    out["name"] = str(food["name"]).strip()
    if not 1 <= len(out["name"]) <= 200:
        raise InvalidMeal("name: нужно название до 200 символов")
    for field in MACROS:
        out[field] = number(food.get(field) or 0, field, LIMITS[field] * scale)
    if food["source"] not in SOURCES:
        raise InvalidMeal(f"source: одно из {', '.join(SOURCES)}")
    if food["confidence"] not in CONFIDENCE:
        raise InvalidMeal(f"confidence: одно из {', '.join(CONFIDENCE)}")
    out["source"], out["confidence"] = food["source"], food["confidence"]

    expected = out["protein_g"] * 4 + out["carbs_g"] * 4 + out["fat_g"] * 9 + out["alcohol_g"] * 7
    gap = abs(expected - out["kcal"])
    # На этикетках клетчатка и подсластители считаются иначе, поэтому им верим.
    if check_energy and out["source"] != "label" and gap > max(30, 0.15 * max(expected, out["kcal"])):
        raise InvalidMeal(
            f"Калории не сходятся с БЖУ: указано {out['kcal']:.0f} ккал, "
            f"а белки × 4 + углеводы × 4 + жиры × 9 + алкоголь × 7 = {expected:.0f} ккал. Пересчитайте."
        )

    nutrients = food.get("nutrients") or {}
    unknown = sorted(set(nutrients) - set(NUTRIENTS))
    if unknown:
        raise InvalidMeal(f"nutrients: неизвестные поля {unknown}. Доступны: {', '.join(NUTRIENTS)}")
    clean = {k: number(v, k, 100_000 * scale) for k, v in nutrients.items() if v is not None}
    out["nutrients"], out["items"] = json.dumps(clean), clean_items(food.get("items"), scale)
    note = food.get("note")
    out["note"] = str(note)[:1000] if note else None
    description = food.get("description")
    out["description"] = str(description)[:4000] if description else None
    return out


def validate(meal: dict[str, Any], timezone: str) -> dict[str, Any]:
    """Проверить запись целиком и вернуть её в виде для базы."""
    # Числа из сохранённого блюда уже проверены, а при умножении на порцию допуск мог бы не сойтись.
    out = validate_food(meal, check_energy=not meal.get("dish_id"))
    moment = parse_eaten_at(meal["eaten_at"], timezone)
    out["eaten_at"], out["day"] = moment.isoformat(timespec="minutes"), moment.date().isoformat()
    out["meal_type"] = meal.get("meal_type")
    if out["meal_type"] not in (None, *MEAL_TYPES):
        raise InvalidMeal(f"meal_type: одно из {', '.join(MEAL_TYPES)}")
    return out | {k: meal.get(k) for k in DISH_LINK}


def public(row: dict[str, Any]) -> dict[str, Any]:
    meal = {k: v for k, v in row.items() if k not in ("user_id", "request_id", "updated_at", "created_at")
            and not (k in OPTIONAL and v is None)}  # fmt: skip
    meal["nutrients"], meal["items"] = json.loads(row["nutrients"]), json.loads(row["items"])
    return meal


def get(db: Database, user_id: str, meal_id: str) -> dict[str, Any]:
    row = db.one("SELECT * FROM meals WHERE id = ? AND user_id = ?", meal_id, user_id)
    if row is None:
        raise InvalidMeal(f"Запись {meal_id} не найдена")
    return row


def log(db: Database, user: dict[str, Any], request_id: str, meal: dict[str, Any]) -> tuple[dict, bool]:
    """Сохранить приём пищи. Повтор с тем же request_id возвращает прежнюю запись."""
    if not 1 <= len(request_id) <= 100:
        raise InvalidMeal("request_id: нужна строка до 100 символов")
    clean = validate(meal, user["timezone"])
    row = {"id": uuid.uuid4().hex[:12], "user_id": user["id"], "request_id": request_id,
           **clean, "updated_at": time.time(), "created_at": time.time()}  # fmt: skip
    created = db.run(
        f"INSERT INTO meals ({', '.join(row)}) VALUES ({', '.join('?' * len(row))}) "
        "ON CONFLICT (user_id, request_id) DO NOTHING",
        *row.values(),
    )
    saved = db.one("SELECT * FROM meals WHERE user_id = ? AND request_id = ?", user["id"], request_id)
    assert saved is not None
    if not created and (saved["name"], saved["day"]) != (row["name"], row["day"]):
        # Человек пишет из разных чатов, и они могли придумать одинаковый код.
        raise InvalidMeal(
            f"request_id уже занят записью «{saved['name']}» за {saved['day']}. Возьми новый случайный код"
        )
    return public(saved), bool(created)


def update(
    db: Database, user: dict[str, Any], meal_id: str, changes: dict[str, Any], portion: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Исправить запись. portion — числа, пересчитанные из сохранённого блюда."""
    current = public(get(db, user["id"], meal_id))
    by_hand = [k for k in (*MACROS, "nutrients", "items") if k in changes and changes[k] != current[k]]
    if by_hand and current.get("dish_id"):
        raise InvalidMeal(
            f"Запись посчитана из сохранённого блюда, поэтому {', '.join(by_hand)} вручную не меняются. "
            "Другое количество передай в grams или share, ошибку в рецепте исправь через update_dish, "
            "а добавку к порции запиши отдельно через log_meal"
        )
    merged = {**current, **changes, **(portion or {})}
    clean = {**validate(merged, user["timezone"]), "updated_at": time.time()}
    assignments = ", ".join(f"{k} = ?" for k in clean)
    db.run(f"UPDATE meals SET {assignments} WHERE id = ? AND user_id = ?", *clean.values(), meal_id, user["id"])
    return public(get(db, user["id"], meal_id))


def delete(db: Database, user_id: str, meal_id: str) -> dict[str, Any]:
    row = public(get(db, user_id, meal_id))
    db.run("DELETE FROM meals WHERE id = ? AND user_id = ?", meal_id, user_id)
    return row


def between(db: Database, user_id: str, start: str, end: str) -> list[dict[str, Any]]:
    rows = db.all(
        "SELECT * FROM meals WHERE user_id = ? AND day BETWEEN ? AND ? ORDER BY day, eaten_at",
        user_id, start, end,
    )  # fmt: skip
    return [public(r) for r in rows]


def find(db: Database, user_id: str, query: str, limit: int) -> list[dict[str, Any]]:
    # LIKE в SQLite не различает регистр только для латиницы, поэтому сравниваем здесь.
    words = query.casefold().split()
    found = []
    for row in db.all("SELECT * FROM meals WHERE user_id = ? ORDER BY eaten_at DESC", user_id):
        text = f"{row['name']} {' '.join(i['name'] for i in json.loads(row['items']))}".casefold()
        if all(w in text for w in words):
            found.append(public(row))
            if len(found) == limit:
                break
    return found


def diary(db: Database, user_id: str, start: str, end: str) -> list[dict[str, Any]]:
    """Всё, что записано о еде, по дням и по времени. Дни без записей пропущены."""
    dishes = {d["id"]: d for d in db.all("SELECT id, kind, name, cooked_on FROM dishes WHERE user_id = ?", user_id)}
    days: dict[str, list[dict[str, Any]]] = {}
    for meal in between(db, user_id, start, end):
        if dish := dishes.get(meal.get("dish_id")):
            meal["dish"] = {k: v for k, v in dish.items() if k != "id" and v is not None}
        days.setdefault(meal["day"], []).append(meal)
    return [{"day": day, "meals": meals, "total": totals(meals), "nutrients": nutrient_totals(meals)}
            for day, meals in days.items()]  # fmt: skip


def totals(meals: list[dict[str, Any]]) -> dict[str, float]:
    return {f: round(sum(m[f] for m in meals), 1) for f in MACROS}


def nutrient_totals(meals: list[dict[str, Any]]) -> dict[str, dict[str, float]]:
    """Сумма и число записей, где вещество указано: пропуск — это «неизвестно», а не ноль."""
    out: dict[str, dict[str, float]] = {}
    for meal in meals:
        for name, value in meal["nutrients"].items():
            slot = out.setdefault(name, {"total": 0, "known_meals": 0})
            slot["total"] = round(slot["total"] + value, 2)
            slot["known_meals"] += 1
    return out

"""Сохранённые блюда: постоянные (regular) и отдельные готовки (batch) с учётом остатка.

Числа блюда относятся ко всему сохранённому количеству: к одной порции постоянного блюда или ко всей кастрюле.
Порция в дневнике — это готовые числа, посчитанные отсюда, и ссылка на блюдо.
"""

import json
import time
import uuid
from datetime import date
from typing import Any

from . import nutrition
from .balance import today
from .db import Database
from .nutrition import MACROS, InvalidMeal

KINDS = ("regular", "batch")
MAIN = ("kcal", "protein_g", "fat_g", "carbs_g")
BIG = 5  # большая кастрюля калорийнее любого приёма пищи
EMPTY = 0.02  # остаток меньше 2% — это погрешность весов, а не еда


def _sum_items(items: list[dict[str, Any]]) -> dict[str, float] | None:
    """Сумма по продуктам, если калории и БЖУ известны у каждого."""
    if not items or any(i.get(k) is None for i in items for k in MAIN):
        return None
    return {k: round(sum(i.get(k) or 0 for i in items), 1) for k in MACROS}


def _validate(db: Database, user: dict[str, Any], dish: dict[str, Any], dish_id: str | None) -> dict[str, Any]:
    if dish["kind"] not in KINDS:
        raise InvalidMeal(f"kind: одно из {', '.join(KINDS)}")
    out = nutrition.validate_food(dish, scale=BIG)
    summed = _sum_items(json.loads(out["items"]))
    if summed and abs(summed["kcal"] - out["kcal"]) > max(50, 0.15 * summed["kcal"]):
        raise InvalidMeal(
            f"Всё блюдо: {out['kcal']:.0f} ккал, а сумма по продуктам {summed['kcal']:.0f} ккал. "
            "Числа блюда должны быть на всё количество, а не на 100 г. Исправь items или итог"
        )

    weight = dish.get("weight_g")
    if weight is not None:
        weight = nutrition.number(weight, "weight_g", 50_000)
        if weight == 0:
            raise InvalidMeal("weight_g: вес должен быть больше нуля")
        if out["kcal"] / weight > 9.3:
            raise InvalidMeal("Больше 900 ккал на 100 г не бывает. Проверь weight_g: это вес всего готового блюда")
    out |= {"kind": dish["kind"], "weight_g": weight, "cooked_on": None}

    name = out["name"].casefold()
    same = [d for d in db.all("SELECT id, name, cooked_on FROM dishes WHERE user_id = ? AND kind = ?",
                              user["id"], dish["kind"])
            if d["name"].casefold() == name and d["id"] != dish_id]  # fmt: skip
    if dish["kind"] == "batch":
        cooked = dish.get("cooked_on") or today(user)
        cooked = date.fromisoformat(cooked) if isinstance(cooked, str) else cooked
        if cooked > today(user):
            raise InvalidMeal("cooked_on: этот день ещё не наступил")
        out["cooked_on"] = cooked.isoformat()
        same = [d for d in same if d["cooked_on"] == out["cooked_on"]]
        hint = "Измени его через update_dish или дай второй готовке за этот день другое название"
    else:
        hint = "Измени его через update_dish или дай новому блюду другое название"
    if same:
        raise InvalidMeal(f"«{same[0]['name']}» уже сохранено (dish_id {same[0]['id']}). {hint}")
    return out


def _with_sums(dish: dict[str, Any], given: dict[str, Any]) -> dict[str, Any]:
    """Не указан итог — складываем продукты сами, чтобы чат не ошибся в арифметике."""
    if any(given.get(k) is not None for k in MACROS):
        missing = [k for k in MAIN if dish.get(k) is None]
        if missing:
            raise InvalidMeal(f"Не хватает: {', '.join(missing)}")
        return dish
    # Нечисла в items отсеет проверка, до неё складывать их нельзя.
    items = json.loads(nutrition.clean_items(given.get("items"), scale=BIG))
    summed = _sum_items(items)
    if summed is None:
        raise InvalidMeal(
            "Укажи kcal, protein_g, fat_g и carbs_g всего блюда или эти же поля у каждого продукта в items"
        )
    return {**dish, **summed}


def get(db: Database, user_id: str, dish_id: str) -> dict[str, Any]:
    row = db.one("SELECT * FROM dishes WHERE id = ? AND user_id = ?", dish_id, user_id)
    if row is None:
        raise InvalidMeal(f"Блюдо {dish_id} не найдено")
    return row


def _share(dish: dict[str, Any], meal: dict[str, Any]) -> float:
    """Какая часть блюда съедена. Граммы важнее: вес кастрюли могли уточнить позже."""
    if meal["dish_grams"] is not None:
        return meal["dish_grams"] / dish["weight_g"]
    return meal["dish_share"]


def _portions(db: Database, user_id: str, dish_id: str) -> list[dict[str, Any]]:
    return db.all("SELECT id, dish_grams, dish_share FROM meals WHERE user_id = ? AND dish_id = ?", user_id, dish_id)


def public(db: Database, user: dict[str, Any], row: dict[str, Any]) -> dict[str, Any]:
    dish = {
        k: v for k, v in row.items() if k not in ("user_id", "request_id", "updated_at", "finished") and v is not None
    }
    dish["nutrients"], dish["items"] = json.loads(row["nutrients"]), json.loads(row["items"])
    if row["weight_g"]:
        dish["per_100g"] = {k: round(row[k] / row["weight_g"] * 100, 1) for k in MACROS}
    if row["kind"] == "batch":
        portions = _portions(db, user["id"], row["id"])
        left = max(0.0, 1 - sum(_share(row, m) for m in portions))
        dish["cooked_days_ago"] = (today(user) - date.fromisoformat(row["cooked_on"])).days
        dish["portions_logged"] = len(portions)
        dish["left"] = {"share": round(left, 3), **{k: round(row[k] * left, 1) for k in MACROS}}
        if row["weight_g"]:
            dish["left"]["grams"] = round(row["weight_g"] * left)
        dish["finished"] = bool(row["finished"]) or left < EMPTY
    return dish


def save(db: Database, user: dict[str, Any], request_id: str, dish: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Сохранить блюдо. Повтор с тем же request_id возвращает прежнее."""
    if not 1 <= len(request_id) <= 100:
        raise InvalidMeal("request_id: нужна строка до 100 символов")
    with db.transaction():
        saved = db.one("SELECT * FROM dishes WHERE user_id = ? AND request_id = ?", user["id"], request_id)
        if saved:
            if (saved["name"], saved["kind"]) != (dish["name"].strip(), dish["kind"]):
                raise InvalidMeal(f"request_id уже занят блюдом «{saved['name']}». Возьми новый случайный код")
            return public(db, user, saved), False
        row = {"id": uuid.uuid4().hex[:12], "user_id": user["id"], "request_id": request_id,
               **_validate(db, user, _with_sums(dish, dish), None), "updated_at": time.time()}  # fmt: skip
        db.run(f"INSERT INTO dishes ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", *row.values())
        return public(db, user, get(db, user["id"], row["id"])), True


def update(db: Database, user: dict[str, Any], dish_id: str, changes: dict[str, Any]) -> tuple[dict[str, Any], int]:
    """Исправить блюдо. Порции из готовки пересчитываются: кастрюля была одна, и ошибка в ней общая для всех порций.

    Записи постоянного блюда не меняются: рецепт мог стать другим только с сегодняшнего дня.
    """
    with db.transaction():
        old = get(db, user["id"], dish_id)
        merged = {**old, "nutrients": json.loads(old["nutrients"]), "items": json.loads(old["items"]), **changes}
        if "items" in changes:
            merged = _with_sums(merged, changes)
        clean = {**_validate(db, user, merged, dish_id), "updated_at": time.time()}
        clean["finished"] = int(merged["finished"])
        db.run(f"UPDATE dishes SET {', '.join(f'{k} = ?' for k in clean)} WHERE id = ? AND user_id = ?",
               *clean.values(), dish_id, user["id"])  # fmt: skip
        new = get(db, user["id"], dish_id)
        recalculated = 0
        if new["kind"] == "batch" and any(new[k] != old[k] for k in (*MACROS, "nutrients", "items", "weight_g")):
            for meal in _portions(db, user["id"], dish_id):
                nutrition.update(db, user, meal["id"], {}, portion(new, meal["dish_grams"], meal["dish_share"]))
                recalculated += 1
        return public(db, user, new), recalculated


def delete(db: Database, user: dict[str, Any], dish_id: str) -> dict[str, Any]:
    """Удалить блюдо. Записи в дневнике остаются со своими числами."""
    with db.transaction():
        gone = public(db, user, get(db, user["id"], dish_id))
        db.run("UPDATE meals SET dish_id = NULL, dish_grams = NULL, dish_share = NULL "
               "WHERE user_id = ? AND dish_id = ?", user["id"], dish_id)  # fmt: skip
        db.run("DELETE FROM dishes WHERE id = ? AND user_id = ?", dish_id, user["id"])
    return gone


def find(db: Database, user: dict[str, Any], query: str, include_finished: bool, limit: int) -> dict[str, Any]:
    words = query.casefold().split()
    out: dict[str, Any] = {"regular": [], "batches": []}
    hidden = 0
    for row in db.all("SELECT * FROM dishes WHERE user_id = ? ORDER BY cooked_on DESC, updated_at DESC", user["id"]):
        items = " ".join(i["name"] for i in json.loads(row["items"]))
        text = f"{row['name']} {items} {row['note'] or ''} {row['description'] or ''}".casefold()
        if not all(w in text for w in words):
            continue
        dish = public(db, user, row)
        if dish.get("finished") and not include_finished:
            hidden += 1
            continue
        found = out["batches" if row["kind"] == "batch" else "regular"]
        if len(found) < limit:
            found.append(dish)
        else:
            out["more"] = True
    if hidden:
        out["finished_batches_hidden"] = hidden
    return out


def portion(dish: dict[str, Any], grams: float | None, share: float | None) -> dict[str, Any]:
    """Числа съеденной порции: по граммам или по доле всего блюда."""
    if (grams is None) == (share is None):
        raise InvalidMeal("Укажи что-то одно: grams или share")
    if grams is not None:
        grams = nutrition.number(grams, "grams", 10_000)
        if not dish["weight_g"]:
            raise InvalidMeal(
                f"У блюда «{dish['name']}» не указан вес, поэтому граммы не пересчитать. "
                "Узнай вес всего готового блюда и сохрани его в weight_g через update_dish или запиши долю в share"
            )
        factor = grams / dish["weight_g"]
    else:
        factor = share = nutrition.number(share, "share", 1 if dish["kind"] == "batch" else 20)
    if factor == 0:
        raise InvalidMeal("Порция должна быть больше нуля")
    items = [
        {k: v if isinstance(v, str) else round(v * factor, 1) for k, v in i.items()} for i in json.loads(dish["items"])
    ]
    return {
        **{k: round(dish[k] * factor, 1) for k in MACROS},
        "nutrients": {k: round(v * factor, 4) for k, v in json.loads(dish["nutrients"]).items()},
        "items": items, "dish_id": dish["id"], "dish_grams": grams, "dish_share": share,
    }  # fmt: skip


def _check_day(dish: dict[str, Any], day: str) -> None:
    if dish["kind"] == "batch" and day < dish["cooked_on"]:
        raise InvalidMeal(
            f"«{dish['name']}» приготовлено {dish['cooked_on']}, а съедено {day}. "
            "Возьми более раннюю готовку или исправь дату"
        )


def _warning(db: Database, user_id: str, dish: dict[str, Any]) -> str | None:
    if dish["kind"] != "batch":
        return None
    used = sum(_share(dish, m) for m in _portions(db, user_id, dish["id"]))
    if used <= 1 + EMPTY:
        return None
    return f"Из этой готовки записано {used:.0%} приготовленного. Уточни, то ли это блюдо и верен ли его вес"


def log(
    db: Database, user: dict[str, Any], request_id: str, dish_id: str, eaten_at: str,
    grams: float | None, share: float | None, extra: dict[str, Any],
) -> tuple[dict[str, Any], bool, str | None]:  # fmt: skip
    with db.transaction():
        dish = get(db, user["id"], dish_id)
        computed = portion(dish, grams, share)
        _check_day(dish, nutrition.parse_eaten_at(eaten_at, user["timezone"]).date().isoformat())
        meal = {"name": dish["name"], "source": dish["source"], "confidence": dish["confidence"],
                **{k: v for k, v in extra.items() if v is not None}, "eaten_at": eaten_at, **computed}  # fmt: skip
        saved, created = nutrition.log(db, user, request_id, meal)
        return saved, created, _warning(db, user["id"], dish)


def change_portion(
    db: Database, user: dict[str, Any], meal_id: str, changes: dict[str, Any], grams: float | None, share: float | None
) -> tuple[dict[str, Any], str | None]:
    """Исправить съеденное количество и пересчитать запись по блюду."""
    with db.transaction():
        dish_id = nutrition.get(db, user["id"], meal_id)["dish_id"]
        if dish_id is None:
            raise InvalidMeal(
                "Запись сделана не из сохранённого блюда: передай новые калории и БЖУ вместо grams и share"
            )
        dish = get(db, user["id"], dish_id)
        saved = nutrition.update(db, user, meal_id, changes, portion(dish, grams, share))
        _check_day(dish, saved["day"])
        return saved, _warning(db, user["id"], dish)

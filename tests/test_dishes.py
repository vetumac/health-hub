import gzip
import json
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest
from cryptography.fernet import Fernet

from healthhub import backup
from healthhub.db import SCHEMA, Database

TODAY = datetime.now(UTC).date()
YESTERDAY, BEFORE = str(TODAY - timedelta(days=1)), str(TODAY - timedelta(days=2))
BEEF = dict(name="Говядина", grams=800, kcal=1500, protein_g=160, fat_g=95, carbs_g=0, note="тушёная")
POTATO = dict(name="Картофель", grams=600, kcal=460, protein_g=12, fat_g=2, carbs_g=100)
OIL = dict(name="Масло", grams=20, kcal=180, protein_g=0, fat_g=20, carbs_g=0)
RAGU = dict(request_id="b1", kind="batch", name="Рагу", items=[BEEF, POTATO], weight_g=2000, cooked_on=YESTERDAY,
            source="weighed", confidence="high", nutrients={"fiber_g": 10}, description="Тушил два часа")  # fmt: skip
OATS = dict(request_id="r1", kind="regular", name="Мой завтрак", kcal=400, protein_g=15, fat_g=10, carbs_g=62,
            weight_g=320, source="weighed", confidence="high")  # fmt: skip


@pytest.fixture
def me(hub):
    return hub.connect(key=None)["access_token"]


def eat(hub, token, dish, code, day=TODAY, **amount):
    return hub.call(token, "log_dish", request_id=code, dish_id=dish["id"], eaten_at=f"{day}T00:00", **amount)


def test_batch_portion_and_leftovers(hub, me):
    ragu = hub.call(me, "save_dish", **RAGU)["dish"]
    assert ragu["kcal"] == 1960 and ragu["per_100g"]["kcal"] == 98  # итог сложил сервер
    assert hub.call(me, "get_day_balance")["eaten"]["kcal"] == 0  # готовка — ещё не еда
    out = eat(hub, me, ragu, "p1", grams=300)
    meal = out["meal"]
    assert meal["kcal"] == 294 and meal["protein_g"] == 25.8 and meal["nutrients"] == {"fiber_g": 1.5}
    assert meal["items"][0]["grams"] == 120 and meal["items"][0]["note"] == "тушёная"
    assert out["day"]["eaten"]["kcal"] == 294 and "warning" not in out
    assert eat(hub, me, ragu, "p1", grams=300)["already_saved"]
    eat(hub, me, ragu, "p2", share=0.25)
    left = hub.call(me, "find_dishes", query="рагу")["batches"][0]["left"]
    assert left["grams"] == 1200 and left["share"] == 0.6 and left["kcal"] == 1176

    assert "Уточни" in eat(hub, me, ragu, "p3", grams=1300)["warning"]
    assert hub.call(me, "find_dishes") == {"regular": [], "batches": [], "finished_batches_hidden": 1}
    assert hub.call(me, "find_dishes", include_finished=True)["batches"][0]["finished"]


def test_same_name_batches_stay_apart(hub, me):
    old = hub.call(me, "save_dish", **{**RAGU, "cooked_on": BEFORE})["dish"]
    new = hub.call(me, "save_dish", **{**RAGU, "request_id": "b2", "items": [POTATO]})["dish"]
    assert [d["id"] for d in hub.call(me, "find_dishes", query="РАГУ")["batches"]] == [new["id"], old["id"]]
    cut = hub.call(me, "find_dishes", limit=1)
    assert len(cut["batches"]) == 1 and cut["more"] and "more" not in hub.call(me, "find_dishes", limit=2)
    assert eat(hub, me, old, "p1", grams=200)["meal"]["kcal"] == 196
    assert hub.call(me, "find_dishes")["batches"][0]["left"]["share"] == 1
    with pytest.raises(AssertionError, match="уже сохранено"):
        hub.call(me, "save_dish", **{**RAGU, "request_id": "b3"})
    with pytest.raises(AssertionError, match="приготовлено"):
        eat(hub, me, new, "p2", day=BEFORE, grams=100)


def test_fixing_batch_fixes_its_portions(hub, me):
    ragu = hub.call(me, "save_dish", **{**RAGU, "weight_g": None})["dish"]
    with pytest.raises(AssertionError, match="не указан вес"):
        eat(hub, me, ragu, "p1", grams=300)
    meal = eat(hub, me, ragu, "p1", share=0.5)["meal"]
    out = hub.call(me, "update_dish", dish_id=ragu["id"], items=[BEEF, POTATO, OIL], weight_g=2000)
    assert out["meals_recalculated"] == 1 and out["dish"]["kcal"] == 2140
    eat(hub, me, ragu, "p2", grams=500)
    # кастрюлю перевесили: граммы остаются, доля меняется
    hub.call(me, "update_dish", dish_id=ragu["id"], weight_g=2500)
    kcal = {m["id"]: m["kcal"] for m in hub.call(me, "find_meals")["meals"]}
    assert kcal.pop(meal["id"]) == 1070 and list(kcal.values()) == [428]
    assert hub.call(me, "find_dishes")["batches"][0]["left"]["share"] == 0.3


def test_regular_dish_keeps_history(hub, me):
    oats = hub.call(me, "save_dish", **OATS)["dish"]
    meal = eat(hub, me, oats, "p1", share=1)["meal"]
    assert meal["kcal"] == 400 and meal["name"] == "Мой завтрак"
    hub.call(me, "update_dish", dish_id=oats["id"], kcal=490, fat_g=20)
    assert hub.call(me, "find_meals")["meals"][0]["kcal"] == 400
    with pytest.raises(AssertionError, match="сохранённого блюда"):
        hub.call(me, "update_meal", meal_id=meal["id"], kcal=450)
    assert hub.call(me, "update_meal", meal_id=meal["id"], meal_type="breakfast")["meal"]["kcal"] == 400
    assert hub.call(me, "update_meal", meal_id=meal["id"], share=2)["meal"]["kcal"] == 980

    hub.call(me, "delete_dish", dish_id=oats["id"])
    left = hub.call(me, "find_meals")["meals"][0]
    assert left["kcal"] == 980 and "dish_id" not in left


@pytest.mark.parametrize("change,message", [
    ({"items": [{"name": "Мясо"}]}, "Укажи kcal"), ({"items": [{**BEEF, "kcal": "много"}]}, "число"),
    ({"kcal": 98, "protein_g": 8, "fat_g": 5, "carbs_g": 5}, "не на 100 г"),
    ({"weight_g": 100}, "900 ккал"), ({"cooked_on": str(TODAY + timedelta(days=2))}, "не наступил"),
])  # fmt: skip
def test_bad_dishes_are_refused(hub, me, change, message):
    with pytest.raises(AssertionError, match=message):
        hub.call(me, "save_dish", **{**RAGU, **change})
    assert hub.call(me, "find_dishes") == {"regular": [], "batches": []}


def test_dishes_are_private(hub, me):
    ragu = hub.call(me, "save_dish", **RAGU)["dish"]
    hub.call(me, "manage_access", action="add", email="friend@example.com")
    friend = hub.connect("friend@example.com", key=None)["access_token"]
    assert hub.call(friend, "find_dishes")["batches"] == []
    for tool, extra in (("update_dish", {"name": "x"}), ("delete_dish", {})):
        with pytest.raises(AssertionError, match="не найдено"):
            hub.call(friend, tool, dish_id=ragu["id"], **extra)
    with pytest.raises(AssertionError, match="не найдено"):
        eat(hub, friend, ragu, "p1", grams=100)


def test_diary_tells_what_was_eaten(hub, me):
    ragu = hub.call(me, "save_dish", **RAGU)["dish"]
    hub.call(me, "log_meal", request_id="m2", name="Йогурт", eaten_at=f"{YESTERDAY}T19:30", kcal=100, protein_g=10,
             fat_g=3, carbs_g=8, source="label", confidence="high", meal_type="snack",
             description="Йогурт из холодильника",
             items=[{"name": "Йогурт", "grams": 150, "brand": "Danone"}])  # fmt: skip
    hub.call(me, "log_dish", request_id="m1", dish_id=ragu["id"], eaten_at=f"{YESTERDAY}T13:10", grams=300)
    [day] = hub.call(me, "get_food_diary", start=YESTERDAY)["days"]
    lunch, snack = day["meals"]
    assert lunch["eaten_at"][11:16] == "13:10" and lunch["dish_grams"] == 300
    assert lunch["dish"] == {"kind": "batch", "name": "Рагу", "cooked_on": YESTERDAY}
    assert snack["items"][0]["brand"] == "Danone" and snack["description"] == "Йогурт из холодильника"
    assert day["total"]["kcal"] == 394
    assert hub.call(me, "get_food_diary", start=BEFORE)["days"] == []


def test_copy_and_old_database(hub, me, tmp_path):
    ragu = hub.call(me, "save_dish", **RAGU)["dish"]
    eat(hub, me, ragu, "p1", grams=300)
    user = hub.user()["id"]
    copy = backup.dump(hub.db, user)
    before = hub.call(me, "find_dishes"), hub.call(me, "find_meals")
    hub.db.run("DELETE FROM dishes")
    hub.db.run("DELETE FROM meals")
    assert backup.restore(hub.db, user, copy)["dishes"] == 1
    assert (hub.call(me, "find_dishes"), hub.call(me, "find_meals")) == before
    body = json.loads(gzip.decompress(copy))
    del body["dishes"]  # копия прежней версии
    assert backup.restore(hub.db, user, gzip.compress(json.dumps(body).encode()))["dishes"] == 0

    schema = SCHEMA
    for line in ("dish_id TEXT", "dish_grams REAL", "dish_share REAL", "meal_type TEXT", "description TEXT",
                 "created_at REAL"):  # fmt: skip
        schema = schema.replace(f"  {line},\n", "")
    old = sqlite3.connect(tmp_path / "old.db")
    old.executescript(schema.replace("CREATE TABLE IF NOT EXISTS dishes", "CREATE TABLE IF NOT EXISTS unused"))
    old.close()
    db = Database(tmp_path / "old.db", Fernet.generate_key().decode())
    assert db.all("SELECT dish_id, dish_grams, dish_share, meal_type, description, created_at FROM meals") == []
    assert db.all("SELECT description FROM dishes") == []

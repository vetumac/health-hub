"""Детский профиль: норма от родителя, раздельные дневники, доступ только к своему ребёнку."""

import gzip
import json
from datetime import UTC, datetime, timedelta

import pytest

from healthhub import backup

NOW = datetime.now(UTC)
KID = "kid@example.com"
MEAL = dict(request_id="r1", name="Гречка", eaten_at=NOW.strftime("%Y-%m-%dT00:00"), kcal=518, protein_g=42,
            fat_g=14, carbs_g=56, source="photo", confidence="medium")  # fmt: skip


@pytest.fixture
def parent(hub):
    token = hub.connect(key=None)["access_token"]
    hub.call(token, "manage_access", action="add", email=KID)
    return token


@pytest.fixture
def kid(hub, parent):
    """Обычный второй аккаунт с записями и дефицитом, который ещё не сделали детским."""
    token = hub.connect(KID, key=None)["access_token"]
    hub.call(token, "set_targets", daily_burn_kcal=2500, kcal_delta=-900, protein_g=90)
    yesterday = f"{(NOW - timedelta(days=1)).date()}T12:00"
    hub.call(token, "log_meal", **MEAL | {"request_id": "old", "eaten_at": yesterday})
    return token


@pytest.fixture
def linked(hub, parent, kid):
    hub.call(parent, "manage_child", action="link", child_email=" Kid@Example.com ")
    return kid


def test_existing_account_becomes_child_and_keeps_meals(hub, parent, linked):
    assert len(hub.call(linked, "find_meals")["meals"]) == 1
    day = hub.call(linked, "get_day_balance")
    # Прежний дефицит и прежние цели больше не действуют.
    assert day["norm"] == {"kcal": None, "protein_g": None, "fat_g": None, "carbs_g": None}
    assert "родитель" in day["problem"] and "remaining" not in day
    yesterday = hub.call(parent, "get_day_balance", day=str((NOW - timedelta(days=1)).date()), child=KID)
    assert yesterday["eaten"]["kcal"] == 518 and "balance_kcal" not in yesterday
    hub.call(parent, "set_child_norm", child_email=KID, norm_kcal=2000)
    again = hub.call(parent, "manage_child", action="link", child_email=KID)
    assert again["already_linked"] and again["children"][0]["norm"]["kcal"] == 2000


def test_child_and_parent_see_what_is_left(hub, parent, linked):
    hub.call(parent, "set_child_norm", child_email=KID, norm_kcal=2000, protein_g=100)
    mine = hub.call(linked, "log_meal", **MEAL)["day"]
    assert mine["remaining"]["kcal"] == 1482 and mine["remaining"]["protein_g"] == 58
    assert "burned" not in mine and "target" not in mine
    assert hub.call(parent, "get_day_balance", child=KID) == mine
    today = str(NOW.date())
    assert hub.call(parent, "get_food_diary", start=today, child=KID)["days"][0]["meals"][0]["name"] == "Гречка"
    # Свой дневник родителя пуст.
    assert hub.call(parent, "get_food_diary", start=today)["days"] == []
    assert hub.call(parent, "get_day_balance")["eaten"]["kcal"] == 0


def test_parent_keeps_the_diary_for_child(hub, parent, linked):
    meal = hub.call(parent, "log_meal", **MEAL, child=KID)["meal"]
    assert hub.call(linked, "find_meals")["meals"][0]["id"] == meal["id"]
    assert hub.call(parent, "find_meals")["meals"] == []
    with pytest.raises(AssertionError, match="не найдена"):
        hub.call(parent, "delete_meal", meal_id=meal["id"])
    hub.call(parent, "update_meal", meal_id=meal["id"], name="Каша", child=KID)
    assert hub.call(parent, "delete_meal", meal_id=meal["id"], child=KID)["deleted"]["name"] == "Каша"


def test_child_cannot_change_norm(hub, parent, linked):
    hub.call(parent, "set_child_norm", child_email=KID, norm_kcal=2000)
    for change in ({"kcal_delta": -500}, {"daily_burn_kcal": 900}, {"protein_g": 0}, {"carbs_from_remaining": True}):
        with pytest.raises(AssertionError, match="только родитель"):
            hub.call(linked, "set_targets", **change)
    with pytest.raises(AssertionError, match="детский профиль"):
        hub.call(linked, "estimate_daily_burn", sex="male", age=18, height_cm=170, weight_kg=60, activity="light")
    with pytest.raises(AssertionError, match="не привязан"):
        hub.call(linked, "set_child_norm", child_email=KID, norm_kcal=3000)
    with pytest.raises(AssertionError, match="только владелец"):
        hub.call(linked, "manage_child", action="unlink", child_email=KID)
    with pytest.raises(AssertionError, match="может родитель"):
        hub.call(linked, "delete_my_data", confirm_email=KID)
    assert hub.call(linked, "set_targets", timezone="Europe/Madrid")["timezone"] == "Europe/Madrid"
    assert hub.call(linked, "get_day_balance")["norm"]["kcal"] == 2000


def test_watch_does_not_change_child_norm(hub, parent, linked):
    hub.call(parent, "set_child_norm", child_email=KID, norm_kcal=2000)
    hub.db.put_daily(hub.user(KID)["id"], "summary", str(NOW.date()),
                     {"calories": {"burnedResting": 1500, "burnedActive": 900}})  # fmt: skip
    assert hub.call(linked, "get_day_balance")["remaining"]["kcal"] == 2000


def test_only_linked_accounts_are_visible(hub, parent, kid):
    """Пока аккаунт не привязан, владелец его не видит, а остальные не видят и привязанный."""
    for tool, extra in (("get_day_balance", {}), ("find_meals", {}), ("get_food_diary", {"start": str(NOW.date())}),
                        ("get_period_summary", {"start": "2026-01-01", "end": "2026-01-02"}),
                        ("log_meal", MEAL), ("delete_meal", {"meal_id": "x"}), ("update_meal", {"meal_id": "x"}),
                        ("delete_my_data", {"confirm_email": KID})):  # fmt: skip
        with pytest.raises(AssertionError, match="не привязан"):
            hub.call(parent, tool, **extra, child=KID)
    hub.call(parent, "manage_child", action="link", child_email=KID)
    hub.call(parent, "manage_access", action="add", email="friend@example.com")
    friend = hub.connect("friend@example.com", key=None)["access_token"]
    with pytest.raises(AssertionError, match="не привязан"):
        hub.call(friend, "get_day_balance", child=KID)
    with pytest.raises(AssertionError, match="не привязан"):
        hub.call(kid, "get_day_balance", child="owner@example.com")


def test_link_needs_an_existing_other_account(hub, parent):
    with pytest.raises(AssertionError, match="ещё нет"):
        hub.call(parent, "manage_child", action="link", child_email=KID)
    with pytest.raises(AssertionError, match="Свой аккаунт"):
        hub.call(parent, "manage_child", action="link", child_email="owner@example.com")


def test_unlink_closes_access(hub, parent, linked):
    hub.call(parent, "manage_child", action="unlink", child_email=KID)
    with pytest.raises(AssertionError, match="не привязан"):
        hub.call(parent, "get_day_balance", child=KID)
    assert hub.call(linked, "set_targets", daily_burn_kcal=2200)["target"]["daily_burn_kcal"] == 2200


def test_child_period_has_no_deficit_or_weight(hub, parent, linked):
    yesterday = str((NOW - timedelta(days=1)).date())
    hub.call(linked, "log_weight", weight_kg=40, day=yesterday)
    out = hub.call(parent, "get_period_summary", start=yesterday, end=yesterday, child=KID)
    assert out["daily"] == [{"day": yesterday, "eaten_kcal": 518, "norm_kcal": None}]
    assert out["average"]["kcal"] == 518
    assert not {"real_spend_estimate", "weight_trend_kg_per_week"} & set(out)


def test_child_knows_who_is_linked(hub, parent, linked):
    assert hub.call(linked, "connection_status")["child_profile"]["parent"] == "owner@example.com"
    assert hub.call(parent, "connection_status")["children"] == [KID]
    page = hub.begin(KID).text
    assert "детский профиль" in page and "owner@example.com" in page
    assert "детский профиль" not in hub.begin("owner@example.com").text


def test_parent_deletes_child_data_first(hub, parent, linked):
    with pytest.raises(AssertionError, match="Сначала"):
        hub.call(parent, "delete_my_data", confirm_email="owner@example.com")
    with pytest.raises(AssertionError, match="не совпадает"):
        hub.call(parent, "delete_my_data", confirm_email="owner@example.com", child=KID)
    hub.call(parent, "delete_my_data", confirm_email=KID, child=KID)
    assert hub.user(KID) is None and hub.user() is not None


def test_norm_is_in_the_copy(hub, parent, linked):
    hub.call(parent, "set_child_norm", child_email=KID, norm_kcal=2000)
    user_id = hub.user(KID)["id"]
    copy = backup.dump(hub.db, user_id)
    assert json.loads(gzip.decompress(copy))["targets"][-1]["norm_kcal"] == 2000
    hub.db.run("DELETE FROM targets WHERE user_id = ?", user_id)
    backup.restore(hub.db, user_id, copy)
    assert hub.call(linked, "get_day_balance")["norm"]["kcal"] == 2000

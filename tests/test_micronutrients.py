import gzip
import json
from datetime import UTC, datetime, timedelta

import pytest

from healthhub import backup, micronutrients
from healthhub.nutrition import NUTRIENTS

TODAY = datetime.now(UTC).date()
YESTERDAY = str(TODAY - timedelta(days=1))
MEAL = dict(request_id="r1", name="Гречка", eaten_at=f"{YESTERDAY}T12:00", kcal=500, protein_g=40, fat_g=14,
            carbs_g=54, source="photo", confidence="medium")  # fmt: skip
PILL = dict(request_id="s1", name="Витамин D3", unit="капсула", nutrients={"vitamin_d_mcg": 50}, daily_amount=1)


@pytest.fixture
def access(hub):
    return hub.connect(key=None)["access_token"]


def report(hub, access, **period):
    return hub.call(access, "get_nutrient_report", **(period or {"start": YESTERDAY}))


def test_norms_match_official_table():
    assert set(micronutrients.NORMS) | set(micronutrients.LIMITS) <= set(NUTRIENTS)
    man, woman = micronutrients.norms("male", 40), micronutrients.norms("female", 40)
    assert (man["iron_mg"], woman["iron_mg"], man["magnesium_mg"], woman["vitamin_a_mcg"]) == (8, 18, 420, 700)
    assert micronutrients.norms("male", 25)["magnesium_mg"] == 400
    older = micronutrients.norms("female", 75)
    assert (older["iron_mg"], older["calcium_mg"], older["vitamin_d_mcg"], older["fiber_g"]) == (8, 1200, 20, 21)
    assert micronutrients.norms("male", 60)["calcium_mg"] == 1000


def test_food_and_supplements_against_norms(hub, access):
    hub.call(access, "set_nutrient_norms", sex="male", birth_year=TODAY.year - 40)
    hub.call(access, "log_meal", **MEAL, nutrients={"iron_mg": 4, "vitamin_d_mcg": 1, "vitamin_c_mg": 90})
    hub.call(access, "log_meal", **{**MEAL, "request_id": "r2"}, nutrients={"iron_mg": 2, "vitamin_d_mcg": 1})
    pill = hub.call(access, "save_supplement", **PILL)["supplement"]
    before = report(hub, access)
    assert before["per_day"]["vitamin_d_mcg"]["percent"] == 13  # сохранённая, но не принятая добавка не считается
    taken = hub.call(access, "log_supplements", request_id="t1", taken=[{"supplement_id": pill["id"]}],
                     taken_at=f"{YESTERDAY}T09:00")  # fmt: skip
    assert taken["intakes"][0]["amount"] == 1 and "above_limit" not in taken

    out = report(hub, access)
    vitamin_d = out["per_day"]["vitamin_d_mcg"]
    assert (vitamin_d["from_food"], vitamin_d["from_supplements"], vitamin_d["total"]) == (2, 50, 52)
    assert out["per_day"]["iron_mg"]["percent"] == 75
    assert out["summary"]["low"] == ["iron_mg"]
    assert set(out["summary"]["enough"]) == {"vitamin_d_mcg", "vitamin_c_mg"}
    # о магнии в записях ничего нет: это «неизвестно», а не «не хватает»
    assert "magnesium_mg" in out["summary"]["not_enough_data"]
    assert out["meals_with_gaps_total"] == 2


def test_period_counts_only_finished_days_with_food(hub, access):
    hub.call(access, "set_nutrient_norms", sex="female", birth_year=TODAY.year - 40)
    pill = hub.call(access, "save_supplement", **PILL)["supplement"]["id"]
    for back, iron in ((0, 100), (1, 10), (3, 20)):
        day = TODAY - timedelta(days=back)
        hub.call(access, "log_meal", **{**MEAL, "request_id": f"d{back}", "eaten_at": f"{day}T00:00"},
                 nutrients={"iron_mg": iron})  # fmt: skip
    for back in (1, 2):
        hub.call(access, "log_supplements", request_id=f"t{back}", taken=[{"supplement_id": pill}],
                 taken_at=f"{TODAY - timedelta(days=back)}T00:00")  # fmt: skip
    out = report(hub, access, start=str(TODAY - timedelta(days=5)), end=str(TODAY))
    assert out["days_counted"] == 2 and out["per_day"]["iron_mg"]["total"] == 15
    assert out["per_day"]["vitamin_d_mcg"]["from_supplements"] == 25
    assert hub.call(access, "get_nutrient_report") | {"from": 0} == out | {"from": 0}  # по умолчанию неделя
    today = report(hub, access, start=str(TODAY))
    assert today["status"] == "in_progress" and "low" not in today["summary"]


def test_limits(hub, access):
    pill = hub.call(access, "save_supplement", request_id="s", name="Комплекс", unit="таблетка",
                    nutrients={"zinc_mg": 20, "magnesium_mg": 200})["supplement"]["id"]  # fmt: skip
    hub.call(access, "log_meal", **MEAL, nutrients={"zinc_mg": 10, "magnesium_mg": 400})
    first = hub.call(access, "log_supplements", request_id="t1", taken=[{"supplement_id": pill}],
                     taken_at=f"{YESTERDAY}T09:00")  # fmt: skip
    assert set(first["above_limit"]) == {"zinc_mg"}  # предел магния касается только добавок
    second = hub.call(access, "log_supplements", request_id="t2", taken=[{"supplement_id": pill, "amount": 1}],
                      taken_at=f"{YESTERDAY}T19:00")  # fmt: skip
    assert set(second["above_limit"]) == {"zinc_mg", "magnesium_mg"}


def test_supplement_list_repeat_and_corrections(hub, access):
    pill = hub.call(access, "save_supplement", **PILL)["supplement"]["id"]
    assert hub.call(access, "save_supplement", **PILL)["already_saved"]
    with pytest.raises(AssertionError, match="уже сохранено"):
        hub.call(access, "save_supplement", **{**PILL, "request_id": "s2"})
    assert hub.call(access, "get_supplements")["daily_not_logged_today"] == ["Витамин D3"]
    for repeat in (False, True):
        out = hub.call(access, "log_supplements", request_id="t", taken=[{"supplement_id": pill, "amount": 2}])
        assert out["already_saved"] is repeat and len(out["intakes"]) == 1
    listed = hub.call(access, "get_supplements")
    assert listed["daily_not_logged_today"] == [] and len(listed["intakes"]) == 1

    # состав исправлен — прошлые приёмы считаются по-новому
    hub.call(access, "update_supplement", supplement_id=pill, nutrients={"vitamin_d_mcg": 25})
    assert report(hub, access, start=str(TODAY))["per_day"]["vitamin_d_mcg"]["total"] == 50
    hub.call(access, "update_supplement", supplement_id=pill, stopped=True)
    assert hub.call(access, "get_supplements")["supplements"] == []
    hub.call(access, "delete_supplement_intake", intake_id=listed["intakes"][0]["id"])
    assert "problem" in report(hub, access, start=str(TODAY))


def test_failed_intake_saves_nothing(hub, access):
    pill = hub.call(access, "save_supplement", **PILL)["supplement"]["id"]
    with pytest.raises(AssertionError, match="не найдена"):
        hub.call(access, "log_supplements", request_id="t", taken=[{"supplement_id": pill}, {"supplement_id": "x"}])
    assert hub.call(access, "get_supplements")["intakes"] == []
    for bad, message in (({"nutrients": {"d3": 1}}, "Неизвестные"), ({"nutrients": {}}, "состав")):
        with pytest.raises(AssertionError, match=message):
            hub.call(access, "save_supplement", **{**PILL, "request_id": "z", "name": "Z", **bad})


def test_people_and_profiles(hub, access):
    pill = hub.call(access, "save_supplement", **PILL)["supplement"]["id"]
    hub.call(access, "log_meal", **MEAL, nutrients={"iron_mg": 4})
    assert "set_nutrient_norms" in report(hub, access)["problem"]
    hub.call(access, "set_nutrient_norms", goals={"iron_mg": 5})
    assert report(hub, access)["per_day"]["iron_mg"]["norm_is_personal"]
    hub.call(access, "set_nutrient_norms", goals={"iron_mg": 0}, birth_year=TODAY.year - 15, sex="male")
    assert "norm" not in report(hub, access)["per_day"]["iron_mg"]

    hub.call(access, "manage_access", action="add", email="kid@example.com")
    kid = hub.connect("kid@example.com", key=None)["access_token"]
    with pytest.raises(AssertionError, match="не найдена"):
        hub.call(kid, "log_supplements", request_id="t", taken=[{"supplement_id": pill}])
    hub.call(access, "manage_child", action="link", child_email="kid@example.com")
    hub.call(access, "log_meal", **MEAL, nutrients={"iron_mg": 60}, child="kid@example.com")
    seen = report(hub, access, start=YESTERDAY, child="kid@example.com")
    assert seen["per_day"]["iron_mg"]["total"] == 60 and "педиатра" in seen["problem"]
    assert not any(seen["summary"].values())
    with pytest.raises(AssertionError, match="детский"):
        hub.call(kid, "set_nutrient_norms", sex="male", birth_year=1980)


def test_backup_keeps_supplements(hub, access):
    hub.call(access, "set_nutrient_norms", sex="male", birth_year=1985)
    pill = hub.call(access, "save_supplement", **PILL)["supplement"]["id"]
    hub.call(access, "log_supplements", request_id="t", taken=[{"supplement_id": pill}])
    user, copy = hub.user()["id"], backup.dump(hub.db, hub.user()["id"])
    before = hub.call(access, "get_supplements")
    for _ in range(2):  # и поверх имеющихся данных, и на пустое место
        backup.restore(hub.db, user, copy)
        assert hub.call(access, "get_supplements") == before
        assert micronutrients.profile(hub.db, user)["birth_year"] == 1985
        for table in ("supplements", "supplement_intakes", "nutrient_profiles"):
            hub.db.run(f"DELETE FROM {table}")
    old = json.loads(gzip.decompress(copy))
    for table in ("supplements", "supplement_intakes", "nutrient_profiles"):
        del old[table]
    assert backup.restore(hub.db, user, gzip.compress(json.dumps(old).encode()))["supplements"] == 0

import io
import json
import struct
import time
import zipfile
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest

from healthhub.archive import Loader
from healthhub.fit import EPOCH, BadFit, messages

DAY = date(2026, 3, 10)
MIDNIGHT = int(datetime(2026, 3, 9, 22, tzinfo=UTC).timestamp()) - EPOCH  # полночь в поясе UTC+2
CODES = {"B": 0x02, "h": 0x83, "H": 0x84, "I": 0x86}


def fit(*rows, developer=b""):
    """Файл часов: записи вида (номер, {поле: (тип, значение)}), перед каждой её описание."""
    body = b""
    for number, fields in rows:
        body += bytes([0x60 if developer else 0x40, 0, 0]) + struct.pack("<HB", number, len(fields))
        for name, (kind, _) in fields.items():
            body += bytes([name, struct.calcsize(kind), CODES[kind]])
        if developer:
            body += bytes([1, 0, len(developer), 0])
        body += b"\0" + b"".join(struct.pack("<" + kind, value) for kind, value in fields.values()) + developer
    return struct.pack("<BBHI4s", 12, 16, 0, len(body), b".FIT") + body + b"\0\0"


def pulse(at, bpm):
    return 55, {26: ("H", at & 0xFFFF), 27: ("B", bpm)}


def garmin_time(at):
    return datetime.fromtimestamp(at + EPOCH, UTC).strftime("%Y-%m-%dT%H:%M:%S.0")


def summary(day, start):
    return {"calendarDate": str(day), "wellnessStartTimeGmt": garmin_time(start),
            "wellnessEndTimeGmt": garmin_time(start + 86_400), "maxHeartRate": 120, "restingHeartRate": 50,
            "bodyBattery": {"chargedValue": 60, "drainedValue": 40}}  # fmt: skip


def archive(*fits, days=None, **files):
    inner, outer = io.BytesIO(), io.BytesIO()
    with zipfile.ZipFile(inner, "w") as z:
        for i, content in enumerate(fits):
            z.writestr(f"me@example.com_{i}.fit", content)
    root = "DI_CONNECT/DI-Connect"
    with zipfile.ZipFile(outer, "w") as z:
        z.writestr(f"{root}-Aggregator/UDSFile_a_b.json", json.dumps(days or [summary(DAY, MIDNIGHT)]))
        z.writestr(f"{root}-Uploaded-Files/UploadedFiles_0-_Part1.zip", inner.getvalue())
        for name, body in files.items():
            z.writestr(f"{root}-Other/{name}.json", json.dumps(body))
    return outer.getvalue()


def link(hub, access):
    return hub.call(access, "import_garmin_archive")["url"].removeprefix("https://hub.test")


def load(hub, access, content):
    url = link(hub, access)
    assert hub.client.get(url).status_code == 200
    sent = hub.client.put(url, content=content)
    assert sent.status_code == 202, sent.text
    for _ in range(200):
        status = hub.call(access, "connection_status")["garmin_archive"]
        if status["state"] != "loading":
            return status
        time.sleep(0.02)
    raise AssertionError("архив не загрузился")


def read(hub, access, kind, day=DAY):
    return hub.call(access, "get_health_data", kind=kind, start=str(day), end=str(day))["days"].get(str(day))


def night():
    start = MIDNIGHT + 3600
    levels = [(start + 600, 2), (start + 1800, 3), (start + 2400, 4), (start + 2700, 1)]
    events = [(21, {253: ("I", start), 0: ("B", 74), 1: ("B", 0)})]
    row = {"calendarDate": str(DAY), "sleepStartTimestampGMT": garmin_time(start),
           "sleepEndTimestampGMT": garmin_time(start + 2700)}  # fmt: skip
    return fit(*events, *((275, {253: ("I", t), 0: ("B", s)}) for t, s in levels)), row


def test_archive_fills_everything_api_lacks(hub):
    access = hub.connect()["access_token"]
    sleep, sleep_row = night()
    watch = fit(
        (55, {253: ("I", MIDNIGHT - 60), 27: ("B", 70)}),  # ещё вчера
        pulse(MIDNIGHT, 61),
        pulse(MIDNIGHT + 60, 255),  # часы сняты
        pulse(MIDNIGHT + 60_000, 90),
        (227, {1: ("I", MIDNIGHT + 180), 0: ("h", 33), 3: ("B", 80)}),
        (227, {1: ("I", MIDNIGHT + 360), 0: ("h", -2), 3: ("B", 127)}),
        (297, {253: ("I", MIDNIGHT + 60), 0: ("H", 1450)}),
    )
    status = load(hub, access, archive(
        watch, watch, sleep, b"broken", fit((0, {0: ("B", 4)})),
        sleepData=[sleep_row],
        x_nutritionLogs=[{"calendarDate": str(DAY), "mfpCalorie": {"calorie": 2100, "calorieGoal": 2300}},
                         {"calendarDate": "2026-03-11", "mfpCalorie": {"calorie": 0}}],
        HydrationLogFile_a_b=[{"calendarDate": str(DAY), "timestampLocal": "2026-03-10T09:00:00.0", "valueInML": 250}],
        x_personalRecord=[{"personalRecords": [{"value": 1}]}],
        x_1_summarizedActivities=[{"summarizedActivitiesExport": [{"activityId": 987654321}]}],
    ))  # fmt: skip
    assert status["state"] == "done" and status["damaged_files"] == 1
    assert status["activities_missing"] == status["activities_in_archive"] == 1
    assert status["added"]["heart_rate"] == {"records": 1, "from": str(DAY), "to": str(DAY)}

    ms = (MIDNIGHT + EPOCH) * 1000
    heart = read(hub, access, "heart_rate")
    assert heart["heartRateValues"] == [[ms, 61], [ms + 60_000_000, 90]] and heart["restingHeartRate"] == 50
    assert read(hub, access, "body_battery_detail")["bodyBatteryValuesArray"] == [[ms + 180_000, 80]]
    assert read(hub, access, "stress_detail")["stressValuesArray"] == [[ms + 180_000, 33], [ms + 360_000, -2]]
    assert read(hub, access, "respiration")["respirationValuesArray"] == [[ms + 60_000, 14.5]]
    levels = read(hub, access, "sleep_detail")["sleepLevels"]
    assert [x["activityLevel"] for x in levels] == [1, 0, 2, 3]
    assert levels[0]["startGMT"] == sleep_row["sleepStartTimestampGMT"]
    assert levels[-1]["endGMT"] == sleep_row["sleepEndTimestampGMT"]
    assert read(hub, access, "nutrition_daily")["kcal"] == 2100
    assert read(hub, access, "nutrition_daily", date(2026, 3, 11)) is None
    assert read(hub, access, "hydration_log")[0]["valueInML"] == 250
    now = str(datetime.now(UTC).date())
    assert hub.call(access, "get_health_data", kind="personal_records", start=now, end=now)["days"]
    assert not list(hub.config.data_dir.glob("archives/*"))


def test_water_on_the_edge_of_two_files_is_not_doubled(hub):
    access = hub.connect()["access_token"]
    glass = {"calendarDate": str(DAY), "timestampLocal": "2026-03-10T00:00:00.0", "valueInML": 250}
    first, second = {**glass, "uuid": {"uuid": "a"}}, {**glass, "uuid": {"uuid": "b"}}
    load(hub, access, archive(HydrationLogFile_a_b=[first, second], HydrationLogFile_b_c=[first]))
    assert len(read(hub, access, "hydration_log")) == 2


def test_api_data_wins_and_second_load_changes_nothing(hub):
    access, user_id = hub.connect()["access_token"], hub.user()["id"]
    other, start = DAY + timedelta(days=1), MIDNIGHT + 86_400
    hub.db.put_detail(user_id, "heart_rate", str(DAY), str(DAY), {"heartRateValues": [[1, 60]]})
    hub.db.put_detail(user_id, "body_battery", str(DAY), str(DAY), {"charged": 77, "bodyBatteryValuesArray": [[1, 5]]})
    hub.db.put_detail(user_id, "heart_rate", str(other), str(other), None)  # спрашивали, Garmin ответил пусто
    content = archive(
        fit((55, {253: ("I", MIDNIGHT + 60), 27: ("B", 90)}), (55, {253: ("I", start + 60), 27: ("B", 91)}),
            (227, {1: ("I", MIDNIGHT + 60), 3: ("B", 80)})),
        days=[summary(DAY, MIDNIGHT), summary(other, start)],
    )  # fmt: skip
    assert load(hub, access, content)["added"]["heart_rate"]["from"] == str(other)
    assert read(hub, access, "heart_rate")["heartRateValues"] == [[1, 60]]
    assert read(hub, access, "heart_rate", other)["heartRateValues"][0][1] == 91
    # Редкие точки из API остаются как есть, частый ряд лежит рядом.
    assert read(hub, access, "body_battery") == {"charged": 77, "bodyBatteryValuesArray": [[1, 5]]}
    assert read(hub, access, "body_battery_detail")["bodyBatteryValuesArray"][0][1] == 80
    assert load(hub, access, content)["added"] == {}


@pytest.mark.parametrize("key", ["good-key", None])
def test_fresh_days_are_left_to_api(hub, key):
    access = hub.connect(key=key)["access_token"]
    day = datetime.now(UTC).date() - timedelta(days=1)
    start = int(datetime(day.year, day.month, day.day, tzinfo=UTC).timestamp()) - EPOCH
    load(hub, access, archive(fit((55, {253: ("I", start + 60), 27: ("B", 90)})), days=[summary(day, start)]))
    assert bool(read(hub, access, "heart_rate", day)) is (key is None)


def test_wrong_file_and_links(hub):
    access = hub.connect()["access_token"]
    assert "Это не ZIP" in load(hub, access, b"not a zip")["error"]
    other = io.BytesIO()
    with zipfile.ZipFile(other, "w") as z:
        z.writestr("a.txt", "x")
    assert "не полный архив" in load(hub, access, other.getvalue())["error"]
    for bad in ("/garmin/archive", "/garmin/archive?id=x"):
        assert hub.client.get(bad).status_code == 400
        assert hub.client.put(bad, content=b"x").status_code == 403
    # Ссылка на ввод ключа для загрузки архива не годится.
    key = hub.call(access, "connect_garmin")["url"].split("id=")[1]
    assert hub.client.put(f"/garmin/archive?id={key}", content=b"x").status_code == 403


def test_second_upload_waits_for_first(hub):
    access = hub.connect()["access_token"]
    hub.app.state.archives.busy.add(hub.user()["id"])
    url = link(hub, access)
    assert hub.client.put(url, content=b"x").status_code == 409
    assert hub.client.get(url, headers={"Accept": "application/json"}).json()["state"] == "loading"
    hub.app.state.archives.busy.clear()


def test_short_time_overflows(tmp_path):
    file = fit((55, {253: ("I", 0x1FFF0)}), pulse(0x20010, 60), pulse(0x20020, 61))
    db = SimpleNamespace(user=lambda _: {"garmin_key": None, "timezone": "UTC"})
    path = tmp_path / "a.zip"
    path.write_bytes(archive())
    loader = Loader(db, "u", path)
    loader._read_fit(file)
    assert list(loader.series["heart_rate"].at) == [0x20010, 0x20020]


def test_fit_skips_developer_fields_and_rejects_garbage():
    row = (55, {253: ("I", 1000), 27: ("B", 60)})
    assert list(messages(fit(row, row, developer=b"abc"), {55})) == [(55, {253: 1000, 27: 60})] * 2
    assert list(messages(fit(row), {227})) == []
    for bad in (b"", b"x" * 40, fit(row)[:-6]):
        with pytest.raises(BadFit):
            list(messages(bad, {55}))

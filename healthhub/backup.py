"""Копия всех данных человека на его собственный Google Диск и восстановление из неё."""

import gzip
import io
import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .balance import today
from .db import Database, unpack
from .google import FOLDER_TYPE, Google, GoogleError

FORMAT = 1
TABLES = {
    "targets": ("from_day", "kcal_delta", "protein_g", "fat_g", "carbs_g", "active_factor", "daily_burn_kcal",
                "norm_kcal"),
    "meals": ("id", "request_id", "eaten_at", "day", "name", "kcal", "protein_g", "fat_g", "carbs_g",
              "alcohol_g", "nutrients", "items", "source", "confidence", "note", "updated_at",
              "dish_id", "dish_grams", "dish_share", "meal_type", "description", "created_at"),
    "dishes": ("id", "request_id", "kind", "name", "cooked_on", "weight_g", "kcal", "protein_g", "fat_g", "carbs_g",
               "alcohol_g", "nutrients", "items", "source", "confidence", "note", "description", "finished",
               "updated_at"),
    "supplements": ("id", "request_id", "name", "brand", "unit", "nutrients", "other", "daily_amount", "note",
                    "stopped", "updated_at"),
    "supplement_intakes": ("id", "request_id", "supplement_id", "taken_at", "day", "amount", "updated_at"),
    "nutrient_profiles": ("sex", "birth_year", "goals"),
    "garmin_daily": ("kind", "day", "payload", "fetched_at"),
    "activities": ("id", "day", "payload"),
}  # fmt: skip
PREFIX, SUFFIX = "health-hub-", ".json.gz"
DETAIL_PREFIX, DETAIL_SUFFIX = "garmin-detail-", ".jsonl.gz"
MONTHS_PER_RUN = 24
KEEP_DAILY = 14
FIT_PER_RUN = 100


def fit_path(data_dir: Path, user_id: str, activity_id: int) -> Path:
    return data_dir / "fit" / user_id / f"{activity_id}.zip"


def dump(db: Database, user_id: str) -> bytes:
    """Данные без ключей и токенов: копия на Диске не даёт доступа ни к Garmin, ни к Google."""
    body: dict[str, Any] = {"format": FORMAT, "created_at": datetime.now(UTC).isoformat()}
    for table, columns in TABLES.items():
        body[table] = db.all(f"SELECT {', '.join(columns)} FROM {table} WHERE user_id = ?", user_id)
    return gzip.compress(json.dumps(body, ensure_ascii=False).encode())


def dump_month(db: Database, user_id: str, month: str) -> bytes:
    """Объёмные ряды Garmin за месяц, по записи в строке: вместе они не поместились бы в память."""
    buffer = io.BytesIO()
    with gzip.open(buffer, "wt", encoding="utf-8") as out:
        keys = db.all("SELECT kind, key, day FROM garmin_detail WHERE user_id = ? AND day LIKE ? "
                      "AND payload IS NOT NULL ORDER BY day, kind", user_id, f"{month}-%")  # fmt: skip
        for k in keys:
            row = db.one("SELECT payload FROM garmin_detail WHERE user_id = ? AND kind = ? AND key = ?",
                         user_id, k["kind"], k["key"])  # fmt: skip
            if row and row["payload"]:
                out.write(json.dumps({**k, "payload": unpack(row["payload"])}, ensure_ascii=False) + "\n")
    return buffer.getvalue()


def restore_month(db: Database, user_id: str, content: bytes) -> dict[str, int]:
    count = 0
    with db.transaction(), gzip.open(io.BytesIO(content), "rt", encoding="utf-8") as lines:
        for line in lines:
            row = json.loads(line)
            db.put_detail(user_id, row["kind"], row["key"], row["day"], row["payload"])
            count += 1
    return {"garmin_detail": count}


async def _upload_months(
    db: Database, google: Google, token: str, folder: str, files: list[dict[str, Any]], user_id: str
) -> int:
    """Загрузить месяцы, в которых с прошлой копии появились новые подробные данные."""
    months = db.all(
        "SELECT substr(d.day, 1, 7) AS month, MAX(d.changed_at) AS changed, "
        "(SELECT uploaded_at FROM detail_copies c WHERE c.user_id = d.user_id AND c.month = substr(d.day, 1, 7)) "
        "AS uploaded FROM garmin_detail d WHERE d.user_id = ? AND d.payload IS NOT NULL GROUP BY month "
        "HAVING uploaded IS NULL OR changed > uploaded ORDER BY month DESC LIMIT ?",
        user_id, MONTHS_PER_RUN,
    )  # fmt: skip
    existing = {f["name"]: f["id"] for f in files}
    for row in months:
        started = time.time()
        name = f"{DETAIL_PREFIX}{row['month']}{DETAIL_SUFFIX}"
        content = dump_month(db, user_id, row["month"])
        await google.upload(token, folder, name, content, "application/gzip", existing.get(name))
        db.run("INSERT OR REPLACE INTO detail_copies (user_id, month, uploaded_at) VALUES (?, ?, ?)",
               user_id, row["month"], started)  # fmt: skip
    return len(months)


def restore(db: Database, user_id: str, content: bytes) -> dict[str, int]:
    """Дополнить базу данными из копии. Записи с теми же ключами заменяются."""
    with gzip.open(io.BytesIO(content), "rt", encoding="utf-8") as lines:
        if lines.read(9).startswith('{"kind":'):
            return restore_month(db, user_id, content)
    body = json.loads(gzip.decompress(content))
    if body.get("format") != FORMAT:
        raise ValueError("Неизвестный формат копии")
    counts = {}
    with db.transaction():
        for table, columns in TABLES.items():
            rows = body.get(table, [])  # в копиях прежних версий нет новых таблиц
            for row in rows:
                if table == "garmin_daily" and row["kind"] == "heart_rate":  # так ряд пульса лежал в старых копиях
                    db.put_detail(user_id, row["kind"], row["day"], row["day"], json.loads(row["payload"]))
                    continue
                if table in ("meals", "dishes", "supplements", "supplement_intakes"):
                    owner = db.one(f"SELECT user_id FROM {table} WHERE id = ?", row["id"])
                    if owner and owner["user_id"] != user_id:
                        raise ValueError("Копия принадлежит другому человеку")
                db.run(
                    f"INSERT OR REPLACE INTO {table} (user_id, {', '.join(columns)}) "
                    f"VALUES ({', '.join('?' * (len(columns) + 1))})",
                    user_id, *(row.get(c) for c in columns),
                )  # fmt: skip
            counts[table] = len(rows)
    return counts


def expired(files: list[dict[str, Any]], day: str) -> list[dict[str, Any]]:
    """Старые копии: храним 14 последних дней и первую копию каждого месяца."""
    copies = sorted(
        (f for f in files if f["name"].startswith(PREFIX) and f["name"].endswith(SUFFIX)),
        key=lambda f: f["name"],
    )
    edge = (datetime.fromisoformat(day) - timedelta(days=KEEP_DAILY)).date().isoformat()
    months: set[str] = set()
    old = []
    for copy in copies:
        copied = copy["name"].removeprefix(PREFIX).removesuffix(SUFFIX)
        first_of_month = copied[:7] not in months
        months.add(copied[:7])
        if copied < edge and not first_of_month:
            old.append(copy)
    return old


async def run(db: Database, google: Google, data_dir: Path, user_id: str) -> dict[str, Any]:
    user = db.user(user_id)
    if user is None or not user["google_refresh"]:
        raise GoogleError(
            "Нет доступа к Google Диску. Переподключите Health Hub в своём чате и разрешите доступ к Диску"
        )
    try:
        token = await google.access_token(db.decrypt(user["google_refresh"]))
        folder = await google.ensure_folder(token, user["drive_folder"], "Health Hub", None)
        fit_folder = await google.ensure_folder(token, user["drive_fit_folder"], "FIT", folder)
        if folder != user["drive_folder"] or fit_folder != user["drive_fit_folder"]:
            db.update_user(user_id, drive_folder=folder, drive_fit_folder=fit_folder)
            db.run("UPDATE activities SET fit_drive_id = NULL WHERE user_id = ?", user_id)
            db.run("DELETE FROM detail_copies WHERE user_id = ?", user_id)

        day = today(user).isoformat()
        name = f"{PREFIX}{day}{SUFFIX}"
        files = [f for f in await google.list_files(token, folder) if f["mimeType"] != FOLDER_TYPE]
        same = next((f["id"] for f in files if f["name"] == name), None)
        content = dump(db, user_id)
        await google.upload(token, folder, name, content, "application/gzip", same)
        for copy in expired(files, day):
            await google.delete(token, copy["id"])

        months = await _upload_months(db, google, token, folder, files, user_id)
        pending = db.all(
            "SELECT id FROM activities WHERE user_id = ? AND fit_state = 'saved' AND fit_drive_id IS NULL "
            "ORDER BY day LIMIT ?", user_id, FIT_PER_RUN,
        )  # fmt: skip
        uploaded = 0
        for row in pending:
            path = fit_path(data_dir, user_id, row["id"])
            if path.exists():
                file_id = await google.upload(token, fit_folder, path.name, path.read_bytes(), "application/zip")
                db.run("UPDATE activities SET fit_drive_id = ? WHERE user_id = ? AND id = ?",
                       file_id, user_id, row["id"])  # fmt: skip
                uploaded += 1
    except GoogleError as e:
        db.update_user(user_id, backup_error=str(e), backup_retry_at=time.time() + 3600)
        raise
    db.update_user(user_id, last_backup_day=day, last_backup_at=time.time(), backup_error=None)
    return {"file": name, "size_kb": round(len(content) / 1024), "detail_months_uploaded": months,
            "fit_files_uploaded": uploaded}  # fmt: skip

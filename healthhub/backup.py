"""Копия всех данных человека на его собственный Google Диск и восстановление из неё."""

import gzip
import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .balance import today
from .db import Database
from .google import FOLDER_TYPE, Google, GoogleError

FORMAT = 1
TABLES = {
    "targets": ("from_day", "kcal_delta", "protein_g", "fat_g", "carbs_g", "active_factor", "daily_burn_kcal"),
    "meals": ("id", "request_id", "eaten_at", "day", "name", "kcal", "protein_g", "fat_g", "carbs_g",
              "alcohol_g", "nutrients", "items", "source", "confidence", "note", "updated_at"),
    "garmin_daily": ("kind", "day", "payload", "fetched_at"),
    "activities": ("id", "day", "payload"),
}  # fmt: skip
PREFIX, SUFFIX = "health-hub-", ".json.gz"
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


def restore(db: Database, user_id: str, content: bytes) -> dict[str, int]:
    """Дополнить базу данными из копии. Записи с теми же ключами заменяются."""
    body = json.loads(gzip.decompress(content))
    if body.get("format") != FORMAT:
        raise ValueError("Неизвестный формат копии")
    counts = {}
    with db.transaction():
        for table, columns in TABLES.items():
            for row in body[table]:
                if table == "meals":
                    owner = db.one("SELECT user_id FROM meals WHERE id = ?", row["id"])
                    if owner and owner["user_id"] != user_id:
                        raise ValueError("Копия принадлежит другому человеку")
                db.run(
                    f"INSERT OR REPLACE INTO {table} (user_id, {', '.join(columns)}) "
                    f"VALUES ({', '.join('?' * (len(columns) + 1))})",
                    user_id, *(row.get(c) for c in columns),
                )  # fmt: skip
            counts[table] = len(body[table])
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

        day = today(user).isoformat()
        name = f"{PREFIX}{day}{SUFFIX}"
        files = [f for f in await google.list_files(token, folder) if f["mimeType"] != FOLDER_TYPE]
        same = next((f["id"] for f in files if f["name"] == name), None)
        content = dump(db, user_id)
        await google.upload(token, folder, name, content, "application/gzip", same)
        for copy in expired(files, day):
            await google.delete(token, copy["id"])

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
    return {"file": name, "size_kb": round(len(content) / 1024), "fit_files_uploaded": uploaded}

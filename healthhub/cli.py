"""Команды для владельца сервера: ключ шифрования, проверка Garmin, восстановление из копии."""

import argparse
import asyncio
import getpass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
from cryptography.fernet import Fernet

from . import backup
from .config import Config
from .db import Database
from .garmin import Garmin, GarminError


async def check_garmin(key: str) -> None:
    """Проверить доступ с этого сервера: токен и сводка за неделю. Ничего не сохраняет."""
    config_url = Config.garmin_base_url
    async with httpx.AsyncClient(timeout=60) as http:
        garmin = Garmin(http, None, config_url, 0)  # type: ignore[arg-type]
        try:
            token, _ = await garmin.exchange_key(key)
        except GarminError as e:
            raise SystemExit(f"Токен не получен: {e}") from e
        print("Токен получен")
        end = datetime.now(UTC).date()
        response = await http.get(
            f"{config_url}/usersummary-service/v2/dailysummaries",
            params={"startDate": str(end - timedelta(days=6)), "endDate": str(end)},
            headers={"Authorization": f"Bearer {token}"},
        )
        if response.status_code != 200:
            raise SystemExit(f"Сводка не получена: ошибка {response.status_code}")
        print("дата        пассивные  активные  всего")
        for row in response.json().get("data") or []:
            c = row.get("calories") or {}
            print(
                row["calendarDate"],
                c.get("burnedResting"),
                c.get("burnedActive"),
                c.get("burnedTotal"),
                sep="  ",
            )


def main() -> None:
    parser = argparse.ArgumentParser(prog="healthhub")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("new-key", help="создать ENCRYPTION_KEY")
    commands.add_parser("check-garmin", help="проверить, отвечает ли Garmin этому серверу")
    restore = commands.add_parser("restore", help="восстановить данные человека из копии")
    restore.add_argument("email")
    restore.add_argument("file", type=Path)
    args = parser.parse_args()

    if args.command == "new-key":
        print(Fernet.generate_key().decode())
    elif args.command == "check-garmin":
        asyncio.run(check_garmin(getpass.getpass("Ключ Garmin (не отображается): ").strip()))
    else:
        config = Config.from_env()
        db = Database(config.data_dir / "health.db", config.encryption_key)
        user = db.one("SELECT id FROM users WHERE email = ?", args.email.lower())
        if user is None:
            raise SystemExit("Сначала этот человек должен один раз подключиться через Claude")
        print("Восстановлено:", backup.restore(db, user["id"], args.file.read_bytes()))


if __name__ == "__main__":
    main()

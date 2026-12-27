"""Детский профиль: обычный аккаунт, привязанный к аккаунту родителя.

Норму задаёт только родитель. Дневник у каждого свой, родитель читает и пополняет детский по почте ребёнка.
"""

from typing import Any

from .balance import DEFAULT_TARGET, today
from .db import Database


class FamilyError(ValueError):
    pass


def children(db: Database, parent_id: str) -> list[dict[str, Any]]:
    return db.all("SELECT * FROM users WHERE parent_id = ? ORDER BY email", parent_id)


def child_of(db: Database, parent_id: str, email: str) -> dict[str, Any]:
    child = db.one("SELECT * FROM users WHERE parent_id = ? AND email = ?", parent_id, email.strip().lower())
    if child is None:
        raise FamilyError("К вашему аккаунту не привязан ребёнок с такой почтой. Список покажет manage_child")
    return child


def parent_email(db: Database, user: dict[str, Any]) -> str | None:
    parent = db.user(user["parent_id"]) if user["parent_id"] else None
    return parent["email"] if parent else None


def link(db: Database, parent: dict[str, Any], email: str) -> bool:
    """Сделать существующий аккаунт детским. Записи остаются, прежние цели с сегодняшнего дня не действуют."""
    email = email.strip().lower()
    if email == parent["email"]:
        raise FamilyError("Свой аккаунт нельзя сделать детским")
    with db.transaction():
        child = db.one("SELECT * FROM users WHERE email = ?", email)
        if child is None:
            raise FamilyError(
                "Аккаунта с такой почтой на сервере ещё нет. Пригласи его через manage_access, "
                "и пусть с него один раз войдут в Health Hub"
            )
        if child["parent_id"] == parent["id"]:
            return False
        if child["parent_id"]:
            raise FamilyError("Этот аккаунт уже привязан к другому родителю")
        db.update_user(child["id"], parent_id=parent["id"])
        set_norm(db, child, None)
    return True


def set_norm(
    db: Database, child: dict[str, Any], kcal: float | None, protein_g: float | None = None,
    fat_g: float | None = None, carbs_g: float | None = None,
) -> None:  # fmt: skip
    """Норма целиком, с сегодняшнего дня. Прошлые дни считаются по прежней."""
    row = {**DEFAULT_TARGET, "protein_g": protein_g, "fat_g": fat_g, "carbs_g": carbs_g, "norm_kcal": kcal}
    db.run(
        f"INSERT OR REPLACE INTO targets (user_id, from_day, {', '.join(row)}) "
        f"VALUES ({', '.join('?' * (len(row) + 2))})",
        child["id"], str(today(child)), *row.values(),
    )  # fmt: skip

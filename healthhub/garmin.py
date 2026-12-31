"""Клиент Garmin Connect Personal API: только чтение, по личному ключу каждого человека.

Своих лимитов Garmin не публикует. Разработчики видели отказ 429 с текстом {"limit": 100, "retryInSeconds": 1},
то есть сто запросов в минуту. Мы держим шестьдесят и притормаживаем, как только Garmin об этом просит.
"""

import base64
import json
import time
from asyncio import sleep
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from .catalog import ITEMS, RANGES, SNAPSHOTS, by_day
from .db import NO_CEILING, Database

TOKEN_PATH = "/personalapitoken-service/personal-api/personal-api-key/token"
KEY_PAGE = "https://connect.garmin.com/app/settings/personalApiToken"
MAX_FILE = 64 * 1024 * 1024
RESERVE = 60  # столько запросов в день держим для свежих данных, если Garmin ограничил сутки
MIN_BUDGET = RESERVE + 5
SHORT_PAUSE = 45  # такую паузу ждём на месте, секунд
SLOWEST = 10.0  # реже одного запроса в десять секунд темп не опускаем
GATEWAY_ERRORS = (502, 503, 504)


class GarminError(Exception):
    """Garmin не ответил как надо; текст можно показать человеку."""


class KeyRejected(GarminError):
    pass


class LimitReached(GarminError):
    pass


class Unavailable(GarminError):
    def __init__(self, message: str, status: int | None = None, temporary: bool = False):
        super().__init__(message)
        self.status, self.temporary = status, temporary


def _token_expiry(token: str) -> float:
    try:
        part = token.split(".")[1]
        return float(json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))["exp"])
    except (IndexError, ValueError, KeyError, TypeError) as e:
        raise Unavailable("Garmin вернул токен в незнакомом формате") from e


def _retry_after(response: httpx.Response) -> float | None:
    """Сколько секунд Garmin просит подождать: в заголовке числом или датой либо в теле ответа."""
    header = response.headers.get("retry-after", "").strip()
    try:
        return max(0.0, float(header))
    except ValueError:
        pass
    try:
        return max(0.0, parsedate_to_datetime(header).timestamp() - time.time())
    except ValueError:
        pass
    try:
        return max(0.0, float(response.json()["retryInSeconds"]))
    except (ValueError, KeyError, TypeError):
        return None


class Garmin:
    def __init__(self, http: httpx.AsyncClient, db: Database, base_url: str, interval: float):
        self.http, self.db, self.base_url, self.base_interval = http, db, base_url, interval
        self._interval: dict[str, float] = {}
        self._next_at: dict[str, float] = {}
        self._refused_on: dict[str, str] = {}  # день последнего долгого отказа

    # --- темп и суточный потолок ---

    def interval(self, user_id: str) -> float:
        """Секунд между запросами одного человека."""
        return self._interval.get(user_id, self.base_interval)

    async def _pace(self, user_id: str) -> None:
        now = time.monotonic()
        at = max(now, self._next_at.get(user_id, 0.0))
        self._next_at[user_id] = at + self.interval(user_id)
        if at > now:
            await sleep(at - now)

    def remaining(self, user_id: str) -> int:
        """Сколько запросов сегодня ещё можно отдать истории. Свежих данных потолок не касается."""
        self._roll_budget(user_id)
        user = self.db.user(user_id)
        return max(0, user["garmin_budget"] - user["budget_used"]) if user else 0

    def _roll_budget(self, user_id: str) -> None:
        """Начать новые сутки. Если вчера потолок был выбран, а Garmin не возражал, поднимаем его."""
        day = datetime.now(UTC).date().isoformat()
        user = self.db.user(user_id)
        if user is None or user["budget_day"] == day:
            return
        budget = user["garmin_budget"]
        if user["budget_used"] >= budget - RESERVE:
            budget = min(NO_CEILING, budget * 2)
        self.db.update_user(user_id, budget_day=day, budget_used=0, garmin_budget=budget)

    def _count(self, user_id: str) -> None:
        self._roll_budget(user_id)
        self.db.run("UPDATE users SET budget_used = budget_used + 1 WHERE id = ?", user_id)

    def _limited(self, user_id: str, wait: float | None) -> LimitReached:
        """Переждать на месте не вышло: останавливаем все запросы человека на время."""
        user, now = self.db.user(user_id), time.time()
        if wait is not None and wait <= 300:
            # Garmin просит недолгую паузу: дело в темпе, а не в числе запросов за день.
            until = now + 300
            self.db.update_user(user_id, garmin_retry_at=until, history_retry_at=until,
                                garmin_error="Garmin попросил короткую паузу")  # fmt: skip
            return LimitReached("Garmin попросил короткую паузу, сервер скоро продолжит")
        day = datetime.now(UTC).date().isoformat()
        again = self._refused_on.get(user_id) == day
        self._refused_on[user_id] = day
        fields: dict[str, Any] = {}
        if again and user:
            # Второй долгий отказ за сутки похож на дневной лимит: дальше история укладывается в меньшее число.
            fields["garmin_budget"] = min(user["garmin_budget"], max(MIN_BUDGET, int(user["budget_used"] * 0.7)))
        if wait is None:
            wait = 6 * 3600 if again else 1800
        until = now + min(wait, 86_400)
        self.db.update_user(user_id, garmin_retry_at=until, history_retry_at=until,
                            garmin_error="Garmin ограничил число запросов", **fields)  # fmt: skip
        return LimitReached("Garmin ограничил число запросов, сервер повторит позже")

    # --- запросы ---

    async def exchange_key(self, key: str) -> tuple[str, float]:
        try:
            response = await self.http.post(
                self.base_url + TOKEN_PATH, headers={"Authorization": f"ApiKey {key}", "Accept": "*/*"}
            )
        except httpx.HTTPError as e:
            raise Unavailable("Garmin не отвечает") from e
        if response.status_code in (400, 401, 403):
            raise KeyRejected("Garmin не принял ключ. Проверьте, что он скопирован целиком и не истёк")
        if response.status_code == 429:
            raise LimitReached("Garmin ограничил выдачу токенов")
        if response.status_code != 200:
            raise Unavailable(f"Garmin не выдал токен (ошибка {response.status_code})")
        token = response.text.strip().strip('"')
        return token, _token_expiry(token)

    async def _token(self, user_id: str, *, fresh: bool = False) -> str:
        user = self.db.user(user_id)
        if user is None or not user["garmin_key"]:
            raise KeyRejected("Garmin не подключён")
        if user["garmin_retry_at"] > time.time():
            raise Unavailable(user["garmin_error"] or "Garmin временно недоступен")
        if not fresh and user["garmin_token"] and user["garmin_token_exp"] > time.time() + 300:
            return self.db.decrypt(user["garmin_token"])
        await self._pace(user_id)
        self._count(user_id)
        try:
            token, expires = await self.exchange_key(self.db.decrypt(user["garmin_key"]))
        except GarminError as e:
            # Garmin считает попытки получить токен, поэтому не повторяем их подряд.
            wait = 86_400 if isinstance(e, KeyRejected) else 3600
            self.db.update_user(user_id, garmin_error=str(e), garmin_retry_at=time.time() + wait)
            raise
        self.db.update_user(user_id, garmin_token=self.db.encrypt(token), garmin_token_exp=expires, garmin_error=None)
        return token

    async def _get(
        self, user_id: str, path: str, params: dict[str, Any] | None = None, *, accept: str = "application/json"
    ) -> httpx.Response:
        """Запрос в общем темпе. Короткую паузу и разовый сбой пережидаем на месте."""
        refusals = failures = 0
        while True:
            try:
                response = await self._send(user_id, path, params, accept)
                if response.status_code in GATEWAY_ERRORS:
                    raise Unavailable(f"Garmin ответил ошибкой {response.status_code}", response.status_code, True)
            except Unavailable as e:
                failures += 1
                if not e.temporary or failures > 1:
                    raise
                await sleep(5)
                continue
            if response.status_code != 429:
                break
            self._interval[user_id] = min(max(self.interval(user_id), 0.1) * 1.5, SLOWEST)
            refusals += 1
            wait = _retry_after(response)
            if wait is None or wait > SHORT_PAUSE or refusals > 3:
                raise self._limited(user_id, wait)
            await sleep(wait + 1)
        # После отказов темп возвращается к обычному понемногу, примерно за двести запросов.
        self._interval[user_id] = max(self.base_interval, self.interval(user_id) * 0.998)
        if response.status_code >= 400:
            raise Unavailable(f"Garmin ответил ошибкой {response.status_code}", response.status_code)
        return response

    async def _send(self, user_id: str, path: str, params: dict[str, Any] | None, accept: str) -> httpx.Response:
        for attempt in range(2):
            token = await self._token(user_id, fresh=attempt > 0)
            await self._pace(user_id)
            self._count(user_id)
            try:
                response = await self.http.get(
                    self.base_url + path, params=params, headers={"Authorization": f"Bearer {token}", "Accept": accept}
                )
            except httpx.HTTPError as e:
                raise Unavailable("Garmin не отвечает", temporary=True) from e
            if response.status_code != 401:
                break
        return response

    async def _json(self, user_id: str, path: str, params: dict[str, Any] | None = None) -> Any:
        response = await self._get(user_id, path, params)
        if response.status_code == 204 or not response.content:
            return None
        try:
            return response.json()
        except ValueError as e:
            raise Unavailable("Garmin вернул нечитаемый ответ") from e

    async def days(self, user_id: str, kind: str, start: str, end: str) -> dict[str, Any]:
        """Раздел за период, разложенный по дням."""
        return by_day(kind, await self._json(user_id, *RANGES[kind].request(start, end)))

    async def item(self, user_id: str, kind: str, key: str, today: str) -> Any:
        """Один день или одна тренировка. None — данных нет."""
        try:
            body = await self._json(user_id, *ITEMS[kind].request(key, today))
        except Unavailable as e:
            if e.status != 404:
                raise
            return None
        return body if ITEMS[kind].filled(body) else None

    async def activity_exists(self, user_id: str, activity_id: int) -> bool:
        try:
            await self._json(user_id, *ITEMS["activity_detail"].request(str(activity_id), ""))
        except Unavailable as e:
            if e.status == 404:
                return False
            raise
        return True

    async def snapshot(self, user_id: str, kind: str) -> Any:
        return await self._json(user_id, SNAPSHOTS[kind])

    async def activities(self, user_id: str, offset: int, limit: int) -> list[dict[str, Any]]:
        body = await self._json(
            user_id, "/activitylist-service/activities/search/activities", {"start": offset, "limit": limit}
        )
        return [a for a in body or [] if a.get("activityId") and a.get("startTimeLocal")]

    async def activity_file(self, user_id: str, activity_id: int) -> bytes:
        path = f"/download-service/files/activity/{activity_id}"
        content = (await self._get(user_id, path, accept="*/*")).content
        if len(content) > MAX_FILE:
            raise Unavailable("Файл тренировки слишком большой")
        return content

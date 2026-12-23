"""Клиент Garmin Connect Personal API: только чтение, по личному ключу каждого человека."""

import base64
import json
import time
from datetime import UTC, datetime
from typing import Any

import httpx

from .db import Database

TOKEN_PATH = "/personalapitoken-service/personal-api/personal-api-key/token"
KEY_PAGE = "https://connect.garmin.com/app/settings/personalApiToken"
MAX_FILE = 64 * 1024 * 1024


class GarminError(Exception):
    """Garmin не ответил как надо; текст можно показать человеку."""


class KeyRejected(GarminError):
    pass


class LimitReached(GarminError):
    pass


class Unavailable(GarminError):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def _token_expiry(token: str) -> float:
    try:
        part = token.split(".")[1]
        return float(json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))["exp"])
    except (IndexError, ValueError, KeyError, TypeError) as e:
        raise Unavailable("Garmin вернул токен в незнакомом формате") from e


class Garmin:
    def __init__(self, http: httpx.AsyncClient, db: Database, base_url: str, max_budget: int):
        self.http, self.db, self.base_url, self.max_budget = http, db, base_url, max_budget

    # --- суточный лимит запросов ---

    def remaining(self, user_id: str) -> int:
        self._roll_budget(user_id)
        user = self.db.user(user_id)
        return max(0, user["garmin_budget"] - user["budget_used"]) if user else 0

    def _roll_budget(self, user_id: str) -> None:
        """Начать новые сутки. Если вчера Garmin не возражал, а история не скачана, лимит растёт."""
        day = datetime.now(UTC).date().isoformat()
        user = self.db.user(user_id)
        if user is None or user["budget_day"] == day:
            return
        budget = user["garmin_budget"]
        if user["budget_used"] >= budget - 5:
            budget = max(budget, min(self.max_budget, budget * 5 // 4))
        self.db.update_user(user_id, budget_day=day, budget_used=0, garmin_budget=budget)

    def _spend(self, user_id: str) -> None:
        if self.remaining(user_id) <= 0:
            raise LimitReached("Суточный лимит запросов к Garmin исчерпан, продолжим завтра")
        self.db.run("UPDATE users SET budget_used = budget_used + 1 WHERE id = ?", user_id)

    def _limited(self, user_id: str, response: httpx.Response) -> LimitReached:
        """Garmin попросил притормозить: запоминаем, на каком числе запросов это случилось."""
        try:
            wait = float(response.headers.get("retry-after", ""))
        except ValueError:
            wait = 6 * 3600
        wait = min(max(wait, 900), 86_400)
        user = self.db.user(user_id)
        budget = max(20, int(user["budget_used"] * 0.7)) if user else 20
        now = time.time()
        self.db.update_user(
            user_id,
            garmin_budget=min(user["garmin_budget"], budget) if user else budget,
            garmin_retry_at=now + wait,
            history_retry_at=now + max(wait, 86_400),
            garmin_error="Garmin ограничил число запросов",
        )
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
        self._spend(user_id)
        try:
            token, expires = await self.exchange_key(self.db.decrypt(user["garmin_key"]))
        except GarminError as e:
            # Garmin считает попытки получить токен, поэтому не повторяем их подряд.
            wait = 86_400 if isinstance(e, KeyRejected) else 3600
            self.db.update_user(user_id, garmin_error=str(e), garmin_retry_at=time.time() + wait)
            raise
        self.db.update_user(user_id, garmin_token=self.db.encrypt(token), garmin_token_exp=expires, garmin_error=None)
        return token

    async def _get(self, user_id: str, path: str, params: dict[str, Any] | None = None) -> httpx.Response:
        for attempt in range(2):
            token = await self._token(user_id, fresh=attempt > 0)
            self._spend(user_id)
            try:
                response = await self.http.get(
                    self.base_url + path, params=params, headers={"Authorization": f"Bearer {token}"}
                )
            except httpx.HTTPError as e:
                raise Unavailable("Garmin не отвечает") from e
            if response.status_code != 401:
                break
        if response.status_code == 429:
            raise self._limited(user_id, response)
        if response.status_code >= 400:
            raise Unavailable(f"Garmin ответил ошибкой {response.status_code}", response.status_code)
        return response

    async def _json(self, user_id: str, path: str, params: dict[str, Any] | None = None) -> Any:
        response = await self._get(user_id, path, params)
        if response.status_code == 204 or not response.content:
            return None
        try:
            return response.json()
        except ValueError as e:
            raise Unavailable("Garmin вернул нечитаемый ответ") from e

    async def summaries(self, user_id: str, start: str, end: str) -> dict[str, Any]:
        body = await self._json(user_id, "/usersummary-service/v2/dailysummaries", {"startDate": start, "endDate": end})
        rows = body.get("data") if isinstance(body, dict) else body
        return {r["calendarDate"]: r for r in rows or [] if r.get("calendarDate")}

    async def sleep(self, user_id: str, start: str, end: str) -> dict[str, Any]:
        rows = await self._json(
            user_id, "/sleep-service/sleep/dailySleepSummariesByDate", {"startDate": start, "endDate": end}
        )
        # Без измерений Garmin отдаёт пустую заготовку дня.
        return {r["calendarDate"]: r for r in rows or [] if r.get("calendarDate") and r.get("sleepTimeSeconds")}

    async def hrv(self, user_id: str, start: str, end: str) -> dict[str, Any]:
        body = await self._json(user_id, f"/hrv-service/hrv/daily/{start}/{end}")
        return {r["calendarDate"]: r for r in (body or {}).get("hrvSummaries") or [] if r.get("calendarDate")}

    async def weight(self, user_id: str, start: str, end: str) -> dict[str, Any]:
        body = await self._json(user_id, f"/weight-service/weight/range/{start}/{end}", {"includeAll": "true"})
        rows = (body or {}).get("dailyWeightSummaries") or []
        return {r["summaryDate"]: r for r in rows if r.get("summaryDate")}

    async def heart_rate(self, user_id: str, start: str, end: str) -> dict[str, Any]:
        """Ряд пульса за один день (start и end совпадают)."""
        body = await self._json(user_id, "/wellness-service/wellness/dailyHeartRate", {"date": start})
        return {start: body} if body and body.get("heartRateValues") else {}

    async def activities(self, user_id: str, offset: int, limit: int) -> list[dict[str, Any]]:
        body = await self._json(
            user_id, "/activitylist-service/activities/search/activities", {"start": offset, "limit": limit}
        )
        return [a for a in body or [] if a.get("activityId") and a.get("startTimeLocal")]

    async def activity_file(self, user_id: str, activity_id: int) -> bytes:
        content = (await self._get(user_id, f"/download-service/files/activity/{activity_id}")).content
        if len(content) > MAX_FILE:
            raise Unavailable("Файл тренировки слишком большой")
        return content

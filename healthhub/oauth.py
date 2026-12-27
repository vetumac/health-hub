"""Поправки к входу OAuth из SDK: терпимость к лишним просьбам приложений и журнал последних попыток."""

import json
import re
import time
from collections import deque
from typing import Any
from urllib.parse import parse_qs, urlsplit

from starlette.applications import Starlette
from starlette.routing import Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

STEPS = ("/register", "/authorize", "/token")
GRANTS = ("authorization_code", "refresh_token")
BODY_LIMIT = 64 * 1024


def simplified(body: bytes) -> bytes:
    """Регистрация без прав и способов входа, которых у сервера нет.

    ChatGPT и другие просят, например, offline_access. SDK отвечает на это отказом, хотя стандарт (RFC 7591)
    разрешает серверу зарегистрировать приложение с тем, что он поддерживает.
    """
    try:
        data = json.loads(body)
    except ValueError:
        return body
    if not isinstance(data, dict):
        return body
    data.pop("scope", None)  # право здесь одно, его выдаст сам сервер
    if isinstance(data.get("grant_types"), list):
        data["grant_types"] = [g for g in data["grant_types"] if g in GRANTS]
    return json.dumps(data).encode()


class Watched:
    """Шаг входа, результат которого попадает в журнал. Коды, токены и тексты от приложений туда не пишутся."""

    def __init__(self, app: ASGIApp, step: str, journal: deque[dict[str, Any]]):
        self.app, self.step, self.journal = app, step, journal

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] == "OPTIONS":
            return await self.app(scope, receive, send)
        if self.step == "register":
            receive = await self._simplify(scope, receive)
        entry: dict[str, Any] = {"at": time.time(), "step": self.step, "result": "ok"}

        async def watch(message: Message) -> None:
            if message["type"] == "http.response.start":
                location = dict(message["headers"]).get(b"location", b"").decode("latin-1")
                error = parse_qs(urlsplit(location).query).get("error", [""])[0]
                entry["result"] = _code(error) or ("ok" if message["status"] < 400 else f"http_{message['status']}")
            elif message["type"] == "http.response.body" and entry["result"].startswith("http_"):
                try:
                    entry["result"] = _code(json.loads(message.get("body", b""))["error"]) or entry["result"]
                except (ValueError, KeyError, TypeError):
                    pass
            await send(message)

        try:
            await self.app(scope, receive, watch)
        finally:
            self.journal.append(entry)

    async def _simplify(self, scope: Scope, receive: Receive) -> Receive:
        body, more = b"", True
        while more and len(body) <= BODY_LIMIT:
            message = await receive()
            if message["type"] != "http.request":
                break
            body, more = body + message.get("body", b""), message.get("more_body", False)
        if len(body) <= BODY_LIMIT:
            body = simplified(body)
        scope["headers"] = [(k, v) for k, v in scope["headers"] if k != b"content-length"]
        scope["headers"].append((b"content-length", str(len(body)).encode()))
        sent = False

        async def replay() -> Message:
            nonlocal sent
            if sent:
                return await receive()
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}

        return replay


def _code(error: Any) -> str:
    return error if isinstance(error, str) and re.fullmatch(r"[a-z_]{1,40}", error) else ""


def watch(app: Starlette) -> deque[dict[str, Any]]:
    """Обернуть шаги входа и вернуть журнал последних попыток."""
    journal: deque[dict[str, Any]] = deque(maxlen=20)
    for route in app.router.routes:
        if isinstance(route, Route) and route.path in STEPS:
            route.app = Watched(route.app, route.path[1:], journal)
    return journal

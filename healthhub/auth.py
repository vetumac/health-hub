"""Вход: приложение → этот сервер → Google → (ключ Garmin) → обратно в приложение.

Подключиться может любое приложение с MCP, а войти — только приглашённый человек. Для приложения сервер сам
выдаёт токены OAuth, а личность человека подтверждает Google.
"""

import base64
import hashlib
import json
import logging
import secrets
import time
import uuid
from collections.abc import Collection
from typing import Any, NamedTuple
from urllib.parse import urlsplit

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

from .config import Config
from .db import NO_CEILING, Database

SCOPE = "health"
LOGIN_TTL, CODE_TTL, ACCESS_TTL, REFRESH_TTL, LINK_TTL = 1200, 300, 3600, 90 * 86_400, 900
ARCHIVE_LINK_TTL = 7200  # архив большой, загрузка может идти долго
MAX_CLIENTS, MAX_REDIRECTS = 500, 20
LOOPBACK = ("localhost", "127.0.0.1", "::1")
# Схемы, которые открывают не приложение, а содержимое самого адреса или файл.
UNSAFE_SCHEMES = ("javascript", "vbscript", "data", "blob", "file", "filesystem", "about", "view-source", "ws", "wss",
                  "ftp", "intent")  # fmt: skip
# Адреса возврата известных чатов. Остальным доступ тоже открыт, но с предупреждением на странице входа.
KNOWN_APPS = (
    ("https://claude.ai/api/mcp/auth_callback", "Claude"),
    ("https://claude.com/api/mcp/auth_callback", "Claude"),
    ("https://chatgpt.com/connector/oauth/", "ChatGPT"),
    ("https://chatgpt.com/connector_platform_oauth_redirect", "ChatGPT"),
    # Gemini регистрирует сразу шесть адресов: три сервера Google, на каждом два пути.
    *(
        (f"https://oauth-redirect{host}.googleusercontent.com/{kind}/user_bound_custom-mcp-", "Gemini")
        for host in ("", "-sandbox", "-test")
        for kind in ("r", "a")
    ),
)

log = logging.getLogger(__name__)


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


class Destination(NamedTuple):
    """Куда уйдёт доступ. name пустое, если приложение серверу незнакомо."""

    name: str
    address: str


def destination(uri: str) -> Destination:
    parts = urlsplit(uri)
    address = parts.netloc if parts.scheme in ("http", "https") else f"{parts.scheme}:"
    if parts.scheme == "http":
        return Destination("Программа на этом устройстве", address)
    return Destination(next((name for prefix, name in KNOWN_APPS if uri.startswith(prefix)), ""), address)


def redirect_allowed(uri: str) -> bool:
    """Любой сайт по HTTPS, программа на этом же устройстве или приложение со своей схемой, например cursor://."""
    try:
        parts = urlsplit(uri)
        host = parts.hostname
    except ValueError:
        return False
    if parts.fragment or "@" in parts.netloc or "\\" in uri:
        return False
    if parts.scheme == "https":
        return bool(host)
    if parts.scheme == "http":
        return host in LOOPBACK
    return bool(parts.scheme) and parts.scheme not in UNSAFE_SCHEMES


class App(OAuthClientInformationFull):
    """Приложение, которому прощаются лишние права в просьбе о входе: выдаём всё равно только SCOPE."""

    def validate_scope(self, requested_scope: str | None) -> list[str] | None:
        return [SCOPE]


class Auth:
    """Реализация OAuthAuthorizationServerProvider. В базе лежат только хэши токенов."""

    def __init__(self, db: Database, config: Config):
        self.db, self.config = db, config
        self.journal: Collection[dict[str, Any]] = ()  # последние шаги входа, см. oauth.py

    # --- кому можно пользоваться сервером ---

    def allowed(self, email: str) -> bool:
        email = email.lower()
        return email == self.config.owner_email or bool(self.db.one("SELECT 1 FROM invites WHERE email = ?", email))

    # --- одноразовые записи и токены ---

    def put(self, kind: str, payload: dict[str, Any], ttl: float, user_id: str | None = None) -> str:
        token = secrets.token_urlsafe(32)
        self.db.run("INSERT INTO oauth_grants VALUES (?, ?, ?, ?, ?)",
                    digest(token), kind, user_id, json.dumps(payload), time.time() + ttl)  # fmt: skip
        return token

    def peek(self, kind: str, token: str) -> dict[str, Any] | None:
        row = self.db.one("SELECT * FROM oauth_grants WHERE hash = ? AND kind = ? AND expires_at > ?",
                          digest(token), kind, time.time())  # fmt: skip
        return {**json.loads(row["payload"]), "user_id": row["user_id"], "exp": row["expires_at"]} if row else None

    def rewrite(self, token: str, payload: dict[str, Any], user_id: str | None) -> None:
        self.db.run("UPDATE oauth_grants SET payload = ?, user_id = ? WHERE hash = ?",
                    json.dumps(payload), user_id, digest(token))  # fmt: skip

    def drop(self, token: str) -> bool:
        return self.db.run("DELETE FROM oauth_grants WHERE hash = ?", digest(token)) == 1

    # --- регистрация приложений ---

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        row = self.db.one("SELECT payload FROM oauth_clients WHERE id = ?", client_id)
        return App.model_validate_json(self.db.decrypt(row["payload"])) if row else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        uris = [str(u) for u in client_info.redirect_uris or []]
        if not 1 <= len(uris) <= MAX_REDIRECTS or not all(redirect_allowed(u) for u in uris):
            log.warning("Отказ в регистрации приложения, адреса возврата: %r", [u[:200] for u in uris[:MAX_REDIRECTS]])
            raise RegistrationError("invalid_redirect_uri", "Этот адрес возврата не разрешён на сервере")
        # Регистрация открыта всем, поэтому старые клиенты без единого входа вытесняются.
        self.db.run(
            "DELETE FROM oauth_clients WHERE id IN (SELECT id FROM oauth_clients WHERE id NOT IN "
            "(SELECT json_extract(payload, '$.client_id') FROM oauth_grants WHERE kind = 'refresh') "
            "ORDER BY created_at DESC LIMIT -1 OFFSET ?)", MAX_CLIENTS,
        )  # fmt: skip
        self.db.run("INSERT INTO oauth_clients VALUES (?, ?, ?)", client_info.client_id,
                    self.db.encrypt(client_info.model_dump_json()), time.time())  # fmt: skip

    # --- вход ---

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        if params.resource and params.resource.rstrip("/") not in (
            self.config.mcp_url,
            self.config.public_url,
        ):
            raise AuthorizeError("invalid_target", "Неизвестный ресурс")
        login = self.put("login", {
            "client_id": client.client_id, "client_name": client.client_name or "Приложение",
            "redirect_uri": str(params.redirect_uri), "explicit": params.redirect_uri_provided_explicitly,
            "state": params.state, "challenge": params.code_challenge,
            "verifier": secrets.token_urlsafe(48),
        }, LOGIN_TTL)  # fmt: skip
        return f"{self.config.public_url}/login?id={login}"

    @staticmethod
    def google_challenge(verifier: str) -> str:
        return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()

    def save_user(self, sub: str, email: str, google_refresh: str | None) -> dict[str, Any]:
        """Найти человека по постоянному номеру Google-аккаунта или завести нового."""
        self.db.run(
            "INSERT INTO users (id, google_sub, email, timezone, garmin_budget, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (google_sub) DO UPDATE SET email = excluded.email",
            uuid.uuid4().hex, sub, email.lower(), self.config.default_timezone,
            NO_CEILING, time.time(),
        )  # fmt: skip
        user = self.db.one("SELECT * FROM users WHERE google_sub = ?", sub)
        assert user is not None
        if google_refresh:
            self.db.update_user(user["id"], google_refresh=self.db.encrypt(google_refresh),
                                backup_error=None, backup_retry_at=0)  # fmt: skip
        return user

    def finish(self, login: str) -> str:
        """Человек подтвердил доступ: выдать код и вернуть адрес возврата в приложение."""
        data = self.peek("login", login)
        if data is None or not data["user_id"] or not self.drop(login):
            raise ValueError("Вход устарел")
        code = self.put("code", {k: data[k] for k in ("client_id", "redirect_uri", "explicit", "challenge")},
                        CODE_TTL, data["user_id"])  # fmt: skip
        return construct_redirect_uri(data["redirect_uri"], code=code, state=data["state"],
                                      iss=self.config.public_url)  # fmt: skip

    # --- токены ---

    def _active(self, user_id: str | None) -> bool:
        user = self.db.user(user_id) if user_id else None
        return user is not None and self.allowed(user["email"])

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        data = self.peek("code", authorization_code)
        if data is None or data["client_id"] != client.client_id:
            return None
        return AuthorizationCode(
            code=authorization_code, scopes=[SCOPE], expires_at=data["exp"], client_id=data["client_id"],
            code_challenge=data["challenge"], redirect_uri=data["redirect_uri"],
            redirect_uri_provided_explicitly=data["explicit"], resource=self.config.mcp_url,
            subject=data["user_id"],
        )  # fmt: skip

    def _issue(self, client_id: str, user_id: str) -> OAuthToken:
        access = self.put("access", {"client_id": client_id}, ACCESS_TTL, user_id)
        refresh = self.put("refresh", {"client_id": client_id}, REFRESH_TTL, user_id)
        return OAuthToken(access_token=access, token_type="Bearer", expires_in=ACCESS_TTL,
                          scope=SCOPE, refresh_token=refresh)  # fmt: skip

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        subject = authorization_code.subject
        if not self.drop(authorization_code.code) or not subject or not self._active(subject):
            raise TokenError("invalid_grant", "Код уже использован или доступ закрыт")
        return self._issue(authorization_code.client_id, subject)

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
        data = self.peek("refresh", refresh_token)
        if data is None or data["client_id"] != client.client_id or not self._active(data["user_id"]):
            return None
        return RefreshToken(token=refresh_token, client_id=data["client_id"], scopes=[SCOPE],
                            expires_at=int(data["exp"]), resource=self.config.mcp_url,
                            subject=data["user_id"])  # fmt: skip

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]
    ) -> OAuthToken:
        if not refresh_token.subject:
            raise TokenError("invalid_grant")
        if client.client_secret:
            # Приложению с секретом чужой токен бесполезен, а Gemini просит его не менять: только продлеваем.
            self.db.run("UPDATE oauth_grants SET expires_at = ? WHERE hash = ?",
                        time.time() + REFRESH_TTL, digest(refresh_token.token))  # fmt: skip
            access = self.put("access", {"client_id": refresh_token.client_id}, ACCESS_TTL, refresh_token.subject)
            return OAuthToken(access_token=access, token_type="Bearer", expires_in=ACCESS_TTL,
                              scope=SCOPE, refresh_token=refresh_token.token)  # fmt: skip
        # Прежний токен живёт ещё минуту: ответ с новым мог потеряться в сети.
        self.db.run("UPDATE oauth_grants SET expires_at = MIN(expires_at, ?) WHERE hash = ?",
                    time.time() + 60, digest(refresh_token.token))  # fmt: skip
        return self._issue(refresh_token.client_id, refresh_token.subject)

    async def load_access_token(self, token: str) -> AccessToken | None:
        data = self.peek("access", token)
        if data is None or not self._active(data["user_id"]):
            return None
        return AccessToken(token=token, client_id=data["client_id"], scopes=[SCOPE], expires_at=int(data["exp"]),
                           resource=self.config.mcp_url, subject=data["user_id"])  # fmt: skip

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        self.disconnect(token.subject, token.client_id)

    # --- подключённые приложения ---

    async def apps(self, user_id: str) -> list[dict[str, Any]]:
        """Приложения, у которых сейчас есть доступ к данным человека."""
        rows = self.db.all(
            "SELECT json_extract(payload, '$.client_id') AS id, MAX(expires_at) AS expires FROM oauth_grants "
            "WHERE user_id = ? AND kind = 'refresh' AND expires_at > ? GROUP BY id ORDER BY expires DESC",
            user_id, time.time(),
        )  # fmt: skip
        found = []
        for row in rows:
            client = await self.get_client(row["id"])
            if client:
                # Если среди адресов есть незнакомый, показываем его: знакомый мог быть добавлен для вида.
                where = min((destination(str(u)) for u in client.redirect_uris or [""]), key=lambda d: bool(d.name))
                found.append({"app_id": row["id"], "name": where.name or client.client_name or "Приложение",
                              "address": where.address, "refreshed_at": row["expires"] - REFRESH_TTL})  # fmt: skip
        return found

    def disconnect(self, user_id: str | None, client_id: str) -> bool:
        return self.db.run("DELETE FROM oauth_grants WHERE user_id = ? AND kind IN ('code', 'access', 'refresh') "
                           "AND json_extract(payload, '$.client_id') = ?", user_id, client_id) > 0  # fmt: skip

"""Вход: Claude → этот сервер → Google → (ключ Garmin) → обратно в Claude.

Для Claude сервер сам выдаёт токены OAuth, а личность человека подтверждает Google.
"""

import base64
import hashlib
import json
import secrets
import time
import uuid
from typing import Any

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
from .db import Database

SCOPE = "health"
LOGIN_TTL, CODE_TTL, ACCESS_TTL, REFRESH_TTL, LINK_TTL = 1200, 300, 3600, 90 * 86_400, 900
MAX_CLIENTS = 500


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


class Auth:
    """Реализация OAuthAuthorizationServerProvider. В базе лежат только хэши токенов."""

    def __init__(self, db: Database, config: Config):
        self.db, self.config = db, config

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

    def _redirect_allowed(self, uri: str) -> bool:
        if uri in self.config.redirect_uris:
            return True
        # Claude Code принимает ответ на случайном порту этого же компьютера.
        return uri.startswith(("http://localhost:", "http://127.0.0.1:")) and "@" not in uri

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        row = self.db.one("SELECT payload FROM oauth_clients WHERE id = ?", client_id)
        return OAuthClientInformationFull.model_validate_json(self.db.decrypt(row["payload"])) if row else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        uris = [str(u) for u in client_info.redirect_uris or []]
        if not uris or not all(self._redirect_allowed(u) for u in uris):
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
            self.config.garmin_daily_budget, time.time(),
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
        self.db.run("DELETE FROM oauth_grants WHERE user_id = ? AND kind IN ('access', 'refresh') "
                    "AND json_extract(payload, '$.client_id') = ?", token.subject, token.client_id)  # fmt: skip

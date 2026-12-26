"""Вход через Google и загрузка файлов в папку приложения на Google Диске."""

import json
from typing import Any
from urllib.parse import urlencode

import httpx

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"
FILES_URL = "https://www.googleapis.com/drive/v3/files"
UPLOAD_URL = "https://www.googleapis.com/upload/drive/v3/files"
# drive.file открывает только файлы, созданные самим приложением: остальной Диск ему не виден.
DRIVE_SCOPE = "https://www.googleapis.com/auth/drive.file"
FOLDER_TYPE = "application/vnd.google-apps.folder"


class GoogleError(Exception):
    pass


class AccessLost(GoogleError):
    """Доступ отозван: нужно войти через Google заново."""


class Google:
    def __init__(self, http: httpx.AsyncClient, client_id: str, client_secret: str, redirect_uri: str):
        self.http, self.client_id, self.client_secret = http, client_id, client_secret
        self.redirect_uri = redirect_uri

    def login_url(self, state: str, code_challenge: str) -> str:
        return f"{AUTH_URL}?" + urlencode({
            "client_id": self.client_id, "redirect_uri": self.redirect_uri, "response_type": "code",
            "scope": f"openid email {DRIVE_SCOPE}", "state": state, "access_type": "offline",
            "prompt": "consent", "code_challenge": code_challenge, "code_challenge_method": "S256",
        })  # fmt: skip

    async def _request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        try:
            response = await self.http.request(method, url, **kwargs)
        except httpx.HTTPError as e:
            raise GoogleError("Google не отвечает") from e
        if response.status_code >= 400:
            raise GoogleError(f"Google ответил ошибкой {response.status_code}")
        return response

    async def exchange_code(self, code: str, verifier: str) -> dict[str, Any]:
        response = await self._request("POST", TOKEN_URL, data={
            "client_id": self.client_id, "client_secret": self.client_secret, "code": code,
            "code_verifier": verifier, "grant_type": "authorization_code", "redirect_uri": self.redirect_uri,
        })  # fmt: skip
        return response.json()

    async def userinfo(self, access_token: str) -> dict[str, Any]:
        response = await self._request("GET", USERINFO_URL, headers={"Authorization": f"Bearer {access_token}"})
        return response.json()

    async def access_token(self, refresh_token: str) -> str:
        try:
            response = await self.http.post(TOKEN_URL, data={
                "client_id": self.client_id, "client_secret": self.client_secret,
                "refresh_token": refresh_token, "grant_type": "refresh_token",
            })  # fmt: skip
        except httpx.HTTPError as e:
            raise GoogleError("Google не отвечает") from e
        if response.status_code == 400 and "invalid_grant" in response.text:
            raise AccessLost("Доступ к Google Диску отозван или истёк. Переподключите Health Hub в своём чате")
        if response.status_code >= 400:
            raise GoogleError(f"Google ответил ошибкой {response.status_code}")
        return response.json()["access_token"]

    async def ensure_folder(self, token: str, folder_id: str | None, name: str, parent: str | None) -> str:
        """Вернуть рабочую папку; если человек её удалил, создать новую."""
        headers = {"Authorization": f"Bearer {token}"}
        if folder_id:
            try:
                found = await self.http.get(
                    f"{FILES_URL}/{folder_id}", params={"fields": "id,trashed"}, headers=headers
                )
            except httpx.HTTPError as e:
                raise GoogleError("Google не отвечает") from e
            if found.status_code == 200 and not found.json().get("trashed"):
                return folder_id
            if found.status_code not in (200, 404):
                raise GoogleError(f"Google ответил ошибкой {found.status_code}")
        body: dict[str, Any] = {"name": name, "mimeType": FOLDER_TYPE}
        if parent:
            body["parents"] = [parent]
        created = await self._request("POST", FILES_URL, params={"fields": "id"}, json=body, headers=headers)
        return created.json()["id"]

    async def list_files(self, token: str, folder: str) -> list[dict[str, Any]]:
        files: list[dict[str, Any]] = []
        page = None
        while True:
            params = {"q": f"'{folder}' in parents and trashed = false", "pageSize": 1000,
                      "fields": "nextPageToken,files(id,name,mimeType)"}  # fmt: skip
            if page:
                params["pageToken"] = page
            response = await self._request("GET", FILES_URL, params=params,
                                           headers={"Authorization": f"Bearer {token}"})  # fmt: skip
            body = response.json()
            files += body.get("files", [])
            page = body.get("nextPageToken")
            if not page:
                return files

    async def upload(
        self, token: str, folder: str, name: str, content: bytes, mime: str, replace: str | None = None
    ) -> str:
        """Загрузить файл (resumable: подходит для любых размеров)."""
        headers = {"Authorization": f"Bearer {token}", "X-Upload-Content-Type": mime,
                   "Content-Type": "application/json; charset=UTF-8"}  # fmt: skip
        meta = {"name": name} if replace else {"name": name, "parents": [folder]}
        start = await self._request(
            "PATCH" if replace else "POST", f"{UPLOAD_URL}/{replace}" if replace else UPLOAD_URL,
            params={"uploadType": "resumable", "fields": "id"}, content=json.dumps(meta), headers=headers,
        )  # fmt: skip
        location = start.headers.get("location")
        if not location:
            raise GoogleError("Google не начал загрузку файла")
        done = await self._request("PUT", location, content=content, headers={"Content-Type": mime})
        return done.json()["id"]

    async def delete(self, token: str, file_id: str) -> None:
        await self._request("DELETE", f"{FILES_URL}/{file_id}", headers={"Authorization": f"Bearer {token}"})

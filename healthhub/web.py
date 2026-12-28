"""Страницы входа: Google, подтверждение доступа и ввод ключа Garmin."""

import html
import logging
import secrets
import time
from datetime import UTC, datetime
from zoneinfo import available_timezones

from starlette.requests import ClientDisconnect, Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from . import family, pages
from .archive import MAX_ARCHIVE, Archives
from .auth import LOGIN_TTL, Auth, destination
from .config import Config
from .db import Database
from .garmin import KEY_PAGE, Garmin, GarminError, KeyRejected
from .google import DRIVE_SCOPE, Google, GoogleError
from .sync import Sync
from .version import COMMIT

log = logging.getLogger(__name__)

STYLE = """
:root{color-scheme:light dark}body{font:16px/1.5 system-ui,sans-serif;margin:0;padding:24px;display:flex;
justify-content:center}main{max-width:460px;width:100%}h1{font-size:22px;line-height:1.3}label{display:block;
font-weight:600;margin:20px 0 6px}input[type=password]{width:100%;box-sizing:border-box;padding:12px;font:inherit;
border:1px solid #8888;border-radius:8px}button{width:100%;padding:12px;margin-top:16px;font:inherit;
font-weight:600;border:0;border-radius:8px;background:#1d5fd1;color:#fff;cursor:pointer}
h2{font-size:18px;margin:28px 0 0}summary{cursor:pointer;padding:12px;margin-top:16px;border:1px solid #8888;
border-radius:8px;text-align:center;font-weight:600}ul{padding-left:20px}li{margin:6px 0}
.check{border:1px solid #8888;border-radius:8px;padding:12px}.error{border-left:4px solid #c62828;
padding:4px 12px}small{opacity:.75}
"""

# Файл уходит телом запроса, без формы: так сервер пишет его на диск по частям, а страница показывает ход загрузки.
UPLOAD = """
const [f,b,s]=["#file","#send","#state"].map(q=>document.querySelector(q)),u=location.href;
const wait=async()=>{const r=await fetch(u,{headers:{Accept:"application/json"}});const j=await r.json();
s.textContent=j.text;if(j.state==="loading")setTimeout(wait,3000);else b.disabled=false};
b.onclick=()=>{if(!f.files[0]){s.textContent="Сначала выберите файл";return}
b.disabled=true;const x=new XMLHttpRequest();x.open("PUT",u);
x.upload.onprogress=e=>{s.textContent="Отправлено "+Math.floor(e.loaded/e.total*100)+"%"};
x.onerror=()=>{s.textContent="Связь прервалась, попробуйте ещё раз";b.disabled=false};
x.onload=()=>{let t="Сервер не принял файл";try{t=JSON.parse(x.responseText).text}catch(e){}
s.textContent=t;if(x.status===202)setTimeout(wait,3000);else b.disabled=false};x.send(f.files[0])};
"""


class Web:
    def __init__(
        self,
        config: Config,
        db: Database,
        auth: Auth,
        google: Google,
        garmin: Garmin,
        sync: Sync,
        archives: Archives,
    ):
        self.config, self.db, self.auth, self.archives = config, db, auth, archives
        self.google, self.garmin, self.sync = google, garmin, sync
        self.started_at = datetime.now(UTC).isoformat(timespec="seconds")
        self.cookie = "__Host-login" if config.secure else "login"

    def routes(self) -> list[Route]:
        return [
            Route("/", self.home),
            Route("/privacy", self.privacy),
            Route("/terms", self.terms),
            Route("/healthz", self.health),
            Route("/login", self.login),
            Route("/google/callback", self.callback),
            Route("/finish", self.finish, methods=["POST"]),
            Route("/garmin", self.garmin_page),
            Route("/garmin", self.garmin_save, methods=["POST"]),
            Route("/garmin/archive", self.archive_page),
            Route("/garmin/archive", self.archive_save, methods=["PUT"]),
        ]

    def page(self, title: str, body: str, status: int = 200, head: str = "", script: str = "") -> HTMLResponse:
        nonce = secrets.token_urlsafe(16)
        text = (
            f'<!doctype html><html lang="ru"><head><meta charset="utf-8"><title>{html.escape(title)}</title>'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<style nonce="{nonce}">{STYLE}</style>{head}</head><body><main><h1>{html.escape(title)}</h1>{body}</main>'
            f'<script nonce="{nonce}">for(const i of document.querySelectorAll("[name=timezone]"))'
            f"i.value=Intl.DateTimeFormat().resolvedOptions().timeZone;{script}</script></body></html>"
        )
        return HTMLResponse(text, status, headers={
            "Content-Security-Policy": f"default-src 'none'; style-src 'nonce-{nonce}'; script-src 'nonce-{nonce}'; "
            f"connect-src {"'self'" if script else "'none'"}; "
            "form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
            "Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff",
        })  # fmt: skip

    def expired(self) -> HTMLResponse:
        return self.page("Ссылка устарела", "<p>Вернитесь в приложение и начните подключение заново.</p>", 400)

    async def health(self, request: Request) -> Response:
        self.db.one("SELECT 1")
        return JSONResponse(
            {"status": "ok", "version": COMMIT and COMMIT[:7], "started_at": self.started_at},
            headers={"Cache-Control": "no-store"},
        )

    # --- открытые страницы, адреса которых указаны в настройках Google ---

    async def home(self, request: Request) -> Response:
        return self.page("Health Hub", pages.HOME)

    async def privacy(self, request: Request) -> Response:
        return self.page("Политика конфиденциальности Health Hub", pages.PRIVACY + pages.LINKS)

    async def terms(self, request: Request) -> Response:
        return self.page("Условия использования Health Hub", pages.TERMS + pages.LINKS)

    # --- вход ---

    async def login(self, request: Request) -> Response:
        login = request.query_params.get("id", "")
        data = self.auth.peek("login", login)
        if data is None:
            return self.expired()
        url = self.google.login_url(login, self.auth.google_challenge(data["verifier"]))
        response = RedirectResponse(url, 302, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})
        response.set_cookie(self.cookie, login, max_age=LOGIN_TTL, httponly=True, secure=self.config.secure,
                            samesite="lax", path="/")  # fmt: skip
        return response

    def _login(self, request: Request, login: str) -> dict | None:
        """Вход продолжает только тот браузер, который его начал."""
        cookie = request.cookies.get(self.cookie, "")
        if not login or not secrets.compare_digest(cookie.encode(), login.encode()):
            return None
        return self.auth.peek("login", login)

    async def callback(self, request: Request) -> Response:
        login = request.query_params.get("state", "")
        data = self._login(request, login)
        if data is None:
            return self.expired()
        code = request.query_params.get("code")
        if not code:
            return self.page("Вход отменён", "<p>Google не подтвердил вход. Попробуйте ещё раз из приложения.</p>", 400)
        try:
            tokens = await self.google.exchange_code(code, data["verifier"])
            profile = await self.google.userinfo(tokens["access_token"])
        except (GoogleError, KeyError) as e:
            log.warning("Вход через Google: %s", e)
            return self.page("Google не ответил", "<p>Попробуйте подключиться ещё раз.</p>", 502)
        email = str(profile.get("email", ""))
        if profile.get("email_verified") is not True or not self.auth.allowed(email):
            text = f"<p>Аккаунта {html.escape(email)} нет в списке. Попросите владельца сервера вас добавить.</p>"
            return self.page("Нет доступа", text, 403)
        drive = DRIVE_SCOPE in tokens.get("scope", "").split()
        user = self.auth.save_user(profile["sub"], email, tokens.get("refresh_token") if drive else None)
        self.auth.rewrite(login, {k: v for k, v in data.items() if k not in ("user_id", "exp")}, user["id"])
        return self.consent(login, data, user["id"])

    def consent(self, login: str, data: dict, user_id: str, error: str | None = None) -> HTMLResponse:
        user = self.db.user(user_id)
        assert user is not None
        name, address = destination(data["redirect_uri"])
        body = f"<p>Вы вошли как <b>{html.escape(user['email'])}</b>.</p>"
        body += (
            f"<p><b>{html.escape(name or data['client_name'][:80])}</b> сможет читать ваши данные о здоровье и вести "
            f"дневник питания. Доступ уйдёт на адрес <b>{html.escape(address)}</b>.</p>"
            "<p>Продолжайте, только если вы сами сейчас подключаете это приложение. Иначе закройте страницу.</p>"
        )
        parent = family.parent_email(self.db, user)
        if parent:
            body += (
                f"<p>Это детский профиль. Родитель ({html.escape(parent)}) видит дневник питания, съеденное и остаток, "
                "может исправлять записи и задаёт норму калорий.</p>"
            )
        body += '<p><small><a href="/privacy" target="_blank">Как Health Hub хранит данные</a></small></p>'
        if not user["google_refresh"]:
            body += (
                '<p class="error">Доступ к Google Диску не выдан, поэтому копии сохраняться не будут. '
                "Чтобы их включить, подключитесь заново и поставьте галочку про Диск.</p>"
            )
        body += '<form method="post" action="/finish">'
        body += f'<input type="hidden" name="id" value="{html.escape(login)}">'
        body += '<input type="hidden" name="timezone">'
        if not name:
            # Название приложение придумывает себе само, поэтому человек подтверждает именно адрес.
            body += (
                '<p class="error">Это приложение серверу незнакомо, и назваться оно могло как угодно. Проверьте адрес.'
                '</p><label class="check"><input type="checkbox" name="trusted" value="yes" required> '
                f"Я доверяю адресу {html.escape(address)}</label>"
            )
        if user["garmin_key"]:
            body += '<p>Garmin уже подключён.</p><button name="action" value="skip">Разрешить доступ</button></form>'
        else:
            without = (
                "Норму калорий задаёт родитель, от часов она не зависит."
                if parent
                else "Без них можно записывать еду и вес, а расход калорий Health Hub возьмёт из дневной нормы, "
                "которую вы зададите в чате."
            )
            body += (
                f"<h2>Есть часы Garmin?</h2><p>Они не обязательны. {without}</p>"
                '<button name="action" value="skip">Продолжить без Garmin</button>'
                f"<details{' open' if error else ''}><summary>Подключить Garmin</summary>{self.key_field(error)}"
                '<button name="action" value="key">Подключить Garmin и продолжить</button></details>'
                "<p><small>Подключить Garmin можно и позже: попросите об этом в чате.</small></p></form>"
            )
        return self.page("Подключение Health Hub", body, 400 if error else 200)

    @staticmethod
    def key_field(error: str | None) -> str:
        warning = f'<p class="error">{html.escape(error)}</p>' if error else ""
        return (
            f'{warning}<label for="key">Личный ключ Garmin</label>'
            '<input id="key" type="password" name="key" autocomplete="off" spellcheck="false" maxlength="4000">'
            f'<p><small>Создайте его в <a href="{KEY_PAGE}" target="_blank" rel="noopener">настройках Garmin '
            "Connect</a> на срок до года и вставьте сюда. Пароль от Garmin не нужен.</small></p>"
        )

    async def finish(self, request: Request) -> Response:
        form = await request.form()
        login = str(form.get("id", ""))
        data = self._login(request, login)
        if data is None or not data["user_id"]:
            return self.expired()
        user_id = data["user_id"]
        if not destination(data["redirect_uri"]).name and form.get("trusted") != "yes":
            return self.consent(login, data, user_id)
        self.save_timezone(user_id, str(form.get("timezone", "")))
        # Enter в поле нажимает первую кнопку, поэтому вставленный ключ важнее названия кнопки.
        if form.get("action") == "key" or str(form.get("key", "")).strip():
            error = await self.save_key(user_id, str(form.get("key", "")))
            if error:
                return self.consent(login, data, user_id, error)
        try:
            target = self.auth.finish(login)
        except ValueError:
            return self.expired()
        # Не 303: браузер проверяет form-action на каждом шаге после формы, а Gemini переадресует дальше сам.
        link = html.escape(target)
        response = self.page(
            "Доступ разрешён",
            f'<p>Возвращаемся в приложение. Если ничего не происходит, <a href="{link}">нажмите сюда</a>.</p>',
            head=f'<meta http-equiv="refresh" content="0;url={link}">',
        )
        response.delete_cookie(self.cookie, path="/", secure=self.config.secure, httponly=True, samesite="lax")
        return response

    def save_timezone(self, user_id: str, timezone: str) -> None:
        user = self.db.user(user_id)
        # Дальше пояс меняют в чате: повторный вход из поездки не должен его сбивать.
        if user and time.time() - user["created_at"] < 3600 and timezone in available_timezones():
            self.db.update_user(user_id, timezone=timezone)

    async def save_key(self, user_id: str, key: str) -> str | None:
        """Проверить ключ в Garmin и сохранить. Вернуть текст ошибки, если ключ не подошёл."""
        key = key.strip()
        if not key or not key.isascii() or any(c.isspace() for c in key):
            return "Вставьте ключ целиком, без пробелов."
        fields: dict = {
            "garmin_token": None,
            "garmin_token_exp": 0,
            "garmin_error": None,
            "garmin_retry_at": 0,
        }
        try:
            token, expires = await self.garmin.exchange_key(key)
            fields |= {"garmin_token": self.db.encrypt(token), "garmin_token_exp": expires}
        except KeyRejected as e:
            return str(e)
        except GarminError as e:
            # Ключ может быть верным: Garmin временами не отвечает облачным серверам. Повторим по расписанию.
            fields |= {"garmin_error": str(e), "garmin_retry_at": time.time() + 3600}
        self.db.update_user(user_id, garmin_key=self.db.encrypt(key), history_retry_at=0, **fields)
        self.sync.start_history(user_id)
        return None

    # --- замена ключа по ссылке из чата ---

    async def garmin_page(self, request: Request) -> Response:
        link = request.query_params.get("id", "")
        data = self.auth.peek("garmin_link", link)
        return self.garmin_form(link, data) if data else self.expired()

    def garmin_form(self, link: str, data: dict, error: str | None = None) -> HTMLResponse:
        user = self.db.user(data["user_id"])
        assert user is not None
        body = f"<p>Аккаунт Health Hub: <b>{html.escape(user['email'])}</b></p>"
        body += f'<form method="post" action="/garmin"><input type="hidden" name="id" value="{html.escape(link)}">'
        body += f'<input type="hidden" name="timezone">{self.key_field(error)}<button>Подключить Garmin</button></form>'
        return self.page("Подключение Garmin", body, 400 if error else 200)

    async def garmin_save(self, request: Request) -> Response:
        form = await request.form()
        link = str(form.get("id", ""))
        data = self.auth.peek("garmin_link", link)
        if data is None:
            return self.expired()
        self.save_timezone(data["user_id"], str(form.get("timezone", "")))
        error = await self.save_key(data["user_id"], str(form.get("key", "")))
        if error:
            return self.garmin_form(link, data, error)
        self.auth.drop(link)
        user = self.db.user(data["user_id"])
        if user and user["garmin_error"]:
            text = "<p>Ключ сохранён, но Garmin сейчас не отвечает. Сервер повторит попытку сам.</p>"
        else:
            text = "<p>Ключ принят. Можно вернуться в чат: данные начнут появляться в течение пары минут.</p>"
        return self.page("Garmin подключён", text)

    # --- полный архив Garmin ---

    def archive_text(self, user_id: str) -> tuple[str, str]:
        status = self.archives.status(user_id)
        if status["state"] == "loading":
            return "loading", "Архив принят, сервер разбирает его. Это займёт несколько минут, страницу можно закрыть."
        if status["state"] == "failed":
            return "failed", status["error"]
        if status["state"] == "none":
            return "none", ""
        pulse = status["added"].get("heart_rate")
        added = (
            f"добавлен подробный пульс за дни: {pulse['records']}" if pulse else "нового подробного пульса в нём нет"
        )
        return "done", f"Архив загружен: {added}. Подробности спросите в чате."

    async def archive_page(self, request: Request) -> Response:
        data = self.auth.peek("archive_link", request.query_params.get("id", ""))
        if data is None:
            return self.expired()
        state, text = self.archive_text(data["user_id"])
        if "application/json" in request.headers.get("accept", ""):
            return JSONResponse({"state": state, "text": text}, headers={"Cache-Control": "no-store"})
        user = self.db.user(data["user_id"])
        assert user is not None
        body = (
            f"<p>Аккаунт Health Hub: <b>{html.escape(user['email'])}</b></p>"
            "<p>Выберите ZIP, который прислал Garmin, целиком, не распаковывая. Сервер возьмёт из него "
            "подробный пульс, стресс, Body Battery, дыхание и фазы сна. То, что уже сохранено, не изменится.</p>"
            '<input id="file" type="file" accept=".zip,application/zip"><button id="send">Загрузить архив</button>'
            f'<p id="state" role="status">{html.escape(text)}</p>'
        )
        return self.page("Архив Garmin", body, script=UPLOAD)

    async def archive_save(self, request: Request) -> Response:
        def answer(text: str, status: int) -> JSONResponse:
            return JSONResponse({"text": text}, status, headers={"Cache-Control": "no-store"})

        data = self.auth.peek("archive_link", request.query_params.get("id", ""))
        if data is None:
            return answer("Ссылка устарела, попросите в чате новую.", 403)
        user_id, length = data["user_id"], request.headers.get("content-length", "")
        if not length.isdigit():
            return answer("Не указан размер файла.", 411)
        if int(length) > MAX_ARCHIVE:
            return answer("Файл больше 1 ГБ, такой сервер не примет.", 413)
        if not self.archives.room_for(int(length)):
            return answer("На сервере не хватает места на диске.", 507)
        if user_id in self.archives.busy:
            return answer("Предыдущий архив ещё загружается.", 409)
        self.archives.busy.add(user_id)
        path, started = self.archives.path(user_id), False
        try:
            # Длину тела проверяет сам веб-сервер: больше заявленного он не передаст.
            with path.open("wb") as file:
                async for chunk in request.stream():
                    file.write(chunk)
            self.archives.start(user_id)
            started = True
        except ClientDisconnect:
            return answer("Связь прервалась.", 400)
        finally:
            if not started:
                path.unlink(missing_ok=True)
                self.archives.busy.discard(user_id)
        return answer(self.archive_text(user_id)[1], 202)

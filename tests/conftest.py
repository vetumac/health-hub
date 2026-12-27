import base64
import hashlib
import html
import io
import json
import re
import time
import zipfile
from datetime import UTC, date, datetime, timedelta
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from cryptography.fernet import Fernet
from starlette.testclient import TestClient

from healthhub.app import create_app
from healthhub.config import Config
from healthhub.google import DRIVE_SCOPE

CALLBACK = "https://claude.ai/api/mcp/auth_callback"
FIRST_DAY = datetime.now(UTC).date() - timedelta(days=70)


def jwt(ttl=86_400):
    part = base64.urlsafe_b64encode(json.dumps({"exp": time.time() + ttl}).encode()).rstrip(b"=").decode()
    return f"h.{part}.s"


class World:
    """Поддельные Garmin и Google: отвечают в форме настоящих и помнят, о чём их просили."""

    def __init__(self):
        self.calls, self.status = [], {}
        self.once = []  # готовые ответы Garmin на ближайшие запросы, кроме выдачи токена
        self.email, self.verified, self.scope = "owner@example.com", True, f"openid email {DRIVE_SCOPE}"
        self.files, self.uploads = {}, {}
        self.drive_ok = True
        self.activity_count, self.page_cap = 60, 45
        self.deleted, self.edited, self.food_days, self.deleted_weights = set(), {}, set(), set()

    def handle(self, request):
        url, path = request.url, request.url.path
        self.calls.append((request.method, url.host, path, dict(url.params), dict(request.headers)))
        if self.once and "garmin" in url.host and not path.endswith("/token"):
            return self.once.pop(0)
        for part, status in self.status.items():
            if part in path:
                code, headers = status if isinstance(status, tuple) else (status, {})
                return httpx.Response(code, headers=headers)
        return self.garmin(request, path) if "garmin" in url.host else self.google(request, url, path)

    def garmin(self, request, path):
        if path.endswith("/personal-api-key/token"):
            good = request.headers["authorization"].startswith("ApiKey good")
            return httpx.Response(200, text=jwt()) if good else httpx.Response(401)
        params, today = request.url.params, datetime.now(UTC).date()
        if "startDate" in params:
            start, end = params["startDate"], params["endDate"]
        elif m := re.search(r"/(\d{4}-\d\d-\d\d)/(\d{4}-\d\d-\d\d)$", path):
            start, end = m.groups()
        else:
            found = re.search(r"/(\d{4}-\d\d-\d\d)$", path)
            start = end = params.get("date") or params.get("calendarDate") or (found[1] if found else str(today))
        first, last = max(FIRST_DAY, date.fromisoformat(start)), min(today, date.fromisoformat(end))
        days = [str(first + timedelta(days=i)) for i in range((last - first).days + 1)]
        if "dailysummaries" in path:
            return httpx.Response(200, json={"data": [
                {"calendarDate": d, "calories": {
                    "burnedResting": 900 if d == str(today) else 1800, "burnedActive": 500, "burnedTotal": 2300}}
                for d in days]})  # fmt: skip
        if "dailySleepSummaries" in path:
            return httpx.Response(200, json=[{"calendarDate": d, "sleepTimeSeconds": 27000} for d in days])
        if "/hrv/daily" in path:
            return httpx.Response(200, json={"hrvSummaries": [{"calendarDate": d, "weeklyAvg": 50} for d in days]})
        if "/weight/range" in path:
            rows = [{"summaryDate": d, "latestWeight": {"weight": 80_000.0}} for d in days
                    if d not in self.deleted_weights]  # fmt: skip
            return httpx.Response(200, json={"dailyWeightSummaries": rows})
        if "dailyHeartRate" in path:
            return httpx.Response(200, json={"heartRateValues": [[1, 60]]})
        if "search/activities" in path:
            offset, limit = int(params["start"]), int(params["limit"])
            rows = [{"activityId": 1000 + i, "startTimeLocal": f"{today - timedelta(days=i)} 08:00:00", "calories": 300,
                     "activityType": {"typeKey": "running"}, **self.edited.get(1000 + i, {})}
                    for i in range(self.activity_count) if 1000 + i not in self.deleted]  # fmt: skip
            return httpx.Response(200, json=rows[offset : offset + min(limit, self.page_cap)])
        if "/stats/" in path:
            return httpx.Response(200, json=[{"calendarDate": d, "totalSteps": 1, "valueInML": 1} for d in days])
        if "bodyBattery/reports" in path:
            return httpx.Response(
                200, json=[{"date": d, "charged": 50, "bodyBatteryValuesArray": [[1, 2]]} for d in days]
            )
        if "maxmet" in path:
            return httpx.Response(200, json=[{"generic": {"calendarDate": d, "vo2MaxValue": 50}} for d in days[:1]])
        if "wellnessactivity" in path:
            return httpx.Response(200, json=[{"calendarDate": d, "activityName": n} for d in days[:1] for n in "ab"])
        if "weightgoal" in path or "menstrualcycle" in path:
            return httpx.Response(204)
        if path.endswith("dailySleep"):
            return httpx.Response(200, json={"dailySleepDTO": {"calendarDate": start}, "sleepLevels": [1]})
        if "/hrv-service/hrv/" in path:
            return httpx.Response(200, json={"hrvSummary": {"calendarDate": start}, "hrvReadings": [1]})
        if "spo2acclimation" in path:
            return httpx.Response(200, json={"averageSpO2": None, "spO2HourlyAverages": []})
        if "food/logs" in path:
            foods = [{"foodName": "x"}] if start in self.food_days else []
            return httpx.Response(200, json={"mealDetails": [{"loggedFoods": foods}]})
        if "fitnessage" in path:
            return httpx.Response(200, json={"fitnessAge": 30})
        if path.endswith("/usersummary/daily"):
            return httpx.Response(200, json={"calendarDate": start, "totalSteps": 1})
        if m := re.search(r"/activity-service/activity/(\d+)(/workouts)?$", path):
            if m[2] or int(m[1]) in self.deleted:
                return httpx.Response(404)
            return httpx.Response(200, json={"activityId": int(m[1]), "summaryDTO": {}})
        if path.endswith(("/settings", "/heartRateZones/v2", "/activityTypes/simple")):
            return httpx.Response(200, json={"value": 1})
        if "/files/activity/" in path:
            if path.endswith("1003"):
                return httpx.Response(404)
            buffer = io.BytesIO()
            with zipfile.ZipFile(buffer, "w") as z:
                z.writestr("a.fit", b"fit")
            return httpx.Response(200, content=buffer.getvalue())
        return httpx.Response(404)

    def google(self, request, url, path):
        if url.host == "oauth2.googleapis.com":
            form = parse_qs(request.content.decode())
            if form["grant_type"] == ["refresh_token"] and not self.drive_ok:
                return httpx.Response(400, json={"error": "invalid_grant"})
            return httpx.Response(200, json={"access_token": "ga", "refresh_token": "gr", "scope": self.scope})
        if path.endswith("/userinfo"):
            return httpx.Response(
                200, json={"sub": f"sub-{self.email}", "email": self.email, "email_verified": self.verified}
            )
        file_id = path.rsplit("/", 1)[1]
        if path.startswith("/upload/session/"):
            self.files[file_id]["content"] = request.content
            return httpx.Response(200, json={"id": file_id})
        if path.startswith("/upload/"):
            if request.method == "POST":
                file_id = self.add(json.loads(request.content), "file")
            return httpx.Response(200, headers={"location": f"https://www.googleapis.com/upload/session/{file_id}"})
        if request.method == "POST":
            body = json.loads(request.content)
            return httpx.Response(200, json={"id": self.add(body, body["mimeType"])})
        if request.method == "DELETE":
            del self.files[file_id]
            return httpx.Response(204)
        if file_id == "files":
            parent = url.params["q"].split("'")[1]
            found = [{"id": i, "name": f["name"], "mimeType": f["mime"]} for i, f in self.files.items()
                     if f["parent"] == parent]  # fmt: skip
            return httpx.Response(200, json={"files": found})
        if file_id in self.files:
            return httpx.Response(200, json={"id": file_id, "trashed": False})
        return httpx.Response(404)

    def add(self, body, mime):
        file_id = f"f{len(self.files) + 1}"
        self.files[file_id] = {"name": body["name"], "mime": mime, "parent": (body.get("parents") or [None])[0]}
        return file_id

    def garmin_paths(self):
        return [c[2] for c in self.calls if "garmin" in c[1]]


class Hub:
    def __init__(self, client, app, world, config):
        self.client, self.app, self.world, self.config = client, app, world, config
        self.db, self.sync = app.state.db, app.state.sync

    def register(self, *redirects, auth="none", name="Claude"):
        return self.client.post("/register", json={
            "client_name": name, "redirect_uris": redirects or [CALLBACK], "token_endpoint_auth_method": auth,
            "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
        })  # fmt: skip

    def begin(self, email, *redirects, **client):
        """Дойти до страницы подтверждения и вернуть ответ Google-callback."""
        self.world.email = email
        app = self.register(*redirects, **client).json()
        self.client_id, self.secret = app["client_id"], app.get("client_secret")
        self.redirect = redirects[0] if redirects else CALLBACK
        self.verifier = "v" * 64
        challenge = base64.urlsafe_b64encode(hashlib.sha256(self.verifier.encode()).digest()).rstrip(b"=").decode()
        step = self.client.get("/authorize", params={
            "client_id": self.client_id, "redirect_uri": self.redirect, "response_type": "code", "state": "st",
            "code_challenge": challenge, "code_challenge_method": "S256", "resource": self.config.mcp_url,
        })  # fmt: skip
        assert step.status_code == 302, step.text
        google = self.client.get(step.headers["location"])
        self.login = parse_qs(urlparse(google.headers["location"]).query)["state"][0]
        return self.client.get("/google/callback", params={"state": self.login, "code": "gc"})

    def finish(self, **form):
        return self.client.post("/finish", data={"id": self.login, "timezone": "UTC", **form})

    def token(self, code):
        return self.client.post("/token", data={
            "grant_type": "authorization_code", "code": code, "redirect_uri": self.redirect,
            "client_id": self.client_id, "code_verifier": self.verifier, **self.secret_field(),
        })  # fmt: skip

    def refresh(self, token):
        return self.client.post("/token", data={
            "grant_type": "refresh_token", "refresh_token": token, "client_id": self.client_id, **self.secret_field(),
        })  # fmt: skip

    def secret_field(self):
        return {"client_secret": self.secret} if self.secret else {}

    @staticmethod
    def target(done):
        """Адрес, на который страница после подтверждения уводит браузер."""
        return html.unescape(re.search(r'http-equiv="refresh" content="0;url=([^"]+)"', done.text)[1])

    def connect(self, email="owner@example.com", key="good-key", redirects=(), **client):
        assert self.begin(email, *redirects, **client).status_code == 200
        done = self.finish(action="key" if key else "skip", key=key or "")
        assert done.status_code == 200, done.text
        code = parse_qs(urlparse(self.target(done)).query)["code"][0]
        return self.token(code).json()

    def rpc(self, access, method, params=None):
        return self.client.post("/mcp", headers={
            "Authorization": f"Bearer {access}", "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2025-06-18",
        }, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})  # fmt: skip

    def call(self, access, tool, **arguments):
        response = self.rpc(access, "tools/call", {"name": tool, "arguments": arguments})
        assert response.status_code == 200, response.text
        result = response.json()["result"]
        if result.get("isError"):
            raise AssertionError(result["content"][0]["text"])
        return json.loads(result["content"][0]["text"])

    def user(self, email="owner@example.com"):
        return self.db.one("SELECT * FROM users WHERE email = ?", email)

    def run(self, coroutine_fn, *args):
        return self.client.portal.call(coroutine_fn, *args)


@pytest.fixture
def world():
    return World()


@pytest.fixture
def hub(tmp_path, world):
    config = Config("https://hub.test", "owner@example.com", "gid", "gsecret", Fernet.generate_key().decode(), tmp_path,
                    garmin_interval=0)  # fmt: skip
    app = create_app(config, httpx.AsyncClient(transport=httpx.MockTransport(world.handle)), background=False)
    with TestClient(app, base_url="https://hub.test", follow_redirects=False) as client:
        yield Hub(client, app, world, config)

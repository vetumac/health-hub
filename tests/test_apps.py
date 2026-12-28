"""Любые приложения и несколько приложений у одного человека."""

import re

import pytest

GEMINI = [f"https://oauth-redirect{host}.googleusercontent.com/{kind}/user_bound_custom-mcp-1-hub_test"
          for host in ("", "-sandbox", "-test") for kind in ("r", "a")]  # fmt: skip
CHATGPT = ["https://chatgpt.com/connector/oauth/abc123"]
MEAL = dict(name="Каша", eaten_at="2026-12-20T09:00", kcal=170, protein_g=10, fat_g=10, carbs_g=10,
            source="description", confidence="high")  # fmt: skip


@pytest.mark.parametrize(
    ("redirects", "auth", "name"),
    [
        (GEMINI, "client_secret_post", "Gemini"),
        (CHATGPT, "none", "ChatGPT"),
        (["http://127.0.0.1:5555/callback"], "none", "Программа на этом устройстве"),
    ],
)
def test_known_apps_connect_without_warning(hub, redirects, auth, name):
    page = hub.begin("owner@example.com", *redirects, auth=auth, name="x")
    assert name in page.text and "незнакомо" not in page.text
    done = hub.finish(action="skip")
    # Переход идёт со страницы, а не ответом на форму: иначе CSP обрывает вход в Gemini.
    assert done.status_code == 200 and "form-action 'self';" in done.headers["content-security-policy"]
    assert hub.target(done).startswith(redirects[0] + "?code=")


@pytest.mark.parametrize("uri", ["https://new-chat.example/cb", "cursor://anysphere.cursor-mcp/oauth/callback"])
def test_unknown_app_needs_confirmation_of_its_address(hub, uri):
    page = hub.begin("owner@example.com", uri, name="Claude<b>").text
    assert "незнакомо" in page and uri.split("/")[2 if "https" in uri else 0] in page and "Claude<b>" not in page
    refused = hub.finish(action="skip")
    assert "незнакомо" in refused.text and "http-equiv" not in refused.text
    assert hub.target(hub.finish(action="skip", trusted="yes")).startswith(uri)


def test_lookalike_address_is_not_named_as_known(hub):
    for uri in (
        "https://claude.ai.evil.example/api/mcp/auth_callback",
        "https://chatgpt.com.evil.example/connector/oauth/",
    ):
        assert "незнакомо" in hub.begin("owner@example.com", uri, name="Claude").text


def test_one_person_works_from_several_apps(hub, world):
    claude = hub.connect()
    before = hub.user()
    page = hub.begin("owner@example.com", *GEMINI, auth="client_secret_post")
    assert "Garmin уже подключён" in page.text and 'type="password"' not in page.text
    gemini = hub.connect(key=None, redirects=GEMINI, auth="client_secret_post")
    gemini_hub = (hub.client_id, hub.secret)
    chatgpt = hub.connect(key=None, redirects=CHATGPT)
    tokens = [a["access_token"] for a in (claude, gemini, chatgpt)]

    # Записанное в одном приложении сразу видно в остальных.
    for number, token in enumerate(tokens):
        hub.call(token, "log_meal", request_id=f"r{number}", **MEAL)
    assert [len(hub.call(t, "find_meals")["meals"]) for t in tokens] == [3, 3, 3]
    after = hub.user()
    assert after["id"] == before["id"] and after["garmin_key"] == before["garmin_key"] and after["google_refresh"]
    assert hub.call(tokens[0], "backup_now")["file"]

    # Gemini просит не менять refresh-токен.
    hub.client_id, hub.secret = gemini_hub
    again = hub.refresh(gemini["refresh_token"]).json()
    assert again["refresh_token"] == gemini["refresh_token"]
    assert hub.rpc(again["access_token"], "tools/list").status_code == 200

    apps = {a["name"]: a["app_id"] for a in hub.call(tokens[0], "connection_status")["apps"]}
    assert set(apps) == {"Claude", "Gemini", "ChatGPT"}
    hub.call(tokens[0], "disconnect_app", app_id=apps["Gemini"])
    assert [hub.rpc(t, "tools/list").status_code for t in tokens] == [200, 401, 200]
    assert hub.refresh(gemini["refresh_token"]).status_code == 400


def test_drive_access_survives_login_without_drive_checkbox(hub, world):
    hub.connect()
    kept = hub.user()["google_refresh"]
    world.scope = "openid email"
    hub.connect(key=None, redirects=CHATGPT)
    assert hub.user()["google_refresh"] == kept


def test_same_request_id_from_two_apps_does_not_lose_a_meal(hub):
    token = hub.connect()["access_token"]
    hub.call(token, "log_meal", request_id="1", **MEAL)
    assert hub.call(token, "log_meal", request_id="1", **MEAL)["already_saved"]
    with pytest.raises(AssertionError, match="request_id уже занят"):
        hub.call(token, "log_meal", request_id="1", **MEAL | {"name": "Суп"})


def test_browser_apps_can_reach_mcp_from_any_site(hub):
    headers = {"Origin": "https://any.example", "Access-Control-Request-Method": "POST",
               "Access-Control-Request-Headers": "authorization"}  # fmt: skip
    assert hub.client.options("/mcp", headers=headers).status_code == 200
    token = hub.connect()["access_token"]
    hub.client.headers["Origin"] = "https://any.example"
    answer = hub.rpc(token, "tools/list")
    assert answer.status_code == 200 and answer.headers["access-control-allow-origin"] == "*"


def test_app_cannot_hide_behind_a_known_address(hub):
    uris = ["https://evil.example/cb", "https://claude.ai/api/mcp/auth_callback"]
    hub.begin("owner@example.com", *uris, name="Чат")
    token = hub.token(re.search(r"code=([^&]+)", hub.target(hub.finish(action="skip", trusted="yes")))[1]).json()
    app = hub.call(token["access_token"], "connection_status")["apps"][0]
    assert (app["name"], app["address"]) == ("Чат", "evil.example")


@pytest.mark.parametrize("scope", ["health offline_access", "openid email", ""])
def test_extra_scopes_do_not_break_login(hub, scope):
    app = hub.client.post("/register", json={
        "client_name": "ChatGPT", "redirect_uris": CHATGPT, "token_endpoint_auth_method": "none", "scope": scope,
        "grant_types": ["authorization_code", "refresh_token", "urn:ietf:params:oauth:grant-type:jwt-bearer"],
        "response_types": ["code"],
    })  # fmt: skip
    assert app.status_code == 201 and app.json()["scope"] == "health"
    step = hub.client.get("/authorize", params={
        "client_id": app.json()["client_id"], "redirect_uri": CHATGPT[0], "response_type": "code", "state": "s",
        "code_challenge": "c" * 43, "code_challenge_method": "S256", "scope": scope,
    })  # fmt: skip
    assert "/login?id=" in step.headers["location"]


def test_owner_sees_login_steps_without_secrets(hub):
    access = hub.connect()["access_token"]
    assert hub.register("javascript:alert(1)").status_code == 400
    assert hub.token("wrong").status_code == 400
    steps = hub.call(access, "connection_status")["recent_login_steps"]
    assert [(s["step"], s["result"]) for s in steps] == [
        ("register", "ok"), ("authorize", "ok"), ("token", "ok"),
        ("register", "invalid_redirect_uri"), ("token", "invalid_grant"),
    ]  # fmt: skip
    hub.call(access, "manage_access", action="add", email="guest@example.com")
    guest = hub.connect("guest@example.com")["access_token"]
    assert "recent_login_steps" not in hub.call(guest, "connection_status")

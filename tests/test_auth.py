import re

import pytest
from conftest import CALLBACK


def test_full_login_issues_working_token(hub):
    tokens = hub.connect()
    names = {t["name"] for t in hub.rpc(tokens["access_token"], "tools/list").json()["result"]["tools"]}
    assert {"log_meal", "get_day_balance", "connect_garmin", "backup_now"} <= names


def test_mcp_requires_token_and_points_to_metadata(hub):
    response = hub.rpc("nope", "tools/list")
    assert response.status_code == 401
    link = re.search(r'resource_metadata="([^"]+)"', response.headers["www-authenticate"])[1]
    meta = hub.client.get(link).json()
    assert meta["resource"] == hub.config.mcp_url
    issuer = hub.client.get("/.well-known/oauth-authorization-server").json()
    assert issuer["issuer"] == hub.config.public_url == meta["authorization_servers"][0]
    assert issuer["code_challenge_methods_supported"] == ["S256"]


@pytest.mark.parametrize("uri", ["http://evil.example/cb", "http://localhost:1@evil.example/", "https://a@b.example/",
                                 "https://a.example/#x", "javascript:alert(1)", "data:text/html,x"])  # fmt: skip
def test_unsafe_redirects_are_refused(hub, uri):
    assert hub.register(uri).status_code == 400


def test_stranger_and_unverified_email_are_refused(hub, world):
    assert hub.begin("stranger@example.com").status_code == 403
    world.verified = False
    assert hub.begin("owner@example.com").status_code == 403
    assert hub.user("stranger@example.com") is None


def test_login_belongs_to_the_browser_that_started_it(hub):
    hub.begin("owner@example.com")
    hub.client.cookies.clear()
    assert hub.finish(action="skip").status_code == 400
    assert hub.client.get("/google/callback", params={"state": hub.login, "code": "x"}).status_code == 400


def test_cannot_finish_before_google(hub):
    hub.begin("stranger@example.com")
    assert hub.finish(action="skip").status_code == 400


def test_code_works_once_and_refresh_rotates(hub):
    hub.begin("owner@example.com")
    done = hub.finish(action="skip")
    assert hub.target(done).startswith(CALLBACK)
    code = re.search(r"code=([^&]+)", hub.target(done))[1]
    first = hub.token(code)
    assert first.status_code == 200
    assert hub.token(code).status_code == 400
    form = {"grant_type": "refresh_token", "refresh_token": first.json()["refresh_token"], "client_id": hub.client_id}
    second = hub.client.post("/token", data=form).json()
    assert second["refresh_token"] != first.json()["refresh_token"]
    assert hub.rpc(second["access_token"], "tools/list").status_code == 200


def test_bad_garmin_key_shows_error_and_is_not_saved(hub):
    hub.begin("owner@example.com")
    page = hub.finish(action="key", key="bad-key")
    assert page.status_code == 400 and "не принял ключ" in page.text and "bad-key" not in page.text
    assert hub.user()["garmin_key"] is None


def test_key_is_kept_when_garmin_is_down(hub, world):
    world.status["personal-api-key/token"] = 500
    tokens = hub.connect()
    status = hub.call(tokens["access_token"], "connection_status")
    assert status["garmin"]["connected"] and "500" in status["garmin"]["error"]


def test_secrets_are_encrypted(hub):
    tokens = hub.connect()
    raw = b"".join(p.read_bytes() for p in hub.config.data_dir.glob("health.db*"))
    assert b"good-key" not in raw and tokens["access_token"].encode() not in raw


def test_garmin_link_replaces_key_once(hub):
    access = hub.connect(key=None)["access_token"]
    assert hub.user()["garmin_key"] is None
    link = hub.call(access, "connect_garmin")["url"]
    assert hub.client.get(link).status_code == 200
    form = {"id": link.split("id=")[1], "key": "good-2", "timezone": "Europe/Madrid"}
    assert "подключён" in hub.client.post("/garmin", data=form).text
    assert hub.user()["timezone"] == "Europe/Madrid"
    assert hub.client.post("/garmin", data=form).status_code == 400


def test_owner_invites_and_removes(hub):
    owner = hub.connect()["access_token"]
    hub.call(owner, "manage_access", action="add", email="Friend@example.com")
    friend = hub.connect("friend@example.com")["access_token"]
    with pytest.raises(AssertionError, match="только владелец"):
        hub.call(friend, "manage_access", action="list")
    hub.call(owner, "manage_access", action="remove", email="friend@example.com")
    assert hub.rpc(friend, "tools/list").status_code == 401


def test_page_offers_to_continue_without_garmin(hub):
    page = hub.begin("owner@example.com").text
    assert "Продолжить без Garmin" in page and "не обязательны" in page


def test_key_is_not_lost_when_enter_presses_first_button(hub):
    hub.begin("owner@example.com")
    assert hub.finish(action="skip", key="good-key").status_code == 200
    assert hub.user()["garmin_key"]

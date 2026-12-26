import re

import pytest


@pytest.mark.parametrize("path", ["/", "/privacy", "/terms"])
def test_public_pages_open_without_login(hub, path):
    page = hub.client.get(path)
    assert page.status_code == 200
    assert "Health Hub" in page.text
    assert "set-cookie" not in page.headers
    # Почта владельца не должна попасть в открытый доступ.
    assert hub.config.owner_email not in page.text
    for link in re.findall(r'href="(/[^"]*)"', page.text):
        assert hub.client.get(link).status_code == 200


def test_home_and_consent_link_to_privacy(hub):
    assert 'href="/privacy"' in hub.client.get("/").text
    assert 'href="/privacy"' in hub.begin("owner@example.com").text


def test_policy_names_every_google_permission(hub):
    text = hub.client.get("/privacy").text
    assert "drive.file" in text and "Limited Use" in text

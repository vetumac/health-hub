import re
import subprocess
from datetime import datetime
from pathlib import Path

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


def test_healthz_shows_version_and_start_time(hub, monkeypatch):
    monkeypatch.setattr("healthhub.web.COMMIT", "0123456789abcdef")
    body = hub.client.get("/healthz").json()
    assert body["status"] == "ok" and body["version"] == "0123456"
    assert datetime.fromisoformat(body["started_at"]).tzinfo


def test_archive_for_build_contains_commit(tmp_path):
    root = Path(__file__).parent.parent
    for name in ("healthhub/version.py", ".gitattributes"):
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_bytes((root / name).read_bytes())

    def git(*args):
        identity = ["-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
        return subprocess.run(["git", *identity, *args], cwd=tmp_path, check=True, capture_output=True).stdout

    git("init", "-q")
    git("add", "-A")
    git("commit", "-qm", "1")
    commit = git("rev-parse", "HEAD").decode().strip()
    archive = git("archive", commit, "healthhub/version.py")
    assert f'_ARCHIVED = "{commit}"'.encode() in archive

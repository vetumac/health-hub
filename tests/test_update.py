"""deploy/update.sh с настоящим git и поддельными docker, systemctl и curl."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent

# Состояние поддельного Docker лежит в файлах: tag-* (образ), running, data/ (том /data).
DOCKER = r"""#!/usr/bin/env python3
import os, pathlib, re, subprocess, sys
w = pathlib.Path(os.environ["FAKE"])
a = sys.argv[1:]
with open(w / "log", "a") as f: f.write(" ".join(a) + "\n")
tag = lambda n: w / ("tag-" + n.replace(":", "_"))
def image(n): return tag(n).read_text() if tag(n).exists() else n
if a[0] == "build":
    sys.stdin.buffer.read()
    if (w / "build-breaks").exists(): sys.exit(1)
    tag(a[2]).write_text(a[4].split("=")[1])
elif a[0] == "tag": tag(a[2]).write_text(image(a[1]))
elif a[0] == "inspect": print((w / "container").read_text())
elif a[0] == "compose":
    c = a[1]
    running = w / "running"
    if c == "ps":
        if a[-1] == "caddy" or ("-aq" in a and (w / "container").exists()) or running.exists(): print("id")
    elif c == "stop": running.unlink(missing_ok=True)
    elif c == "up" and a[-1] != "caddy":
        v = image("health-hub-app")
        (w / "container").write_text(v)
        running.touch()
        if v == os.environ.get("BAD"): (w / "data/health.db").write_text("испорчена")
        if v == os.environ.get("POWER_LOSS"): os.kill(os.getppid(), 9)
    elif c == "run":
        subprocess.run(["sh", "-euc", a[-1].replace("/data", str(w / "data"))], check=True)
    elif c == "exec": sys.exit((w / "container").read_text() == os.environ.get("BAD"))
"""
CURL = '#!/bin/sh\ncat "$FAKE/checks"\n'


class Server:
    def __init__(self, tmp: Path):
        self.tmp, self.fake, self.dir = tmp, tmp / "fake", tmp / "server"
        self.origin = tmp / "origin"
        for d in ("fake/data", "units", "bin", "origin"):
            (tmp / d).mkdir(parents=True)
        for name, body in {"docker": DOCKER, "curl": CURL, "systemctl": "#!/bin/sh\n"}.items():
            (tmp / "bin" / name).write_text(body)
            (tmp / "bin" / name).chmod(0o755)
        shutil.copytree(ROOT / "deploy", self.origin / "deploy")
        (self.origin / ".gitignore").write_text(".env\n")
        self.git("init", "-q", "-b", "live")
        self.old = self.commit("1")
        subprocess.run(["git", "clone", "-q", self.origin, self.dir], check=True)
        (self.dir / ".env").write_text("GOOGLE_CLIENT_SECRET=x\n")
        (self.fake / "container").write_text(self.old)
        (self.fake / "tag-health-hub-app").write_text(self.old)
        (self.fake / "running").touch()
        self.db = self.fake / "data/health.db"
        self.db.write_text("данные")
        self.checks("success")

    def git(self, *args: str, cwd: Path | None = None) -> str:
        identity = ["-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
        done = subprocess.run(["git", *identity, *args], cwd=cwd or self.origin, check=True, capture_output=True)
        return done.stdout.decode().strip()

    def commit(self, text: str) -> str:
        (self.origin / "version").write_text(text)
        self.git("add", "-A")
        self.git("commit", "-qm", text)
        return self.git("rev-parse", "HEAD")

    def checks(self, conclusion: str | None) -> None:
        status = "completed" if conclusion else "in_progress"
        (self.fake / "checks").write_text(json.dumps({"check_runs": [{"status": status, "conclusion": conclusion}]}))

    def update(self, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        (self.fake / "log").write_text("")
        env = {
            **os.environ, "PATH": f"{self.tmp / 'bin'}:{os.environ['PATH']}", "FAKE": str(self.fake),
            "HH_STATE": str(self.tmp / "state"), "HH_UNITS": str(self.tmp / "units"), "HH_BIN": str(self.tmp / "bin"),
            "HH_START_TIMEOUT": "1", "HH_SETTLE": "0", **env,
        }  # fmt: skip
        command = ["bash", str(self.dir / "deploy/update.sh"), *args]
        return subprocess.run(command, env=env, capture_output=True, text=True, timeout=60)

    @property
    def version(self) -> str:
        assert (self.fake / "running").exists()
        version = (self.fake / "container").read_text()
        assert self.git("rev-parse", "HEAD", cwd=self.dir) == version
        return version

    @property
    def log(self) -> str:
        return (self.fake / "log").read_text()


@pytest.fixture
def server(tmp_path):
    return Server(tmp_path)


def test_new_version_is_installed_once(server):
    new = server.commit("2")
    done = server.update("--auto")
    assert done.returncode == 0, done.stdout + done.stderr
    assert server.version == new and server.db.read_text() == "данные"
    server.update("--auto")
    assert "build" not in server.log and "stop" not in server.log


@pytest.mark.parametrize("conclusion", ["failure", None])
def test_version_without_green_tests_waits(server, conclusion):
    new = server.commit("2")
    server.checks(conclusion)
    assert server.update("--auto").returncode == 0
    assert server.version == server.old and "stop" not in server.log
    server.checks("success")
    server.update("--auto")
    assert server.version == new


def test_broken_version_is_rolled_back_and_skipped(server):
    bad = server.commit("2")
    done = server.update("--auto", BAD=bad)
    assert done.returncode == 1 and "данные на месте" in done.stdout, done.stdout + done.stderr
    assert server.version == server.old and server.db.read_text() == "данные"
    server.update("--auto", BAD=bad)
    assert "stop" not in server.log and "build" not in server.log
    fixed = server.commit("3")
    server.update("--auto", BAD=bad)
    assert server.version == fixed


def test_interrupted_update_is_rolled_back_by_next_run(server):
    new = server.commit("2")
    assert server.update("--auto", POWER_LOSS=new).returncode != 0
    (server.fake / "running").unlink()
    server.db.write_text("оборвана")
    server.update("--auto")
    assert server.version == server.old and server.db.read_text() == "данные"


def test_failed_build_does_not_touch_server(server):
    server.commit("2")
    (server.fake / "build-breaks").touch()
    assert server.update("--auto").returncode == 1
    assert server.version == server.old and "stop" not in server.log


def test_stopped_server_is_not_started(server):
    server.commit("2")
    (server.fake / "running").unlink()
    server.update("--auto")
    assert not (server.fake / "running").exists()


def test_first_manual_run_after_git_pull_enables_timer(server):
    new = server.commit("2")
    server.git("pull", "-q", cwd=server.dir)
    (server.fake / "container").write_text("")  # образ прежнего способа без номера версии
    done = server.update()
    assert "АВТООБНОВЛЕНИЕ ВКЛЮЧЕНО" in done.stdout, done.stdout + done.stderr
    assert server.version == new and (server.tmp / "bin/hh-update").is_symlink()

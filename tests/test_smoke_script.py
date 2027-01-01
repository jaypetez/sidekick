"""Tests for scripts/smoke_test_web_only.py, without starting the real bot."""

from __future__ import annotations

import importlib.util
import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest
from dotenv import load_dotenv

from sidekick.util import slack_configured

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "smoke_test_web_only.py"


@pytest.fixture
def smoke():
    spec = importlib.util.spec_from_file_location("smoke_test_web_only", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_dotenv_cannot_refill_what_the_script_blanks(smoke, tmp_path, monkeypatch):
    names = ("TELEGRAM_BOT_TOKEN", "REMINDER_CHAT_ID", "SLACK_BOT_TOKEN", "SLACK_APP_TOKEN")
    dotenv = tmp_path / ".env"
    dotenv.write_text("".join(f"{name}=dummy\n" for name in names), encoding="utf-8")
    monkeypatch.delenv("PYTHON_DOTENV_DISABLED", raising=False)

    env = smoke._bot_env(str(tmp_path))
    with monkeypatch.context() as m:
        for name in names:
            m.delenv(name, raising=False)
            if name in env:
                m.setenv(name, env[name])
        before = dict(os.environ)
        try:
            load_dotenv(dotenv)
            assert not slack_configured()
            assert [os.environ.get(name) for name in names] == ["", "", "", ""]
        finally:
            os.environ.clear()
            os.environ.update(before)


def test_uses_a_free_port(smoke, tmp_path):
    """On a fixed port another running Sidekick could answer and pass the test."""
    assert smoke.PORT != 8080
    assert smoke._bot_env(str(tmp_path))["SIDEKICK_WEB_PORT"] == str(smoke.PORT)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", smoke.PORT))


def test_fails_promptly_when_the_dashboard_never_comes_up(smoke, tmp_path, monkeypatch, capsys):
    """The bot keeps running, and a child of it shares its output, like the MCP subprocess."""
    child = "import time; time.sleep(8)"
    bot = (
        "import subprocess, sys, time; print('bot log line', flush=True); "
        f"subprocess.Popen([sys.executable, '-c', {child!r}]); time.sleep(8)"
    )
    real_popen = subprocess.Popen
    started: list[subprocess.Popen[bytes]] = []

    def fake_popen(_cmd, **kwargs):
        started.append(real_popen([sys.executable, "-c", bot], **kwargs))
        return started[0]

    monkeypatch.setattr(smoke.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(smoke, "READY_TIMEOUT_SECONDS", 1.0)
    monkeypatch.setattr(smoke, "BASE_URL", "http://127.0.0.1:1")  # nothing listens here

    begin = smoke.time.monotonic()
    assert smoke._run(str(tmp_path)) == 1
    assert smoke.time.monotonic() - begin < 6
    assert started[0].poll() is not None
    assert "bot log line" in capsys.readouterr().out

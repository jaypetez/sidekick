import os
from unittest.mock import MagicMock

import pytest

# Set dummy env vars before any sidekick imports
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key-not-real")
os.environ.setdefault("TIMEZONE", "America/Chicago")


@pytest.fixture(autouse=True)
def isolated_runtime_config(tmp_path, monkeypatch):
    """Point :mod:`sidekick.runtime_config` at a per-test tmp file.

    Auto-applied to every test so writes through ``runtime_config.set_value``
    can't leak across tests or onto the developer's real ``~/.config``.
    """
    from sidekick import runtime_config

    path = str(tmp_path / "runtime.json")
    runtime_config.use_path(path)
    yield path
    runtime_config.use_path(None)
    runtime_config.reset_cache()


@pytest.fixture(autouse=True)
def isolated_db(tmp_path, monkeypatch):
    """Point the default SQLite path at a per-test file.

    Stores built without an explicit path or connection (the web app's task
    store, the agent's memory store) would otherwise open the developer's
    real ``$SIDEKICK_CONFIG_DIR/sidekick.db``.
    """
    monkeypatch.setenv("SIDEKICK_DB_PATH", str(tmp_path / "sidekick.db"))


@pytest.fixture
def mock_scheduler():
    scheduler = MagicMock()
    scheduler.get_jobs.return_value = []
    return scheduler


@pytest.fixture
def mock_bot():
    return MagicMock()


@pytest.fixture
def tmp_reminders_file(tmp_path, monkeypatch):
    """Patch REMINDERS_FILE to an isolated temp file."""
    path = str(tmp_path / "reminders.json")
    monkeypatch.setattr("sidekick.reminders.REMINDERS_FILE", path)
    return path


@pytest.fixture(autouse=True)
def no_waits_between_scheduled_sends(monkeypatch):
    """A test whose Telegram or calendar fails must not wait minutes for the retries."""
    monkeypatch.setattr("sidekick.reminders.SEND_RETRY_DELAYS_SECONDS", (0, 0, 0))

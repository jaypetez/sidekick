"""sidekick-webhook CLI against a fake Chronary client."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from sidekick import webhook_cli

URL = "https://hooks.example.com/webhooks/chronary"


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setattr(webhook_cli, "load_dotenv", lambda: None)
    monkeypatch.setenv("SIDEKICK_CONFIG_DIR", str(tmp_path))
    monkeypatch.delenv("CHRONARY_WEBHOOK_SECRET", raising=False)
    monkeypatch.setenv("CHRONARY_API_KEY", "chr_sk_test")
    monkeypatch.setenv("CHRONARY_CALENDAR_ID", "cal_1")
    monkeypatch.setenv("PRE_EVENT_REMINDER_MINUTES", "15")
    monkeypatch.delenv("CHRONARY_WEBHOOK_ID", raising=False)


def _run(argv, client):
    return webhook_cli.main(argv, client_factory=lambda _key: client)


def test_register_creates_subscription_and_sets_calendar_default(env, capsys):
    client = MagicMock()
    client.webhooks.create.return_value = SimpleNamespace(id="wh_1", secret="whsec_abc")

    assert _run(["register", "--url", URL], client) == 0

    client.webhooks.create.assert_called_once_with(url=URL, events=["event.reminder"])
    client.calendars.update.assert_called_once_with("cal_1", default_reminders=[15])
    out = capsys.readouterr().out
    assert "CHRONARY_WEBHOOK_ID=wh_1" in out
    # The secret is stored owner-only, never printed (scrollback / CI logs).
    assert "whsec_abc" not in out
    from sidekick.webhooks import load_webhook_secret, secret_file_path

    assert secret_file_path().read_text() == "whsec_abc"
    assert load_webhook_secret() == "whsec_abc"


def test_register_keeps_id_and_secret_when_calendar_update_fails(env, capsys):
    from chronary import APIConnectionError

    from sidekick.webhooks import load_webhook_secret

    client = MagicMock()
    client.webhooks.create.return_value = SimpleNamespace(id="wh_1", secret="whsec_abc")
    client.calendars.update.side_effect = APIConnectionError("calendar not found")

    assert _run(["register", "--url", URL], client) == 1

    out = capsys.readouterr().out
    assert "CHRONARY_WEBHOOK_ID=wh_1" in out
    assert "calendar not found" in out
    assert "whsec_abc" not in out
    assert load_webhook_secret() == "whsec_abc"


def test_register_prints_id_when_secret_cannot_be_saved(env, monkeypatch, capsys):
    monkeypatch.setattr(webhook_cli, "write_private_file", MagicMock(side_effect=OSError("full")))
    client = MagicMock()
    client.webhooks.create.return_value = SimpleNamespace(id="wh_1", secret="whsec_abc")
    with pytest.raises(OSError, match="full"):
        _run(["register", "--url", URL], client)
    assert "Registered webhook wh_1" in capsys.readouterr().out


def test_register_creates_nothing_without_a_config_dir(env, monkeypatch, tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("")
    monkeypatch.setenv("SIDEKICK_CONFIG_DIR", str(blocker / "sub"))
    client = MagicMock()
    with pytest.raises(OSError):
        _run(["register", "--url", URL], client)
    client.webhooks.create.assert_not_called()


@pytest.mark.parametrize("url", ["http://hooks.example.com/webhooks/chronary", "not a url"])
def test_register_requires_https(env, url):
    client = MagicMock()
    assert _run(["register", "--url", url], client) == 2
    client.webhooks.create.assert_not_called()


def test_register_refuses_when_already_configured(env, monkeypatch):
    monkeypatch.setenv("CHRONARY_WEBHOOK_ID", "wh_existing")
    client = MagicMock()
    assert _run(["register", "--url", URL], client) == 2
    client.webhooks.create.assert_not_called()


def test_register_without_lead_time_skips_calendar_update(env, monkeypatch):
    monkeypatch.setenv("PRE_EVENT_REMINDER_MINUTES", "0")
    client = MagicMock()
    client.webhooks.create.return_value = SimpleNamespace(id="wh_1", secret="s")
    assert _run(["register", "--url", URL], client) == 0
    client.calendars.update.assert_not_called()


def test_update_applies_saved_lead_time_to_existing_webhook(env, monkeypatch, capsys):
    from sidekick import runtime_config

    monkeypatch.setenv("CHRONARY_WEBHOOK_ID", "wh_1")
    runtime_config.set_value("PRE_EVENT_REMINDER_MINUTES", "45")  # Settings page
    client = MagicMock()
    assert _run(["update"], client) == 0
    client.calendars.update.assert_called_once_with("cal_1", default_reminders=[45])
    client.webhooks.create.assert_not_called()
    assert "45 minutes" in capsys.readouterr().out


def test_update_with_zero_lead_time_changes_nothing(env, monkeypatch):
    monkeypatch.setenv("PRE_EVENT_REMINDER_MINUTES", "0")
    client = MagicMock()
    assert _run(["update"], client) == 0
    client.calendars.update.assert_not_called()


def test_register_refusal_points_to_update(env, monkeypatch, capsys):
    monkeypatch.setenv("CHRONARY_WEBHOOK_ID", "wh_existing")
    assert _run(["register", "--url", URL], MagicMock()) == 2
    assert "sidekick-webhook update" in capsys.readouterr().out


def test_settings_hint_names_a_real_command():
    import re
    from pathlib import Path

    template = Path(webhook_cli.__file__).parent / "web" / "templates" / "settings.html"
    hint = template.read_text(encoding="utf-8").split('name="PRE_EVENT_REMINDER_MINUTES"')[1]
    match = re.search(r"sidekick-webhook (\w+)", hint)
    assert match is not None and match[1] == "update"
    assert match[1] in webhook_cli.COMMANDS


def test_status_reports_deactivation(env, monkeypatch, capsys):
    monkeypatch.setenv("CHRONARY_WEBHOOK_ID", "wh_1")
    client = MagicMock()
    client.webhooks.get.return_value = SimpleNamespace(
        url=URL,
        events=["event.reminder"],
        active=False,
        deactivated_reason="unsafe_destination_url",
    )
    client.webhooks.list_deliveries.return_value = SimpleNamespace(data=[])
    assert _run(["status"], client) == 1
    assert "unsafe_destination_url" in capsys.readouterr().out


def test_test_polls_until_delivered(env, monkeypatch, capsys):
    monkeypatch.setenv("CHRONARY_WEBHOOK_ID", "wh_1")
    monkeypatch.setattr(webhook_cli.time, "sleep", lambda _s: None)
    client = MagicMock()
    client.webhooks.send_test.return_value = SimpleNamespace(delivery_id="whd_t")
    client.webhooks.get_delivery.side_effect = [
        SimpleNamespace(status="pending", last_response_status=None, last_error_code=None),
        SimpleNamespace(status="delivered", last_response_status=200, last_error_code=None),
    ]
    assert _run(["test"], client) == 0
    client.webhooks.send_test.assert_called_once_with("wh_1", event_type="event.reminder")
    assert "delivered" in capsys.readouterr().out


def test_delete(env, monkeypatch):
    monkeypatch.setenv("CHRONARY_WEBHOOK_ID", "wh_1")
    from sidekick.webhooks import load_webhook_secret, secret_file_path

    secret_file_path().write_text("whsec_old")
    client = MagicMock()
    assert _run(["delete"], client) == 0
    client.webhooks.delete.assert_called_once_with("wh_1")
    assert not secret_file_path().exists()
    assert load_webhook_secret() is None


def test_deleting_the_old_webhook_keeps_the_new_secret(env, monkeypatch, capsys):
    from sidekick.webhooks import load_webhook_secret, secret_file_path, secret_owner_path

    client = MagicMock()
    client.webhooks.create.return_value = SimpleNamespace(id="wh_new", secret="whsec_new")
    monkeypatch.setenv("CHRONARY_WEBHOOK_ID", "wh_old")
    assert _run(["register", "--url", URL, "--force"], client) == 0

    assert _run(["delete"], client) == 0
    client.webhooks.delete.assert_called_once_with("wh_old")
    assert load_webhook_secret() == "whsec_new"
    assert "CHRONARY_WEBHOOK_ID=wh_new" in capsys.readouterr().out

    monkeypatch.setenv("CHRONARY_WEBHOOK_ID", "wh_new")
    assert _run(["delete"], client) == 0
    assert not secret_file_path().exists() and not secret_owner_path().exists()


def test_missing_api_key_exits(env, monkeypatch):
    monkeypatch.delenv("CHRONARY_API_KEY")
    with pytest.raises(SystemExit):
        _run(["status"], MagicMock())


def _gone(*_args, **_kwargs):
    from chronary import NotFoundError

    raise NotFoundError("Webhook not found", response=MagicMock(status_code=404))


@pytest.mark.parametrize(
    ("owner", "code", "kept"), [("wh_1", 0, False), ("wh_2", 1, True), (None, 1, True)]
)
def test_delete_cleans_up_after_a_webhook_that_is_already_gone(
    env, monkeypatch, capsys, owner, code, kept
):
    """Only its own secret: a 404 can also mean a mistyped id."""
    from sidekick.webhooks import secret_file_path, secret_owner_path

    monkeypatch.setenv("CHRONARY_WEBHOOK_ID", "wh_1")
    secret_file_path().write_text("whsec_abc")
    if owner:
        secret_owner_path().write_text(owner)
    client = MagicMock()
    client.webhooks.delete.side_effect = _gone

    assert _run(["delete"], client) == code
    assert secret_file_path().exists() is kept
    out = capsys.readouterr().out
    assert "whsec_abc" not in out
    # Never advise to remove the secret of another, live webhook.
    assert ("remove" in out and "yourself" in out) is (owner is None)


@pytest.mark.parametrize("command", ["status", "test"])
def test_missing_webhook_is_reported_without_a_traceback(env, monkeypatch, capsys, command):
    monkeypatch.setenv("CHRONARY_WEBHOOK_ID", "wh_1")
    client = MagicMock()
    client.webhooks.get.side_effect = client.webhooks.send_test.side_effect = _gone

    assert _run([command], client) == 1
    assert "not found" in capsys.readouterr().err

"""Tests for the env helpers in sidekick.util and SlackPlatform.is_running."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from sidekick import util


@pytest.mark.parametrize(
    ("host", "expected"),
    [("127.0.0.1", True), (" LOCALHOST ", True), ("::1", True), ("0.0.0.0", False)],
)
def test_is_loopback_host(host, expected):
    assert util.is_loopback_host(host) is expected


def test_web_auth_token(monkeypatch):
    monkeypatch.setenv("SIDEKICK_WEB_AUTH_TOKEN", "  abc  ")
    assert util.web_auth_token() == "abc"
    monkeypatch.setenv("SIDEKICK_WEB_AUTH_TOKEN", "   ")
    assert util.web_auth_token() is None


def test_web_bind(monkeypatch):
    monkeypatch.delenv("SIDEKICK_WEB_HOST", raising=False)
    monkeypatch.delenv("SIDEKICK_WEB_PORT", raising=False)
    assert util.web_bind() == ("127.0.0.1", 8080)
    monkeypatch.setenv("SIDEKICK_WEB_PORT", "nope")
    with pytest.raises(ValueError):
        util.web_bind()


def test_slack_configured(monkeypatch):
    monkeypatch.setenv("SLACK_BOT_TOKEN", "x")
    monkeypatch.delenv("SLACK_APP_TOKEN", raising=False)
    assert util.slack_configured() is False
    monkeypatch.setenv("SLACK_APP_TOKEN", "y")
    assert util.slack_configured() is True


def test_slack_platform_is_running():
    from sidekick.platforms.slack import SlackPlatform

    platform = SlackPlatform.__new__(SlackPlatform)
    platform._app_task = None
    assert platform.is_running is False
    task = MagicMock()
    task.done.return_value = False
    platform._app_task = task
    assert platform.is_running is True
    task.done.return_value = True
    assert platform.is_running is False


@pytest.mark.parametrize("blank", ["", "  "])
def test_web_bind_treats_blank_as_unset(monkeypatch, blank):
    """An empty host would listen on every interface."""
    monkeypatch.setenv("SIDEKICK_WEB_HOST", blank)
    monkeypatch.setenv("SIDEKICK_WEB_PORT", blank)
    assert util.web_bind() == ("127.0.0.1", 8080)


@pytest.mark.parametrize("variable", ["HTTP_PROXY", "ALL_PROXY"])
@pytest.mark.parametrize(
    ("url", "proxied"),
    [
        ("http://127.0.0.1:8080", False),
        ("http://localhost:11434", False),
        ("http://[::1]:8080", False),
        ("http://ollama.example:11434", True),
    ],
)
def test_requests_to_this_machine_skip_the_proxy(monkeypatch, variable, url, proxied):
    """The CLI sends the dashboard token, and Ollama gets the whole prompt."""
    import httpx

    from sidekick.cli.client import ApiClient
    from sidekick.llm.ollama import OllamaClient

    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    monkeypatch.setenv(variable, "http://proxy.example:3128")

    for client in (
        ApiClient(base_url=url, token="t")._client,
        OllamaClient(base_url=url)._get_client()._client,
    ):
        direct = client._transport_for_url(httpx.URL(url)) is client._transport
        assert direct is not proxied

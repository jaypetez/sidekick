"""Tests for build_llm_client(): a config no client can be built from."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from sidekick import runtime_config
from sidekick.llm import LLMConfigError, build_llm_client
from sidekick.services import settings as settings_service


@pytest.mark.parametrize(
    ("provider", "env", "value"),
    [
        ("anthropic", "ANTHROPIC_BASE_URL", "https://user:hunter2/x@proxy.test"),
        ("anthropic", "HTTPS_PROXY", "http://user:hunter2#x@proxy.test:3128"),
    ],
)
def test_build_error_and_log_never_quote_a_password(monkeypatch, caplog, provider, env, value):
    """SDK errors such as "Invalid port: 'hunter2'" must not reach chat or the log."""
    monkeypatch.setenv("LLM_PROVIDER", provider)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setenv(env, value)

    with pytest.raises(LLMConfigError, match="server log") as excinfo:
        build_llm_client()

    # Callers log this exception with its traceback, chained errors included.
    assert excinfo.value.__context__ is None
    assert "hunter2" not in str(excinfo.value)
    assert "Could not build the LLM client" in caplog.text
    assert "hunter2" not in caplog.text


def test_malformed_ollama_url_is_named_without_its_password(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "ollama")
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://user:hunter2/x@gpu-box:11434")
    with pytest.raises(LLMConfigError, match="OLLAMA_BASE_URL is not a valid URL") as excinfo:
        build_llm_client()
    assert "hunter2" not in str(excinfo.value)


def test_missing_key_message_is_kept(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "anthropic")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with pytest.raises(LLMConfigError, match="ANTHROPIC_API_KEY is not set"):
        build_llm_client()


@pytest.mark.asyncio
async def test_malformed_ollama_url_is_reported_and_old_client_kept(monkeypatch):
    # From .env, so it is the provider switch that brings the bad URL into use.
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://gpu-box:abc")
    working = MagicMock()
    agent = MagicMock(llm=working)

    result = await settings_service.update({"LLM_PROVIDER": "ollama"}, agent=agent)

    assert result["llm_reloaded"] is False
    assert "OLLAMA_BASE_URL is not a valid URL" in result["llm_error"]
    assert agent.llm is working
    assert runtime_config.get("LLM_PROVIDER") == "ollama"


def test_ollama_client_builds_without_a_server(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "ollama")
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://127.0.0.1:9")
    assert type(build_llm_client()).__name__ == "OllamaClient"

"""Tests for /api/settings endpoints."""

from __future__ import annotations

import pytest

from sidekick import runtime_config


@pytest.mark.asyncio
async def test_settings_index_redacts_anthropic_key(client):
    runtime_config.set_value("ANTHROPIC_API_KEY", "sk-secret-tail")
    resp = await client.get("/api/settings")
    assert resp.status == 200
    payload = await resp.json()
    val = payload["data"]["settings"]["ANTHROPIC_API_KEY"]
    assert isinstance(val, dict)
    assert val["set"] is True
    assert "sk-secret-tail" not in str(val)
    # The full response body must not contain the secret anywhere
    body = await (await client.get("/api/settings")).text()
    assert "sk-secret-tail" not in body


@pytest.mark.asyncio
async def test_settings_index_includes_editable_keys(client):
    resp = await client.get("/api/settings")
    payload = await resp.json()
    assert "OLLAMA_NUM_GPU" in payload["data"]["editable_keys"]
    assert "LLM_PROVIDER" in payload["data"]["editable_keys"]
    assert "TELEGRAM_BOT_TOKEN" not in payload["data"]["editable_keys"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("key", "raw", "shown"),
    [
        ("SIDEKICK_MEMORY_ENABLED", "0", "false"),
        ("SIDEKICK_MEMORY_ENABLED", "Off", "false"),
        ("SIDEKICK_MEMORY_ENABLED", "1", "true"),
        ("SIDEKICK_MEMORY_ENABLED", "", ""),
        ("PRE_EVENT_SOURCE", "Webhook", "webhook"),
        ("PRE_EVENT_SOURCE", "", ""),
    ],
)
async def test_choices_from_env_are_shown_as_one_of_the_options(
    client, monkeypatch, key, raw, shown
):
    monkeypatch.setenv(key, raw)
    data = (await (await client.get("/api/settings")).json())["data"]
    assert data["settings"][key] == shown


@pytest.mark.asyncio
async def test_settings_update_persists_value(client):
    resp = await client.patch("/api/settings", json={"OLLAMA_NUM_GPU": "999"})
    assert resp.status == 200
    payload = await resp.json()
    assert "OLLAMA_NUM_GPU" in payload["data"]["applied"]
    assert runtime_config.get("OLLAMA_NUM_GPU") == "999"


@pytest.mark.asyncio
async def test_settings_update_clears_with_empty_string(client, monkeypatch):
    monkeypatch.delenv("OLLAMA_NUM_GPU", raising=False)
    runtime_config.set_value("OLLAMA_NUM_GPU", "42")
    resp = await client.patch("/api/settings", json={"OLLAMA_NUM_GPU": ""})
    assert resp.status == 200
    assert runtime_config.get("OLLAMA_NUM_GPU") is None


@pytest.mark.asyncio
async def test_settings_update_rejects_non_editable_key(client):
    resp = await client.patch("/api/settings", json={"TELEGRAM_BOT_TOKEN": "abc"})
    assert resp.status == 400
    payload = await resp.json()
    assert payload["error"]["code"] == "invalid_setting"


@pytest.mark.asyncio
async def test_settings_update_triggers_llm_rebuild(client, bot_data, monkeypatch):
    """Updating CLAUDE_MODEL should call build_llm_client() and swap agent.llm."""
    from sidekick.services import llm as llm_service

    rebuilt = type("LLM", (), {"model": "claude-new"})()
    monkeypatch.setattr(llm_service, "build_llm_client", lambda: rebuilt)
    resp = await client.patch("/api/settings", json={"CLAUDE_MODEL": "claude-new"})
    assert resp.status == 200
    payload = await resp.json()
    assert payload["data"]["llm_reloaded"] is True
    assert bot_data["agent"].llm is rebuilt


@pytest.mark.asyncio
async def test_unusable_llm_config_is_saved_but_reported(client, bot_data, monkeypatch):
    """No key for the chosen provider: keep the value and old client, but say so."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    old = bot_data["agent"].llm
    resp = await client.patch("/api/settings", json={"LLM_PROVIDER": "anthropic"})
    assert resp.status == 200
    data = (await resp.json())["data"]
    assert data["llm_reloaded"] is False
    assert "ANTHROPIC_API_KEY is not set" in data["llm_error"]
    assert runtime_config.get("LLM_PROVIDER") == "anthropic"
    assert bot_data["agent"].llm is old

    # Test LLM checks the saved config, not the old client that still works.
    resp = await client.post("/api/settings/test-llm")
    assert resp.status == 502
    assert "ANTHROPIC_API_KEY is not set" in (await resp.json())["error"]["message"]


@pytest.mark.asyncio
async def test_settings_update_requires_json_object(client):
    resp = await client.patch(
        "/api/settings", data="just a string", headers={"Content-Type": "application/json"}
    )
    # Either invalid_json (parse error) or invalid_body (string instead of object)
    payload = await resp.json()
    assert payload["error"]["code"] in {"invalid_json", "invalid_body"}


@pytest.mark.asyncio
async def test_settings_update_requires_non_empty(client):
    resp = await client.patch("/api/settings", json={})
    assert resp.status == 400
    payload = await resp.json()
    assert payload["error"]["code"] == "missing_field"


@pytest.mark.asyncio
async def test_personality_get_returns_current_and_presets(client, bot_data):
    bot_data["agent"].personality = "arr matey"
    resp = await client.get("/api/personality")
    assert resp.status == 200
    payload = await resp.json()
    assert payload["data"]["current"] == "arr matey"
    assert "pirate" in payload["data"]["presets"]


@pytest.mark.asyncio
async def test_personality_update_calls_agent(client, bot_data):
    bot_data["agent"].set_personality = lambda style: "snarky"
    resp = await client.patch("/api/personality", json={"style": "snarky"})
    assert resp.status == 200
    payload = await resp.json()
    assert payload["data"]["label"] == "snarky"


@pytest.mark.asyncio
async def test_test_llm_returns_probe_result(client, bot_data, monkeypatch):
    async def fake_probe(*, prompt="..."):
        return {"ok": True, "reply": "OK", "model": "test", "provider": "T"}

    monkeypatch.setattr("sidekick.web.api.settings.llm_service.probe", fake_probe)
    resp = await client.post("/api/settings/test-llm")
    assert resp.status == 200
    payload = await resp.json()
    assert payload["data"]["reply"] == "OK"


@pytest.mark.asyncio
async def test_test_llm_returns_502_on_probe_failure(client, monkeypatch):
    async def fake_probe(*, prompt="..."):
        return {"ok": False, "error": "boom"}

    monkeypatch.setattr("sidekick.web.api.settings.llm_service.probe", fake_probe)
    resp = await client.post("/api/settings/test-llm")
    assert resp.status == 502
    payload = await resp.json()
    assert payload["error"]["code"] == "probe_failed"


@pytest.mark.asyncio
async def test_settings_update_rejects_invalid_value(client):
    resp = await client.patch("/api/settings", json={"MORNING_REMINDER_TIME": "25:99"})
    assert resp.status == 400
    payload = await resp.json()
    assert payload["error"]["code"] == "invalid_setting"
    assert "HH:MM" in payload["error"]["message"]


_OLLAMA_URL = "http://user:hunter2@gpu-box:11434"
_OLLAMA_MASKED = "http://***@gpu-box:11434"


@pytest.mark.asyncio
async def test_ollama_url_credentials_are_masked(client):
    resp = await client.patch("/api/settings", json={"OLLAMA_BASE_URL": _OLLAMA_URL})
    assert resp.status == 200
    assert "hunter2" not in await resp.text()
    resp = await client.get("/api/settings")
    assert (await resp.json())["data"]["settings"]["OLLAMA_BASE_URL"] == _OLLAMA_MASKED


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["override", "env"])
async def test_saving_the_masked_ollama_url_keeps_the_password(client, monkeypatch, source):
    monkeypatch.delenv("OLLAMA_BASE_URL", raising=False)
    if source == "env":
        monkeypatch.setenv("OLLAMA_BASE_URL", _OLLAMA_URL)
    else:
        runtime_config.set_value("OLLAMA_BASE_URL", _OLLAMA_URL)
    shown = (await (await client.get("/api/settings")).json())["data"]["settings"]

    resp = await client.patch(
        "/api/settings",
        json={"OLLAMA_BASE_URL": shown["OLLAMA_BASE_URL"], "OLLAMA_MODEL": "m"},
    )
    assert resp.status == 200
    assert (await resp.json())["data"]["applied"] == ["OLLAMA_MODEL"]
    assert runtime_config.get("OLLAMA_BASE_URL") == _OLLAMA_URL
    # A value from .env must not be copied into runtime.json either.
    assert runtime_config.source("OLLAMA_BASE_URL") == source


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "edited",
    [
        "http://***@other-host:11434",
        "https://***@gpu-box:11434",
        "http://user:***@gpu-box:11434",
        "***@gpu-box:11434",
    ],
)
async def test_edited_masked_ollama_url_is_rejected(client, edited):
    runtime_config.set_value("OLLAMA_BASE_URL", _OLLAMA_URL)
    resp = await client.patch(
        "/api/settings", json={"OLLAMA_BASE_URL": edited, "OLLAMA_MODEL": "m"}
    )
    assert resp.status == 400
    body = await resp.json()
    assert "masked" in body["error"]["message"]
    assert "hunter2" not in str(body)
    assert runtime_config.get("OLLAMA_BASE_URL") == _OLLAMA_URL
    assert runtime_config.get("OLLAMA_MODEL") != "m"


@pytest.mark.asyncio
@pytest.mark.parametrize("new", ["http://other-host:11434", "http://bob:swordfish@gpu-box:11434"])
async def test_ollama_url_can_be_replaced_or_cleared(client, monkeypatch, new):
    monkeypatch.delenv("OLLAMA_BASE_URL", raising=False)
    runtime_config.set_value("OLLAMA_BASE_URL", _OLLAMA_URL)
    assert (await client.patch("/api/settings", json={"OLLAMA_BASE_URL": new})).status == 200
    assert runtime_config.get("OLLAMA_BASE_URL") == new
    assert (await client.patch("/api/settings", json={"OLLAMA_BASE_URL": ""})).status == 200
    assert runtime_config.get("OLLAMA_BASE_URL") is None

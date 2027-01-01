"""Tests for the LLM lifecycle service."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from sidekick.llm import LLMConfigError
from sidekick.services import llm as llm_service


@pytest.mark.asyncio
async def test_rebuild_client_swaps_agent_llm(monkeypatch):
    agent = MagicMock()
    new_client = MagicMock()
    new_client.model = "claude-haiku-4-5-20251001"
    monkeypatch.setattr(llm_service, "build_llm_client", lambda: new_client)
    assert await llm_service.rebuild_client(agent) is None
    assert agent.llm is new_client


@pytest.mark.asyncio
async def test_rebuild_client_returns_reason_on_construction_failure(monkeypatch):
    agent = MagicMock()
    original_llm = agent.llm

    def boom():
        raise LLMConfigError("API key missing")

    monkeypatch.setattr(llm_service, "build_llm_client", boom)
    assert await llm_service.rebuild_client(agent) == "API key missing"
    # The agent keeps its previous client — we don't trash it on failure
    assert agent.llm is original_llm


@pytest.mark.asyncio
async def test_probe_returns_text_on_success(monkeypatch):
    llm = MagicMock()
    llm.model = "claude-test"
    response = SimpleNamespace(content=[SimpleNamespace(type="text", text="OK")])
    llm.chat = AsyncMock(return_value=response)
    monkeypatch.setattr(llm_service, "build_llm_client", lambda: llm)
    result = await llm_service.probe()
    assert result["ok"] is True
    assert result["reply"] == "OK"
    assert result["model"] == "claude-test"


@pytest.mark.asyncio
async def test_probe_returns_error_on_exception(monkeypatch):
    llm = MagicMock()
    llm.chat = AsyncMock(side_effect=RuntimeError("connection refused: Bearer FAKEVALUE"))
    monkeypatch.setattr(llm_service, "build_llm_client", lambda: llm)
    result = await llm_service.probe()
    assert result["ok"] is False
    assert result["error"] == "connection refused: Bearer [REDACTED]"

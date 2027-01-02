"""Tests for AnthropicClient construction.

The interesting branch is the missing-key path: under LLM_PROVIDER=anthropic
(the default), users without ANTHROPIC_API_KEY set used to get a bare
KeyError from os.environ; now they should get a clear RuntimeError
pointing them at the Ollama escape hatch.
"""

from __future__ import annotations

import pytest


def test_missing_api_key_raises_runtime_error(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    from sidekick.llm.anthropic import AnthropicClient

    with pytest.raises(RuntimeError, match="ANTHROPIC_API_KEY is not set"):
        AnthropicClient()


def test_explicit_api_key_overrides_env(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    from sidekick.llm.anthropic import AnthropicClient

    # Constructor should succeed when api_key is passed explicitly.
    client = AnthropicClient(api_key="sk-test-explicit")
    assert client.model  # default model populated


def test_env_api_key_used_when_no_arg(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-from-env")
    from sidekick.llm.anthropic import AnthropicClient

    client = AnthropicClient()
    assert client.model


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["claude-haiku-4-5-20251001", "claude-opus-4-1@20250805"])
async def test_replies_have_room_for_thinking(model):
    """Thinking counts toward max_tokens; the SDK also caps it per model."""
    import json

    import anthropic
    import httpx2

    from sidekick.llm.anthropic import AnthropicClient

    sent = []

    def answer(request: httpx2.Request) -> httpx2.Response:
        sent.append(json.loads(request.content))
        return httpx2.Response(
            200,
            json={
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "model": model,
                "content": [{"type": "text", "text": "hi"}],
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {"input_tokens": 1, "output_tokens": 1},
            },
        )

    client = AnthropicClient(api_key="sk-test", model=model)
    client._client = anthropic.AsyncAnthropic(
        api_key="sk-test",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(answer)),
    )
    await client.chat(system="s", messages=[{"role": "user", "content": "hi"}], tools=[])

    assert sent[0]["max_tokens"] == 8192

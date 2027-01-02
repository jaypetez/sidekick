"""LLM client abstraction.

Defines the contract every provider (Anthropic, Ollama, ...) implements.
The response type is intentionally `Any` for now: the Anthropic SDK's
response object is consumed directly by the tool-use loop in agent.py.
When Ollama lands in step 7 we'll normalize to a typed LLMResponse.
"""

from abc import ABC, abstractmethod
from typing import Any


class LLMConfigError(RuntimeError):
    """No client can be built from the current settings.

    The message is shown in chat and on the Settings page, so write it here in
    Sidekick; never copy in another library's error text.
    """


class LLMUnavailableError(RuntimeError):
    """A chat reached :class:`UnavailableClient`. Carries an :class:`LLMConfigError`'s message."""


class LLMClient(ABC):
    """Provider-neutral LLM chat surface."""

    model: str

    @abstractmethod
    async def chat(
        self,
        *,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        max_tokens: int = 1024,
    ) -> Any:
        """Run one LLM round-trip and return the provider's raw response.

        Each client has its own default for ``max_tokens``.

        Callers inspect `.stop_reason` and iterate `.content` blocks.
        """


class UnavailableClient(LLMClient):
    """Stands in when the configured client can't be built at startup.

    Lets the rest of Sidekick (above all the Settings page that can fix the
    config) run; every chat fails with the reason until a settings save
    installs a working client.
    """

    model = ""

    def __init__(self, reason: str) -> None:
        self.reason = reason

    async def chat(
        self,
        *,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        max_tokens: int = 1024,
    ) -> Any:
        raise LLMUnavailableError(f"The LLM is not available: {self.reason}")

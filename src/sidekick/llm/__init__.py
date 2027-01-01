"""LLM client surface.

Use `build_llm_client()` to get a configured `LLMClient` for the
current environment — anthropic by default, ollama when
`LLM_PROVIDER=ollama` is set.

Reads through :mod:`sidekick.runtime_config` so values set via the
web settings UI / CLI take effect on the next ``build_llm_client()``
call without a process restart.
"""

import logging
import traceback

from .. import runtime_config
from .base import LLMClient, LLMConfigError, LLMUnavailableError, UnavailableClient

logger = logging.getLogger(__name__)


def build_llm_client() -> LLMClient:
    """Construct the configured LLM client.

    Selection: ``LLM_PROVIDER=anthropic`` (default) | ``ollama``.

    Raises only :class:`LLMConfigError`, whose message is safe to show in chat.
    """
    try:
        return _build()
    except LLMConfigError:
        raise
    except Exception as exc:
        # The SDK's own message can quote part of a password from a base or
        # proxy URL, so neither the log nor the raised error repeats it. The
        # stack (source lines only) still shows which setting was being read.
        logger.error(
            "Could not build the LLM client: %s (message left out, it can quote a password)\n%s",
            type(exc).__name__,
            "".join(traceback.format_tb(exc.__traceback__)),
        )
        reason = (
            f"the LLM client could not be built ({type(exc).__name__}). Check the LLM and "
            "proxy URLs; the server log has more."
        )
    # Outside the handler, so the original isn't attached to (and logged with) it.
    raise LLMConfigError(reason)


def _build() -> LLMClient:
    provider = (runtime_config.get("LLM_PROVIDER") or "anthropic").lower()
    if provider == "ollama":
        from .ollama import OllamaClient

        client = OllamaClient()
        # Normally built on first use. Doing it now (no network) reports a
        # malformed URL here instead of failing every chat.
        client._get_client()
        return client
    # Default and explicit "anthropic".
    from .anthropic import AnthropicClient

    return AnthropicClient()


__all__ = [
    "LLMClient",
    "LLMConfigError",
    "LLMUnavailableError",
    "UnavailableClient",
    "build_llm_client",
]

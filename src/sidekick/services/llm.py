"""LLM lifecycle service.

Rebuilds the agent's LLM client when settings change, and runs a
small probe prompt against the current configuration for the
"Test LLM" button in the settings UI.
"""

from __future__ import annotations

import logging
from typing import Any

from ..llm import LLMConfigError, build_llm_client
from ..logging_setup import redact_error

logger = logging.getLogger(__name__)


async def rebuild_client(agent: Any) -> str | None:
    """Rebuild :attr:`agent.llm` from current :mod:`runtime_config` values.

    Returns ``None`` on success, or the reason if construction failed (e.g.
    the Anthropic key is now missing). Failures are logged but never
    raised: the caller is a settings save and we don't want to lose the
    persisted change just because the client can't connect yet. The caller
    must pass the reason on, or the save looks like it took effect.
    """
    try:
        agent.llm = build_llm_client()
    except LLMConfigError as exc:
        logger.exception("LLM client rebuild failed; agent keeps its previous client")
        return str(exc)
    logger.info(
        "LLM client rebuilt (provider=%s, model=%s)", type(agent.llm).__name__, agent.llm.model
    )
    return None


async def probe(*, prompt: str = "Reply with the single word OK.") -> dict[str, Any]:
    """Send a tiny prompt to verify the saved LLM config actually responds.

    Builds its own client: after a failed reload the agent still holds the
    previous one, which would pass and hide the problem.
    """
    try:
        llm = build_llm_client()
        response = await llm.chat(
            system="You are a connectivity test. Reply tersely.",
            messages=[{"role": "user", "content": prompt}],
            tools=[],
            max_tokens=32,
        )
    except LLMConfigError as exc:
        return {"ok": False, "error": str(exc)}  # our own message, safe as it is
    except Exception as exc:
        return {"ok": False, "error": redact_error(exc)}

    text_parts: list[str] = []
    for block in getattr(response, "content", []) or []:
        if getattr(block, "type", None) == "text":
            text_parts.append(str(getattr(block, "text", "")))
    return {
        "ok": True,
        "model": llm.model,
        "provider": type(llm).__name__,
        "reply": "\n".join(text_parts).strip() or "(no text)",
    }

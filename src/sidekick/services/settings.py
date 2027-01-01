"""Settings service.

Sits on top of :mod:`sidekick.runtime_config` and the agent's personality
config. Mutations through this layer trigger downstream side effects
(rebuild the LLM client when LLM-related keys change). The on-change
hooks themselves are kept in :mod:`sidekick.services.llm` so this module
doesn't pull in the anthropic SDK at import time.
"""

from __future__ import annotations

import logging
from typing import Any

from .. import runtime_config
from ..util import run_sync

logger = logging.getLogger(__name__)

# Keys whose update should trigger an LLM client rebuild. The callable
# is wired up in services/llm.py; we look it up lazily so settings can
# be edited from contexts that don't have the agent (e.g. unit tests).
_LLM_AFFECTING_KEYS = frozenset(
    {
        "LLM_PROVIDER",
        "ANTHROPIC_API_KEY",
        "CLAUDE_MODEL",
        "OLLAMA_BASE_URL",
        "OLLAMA_MODEL",
        "OLLAMA_NUM_CTX",
        "OLLAMA_NUM_GPU",
        "OLLAMA_KEEP_ALIVE",
    }
)


def snapshot(*, redacted: bool = True) -> dict[str, Any]:
    """Return the effective values of every editable key.

    Settings with a fixed set of choices come back as one of those, however
    ``.env`` spells them (``0`` or ``off`` for ``false``), so the Settings page
    can show the current choice.
    """
    from ..storage.sqlite_memory import memory_enabled

    values = runtime_config.as_dict(redacted=redacted)
    if values["SIDEKICK_MEMORY_ENABLED"]:
        values["SIDEKICK_MEMORY_ENABLED"] = "true" if memory_enabled() else "false"
    if values["PRE_EVENT_SOURCE"]:
        values["PRE_EVENT_SOURCE"] = runtime_config.pre_event_source()
    return values


def sources() -> dict[str, str]:
    """Where each editable key's value comes from: override / env / default."""
    return {key: runtime_config.source(key) for key in sorted(runtime_config.EDITABLE_KEYS)}


def defaults() -> dict[str, str | None]:
    """Built-in default for each editable key (``None`` = no default)."""
    from ..config_catalog import get_spec

    out: dict[str, str | None] = {}
    for key in sorted(runtime_config.EDITABLE_KEYS):
        spec = get_spec(key)
        out[key] = spec.default if spec is not None else None
    return out


# Keys the built-in reminder jobs read; saving one re-applies them live.
_REMINDER_KEYS = frozenset(
    {"MORNING_REMINDER_TIME", "PRE_EVENT_REMINDER_MINUTES", "PRE_EVENT_SOURCE"}
)


async def update(
    changes: dict[str, str],
    *,
    agent: Any | None = None,
    scheduler: Any | None = None,
) -> dict[str, Any]:
    """Apply a batch of settings changes.

    All or nothing: a bad key or value, or a failed write to disk, rejects the
    whole batch instead of leaving it half-applied.
    Empty-string values mean "remove the override" (so a user can clear an
    API key from the UI by submitting an empty field). A URL sent back exactly
    as shown, with its credentials masked, is left as it is and not listed in
    ``applied``.

    Returns ``{"applied": [...], "llm_reloaded": bool, "llm_error": str | None,
    "restart_required": [...]}``. ``llm_error`` is set when the change was
    saved but no LLM client could be built from it.
    """
    changes = {k: v for k, v in changes.items() if not runtime_config.is_masked_current(k, v)}
    runtime_config.update(changes)

    llm_reloaded = False
    llm_error: str | None = None
    if agent is not None and _LLM_AFFECTING_KEYS & changes.keys():
        from . import llm as llm_service

        llm_error = await llm_service.rebuild_client(agent)
        llm_reloaded = llm_error is None

    restart_required = sorted(runtime_config.RESTART_REQUIRED_KEYS & changes.keys())
    # Even if a value is the same as before, so saving again also repairs a job
    # that is out of step with the saved settings.
    reminder_keys = _REMINDER_KEYS & changes.keys()
    if scheduler is not None and reminder_keys:
        from ..reminders import apply_builtin_settings

        pending = apply_builtin_settings(scheduler, reminder_keys)
        restart_required = sorted(set(restart_required) | set(pending))

    return {
        "applied": list(changes),
        "llm_reloaded": llm_reloaded,
        "llm_error": llm_error,
        "restart_required": restart_required,
    }


async def set_personality(agent: Any, style: str) -> str:
    """Apply a personality preset or freeform style. Returns the resolved label."""
    label = await run_sync(agent.set_personality, style)
    return str(label)


def personality(agent: Any) -> dict[str, Any]:
    """Return the agent's current personality and the available presets."""
    from ..agent import PERSONALITY_PRESETS

    return {
        "current": agent.personality or "",
        "presets": [k for k in PERSONALITY_PRESETS if k != "default"],
    }

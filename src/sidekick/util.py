"""Cross-cutting utilities used by both services and web handlers."""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Callable
from typing import Any, Final, TypeVar

T = TypeVar("T")

logger = logging.getLogger(__name__)

# Hosts the web dashboard treats as local-only (no auth token required).
LOOPBACK_HOSTS: Final[frozenset[str]] = frozenset({"127.0.0.1", "localhost", "::1"})


def is_loopback_host(host: str) -> bool:
    """True when ``host`` is a loopback address we don't require a token for."""
    return host.strip().lower() in LOOPBACK_HOSTS


def loopback_mounts() -> dict[str, None]:
    """httpx ``mounts`` that keep requests to this machine away from a proxy.

    httpx applies ``HTTP_PROXY`` to loopback addresses too, unless ``NO_PROXY``
    lists them. ``None`` means the client's own, direct connection.
    """
    return {f"all://[{h}]" if ":" in h else f"all://{h}": None for h in LOOPBACK_HOSTS}


def web_auth_token() -> str | None:
    """The dashboard bearer token, or ``None`` when auth is disabled."""
    return os.getenv("SIDEKICK_WEB_AUTH_TOKEN", "").strip() or None


def web_bind() -> tuple[str, int]:
    """Dashboard bind ``(host, port)``. Raises ``ValueError`` on a non-integer port.

    Blank counts as unset: an empty host would listen on every interface.
    """
    host = os.getenv("SIDEKICK_WEB_HOST", "").strip() or "127.0.0.1"
    return host, int(os.getenv("SIDEKICK_WEB_PORT", "").strip() or "8080")


def slack_configured() -> bool:
    """True when both Slack tokens are set (the adapter will be started)."""
    return bool(os.getenv("SLACK_BOT_TOKEN") and os.getenv("SLACK_APP_TOKEN"))


def watch_task(task: asyncio.Task[T], name: str) -> asyncio.Task[T]:
    """Log a background task's crash the moment it happens.

    Without a done-callback, an exception in a fire-and-forget task (the web
    server failing to bind its port, a bad Slack token) is only reported as
    "Task exception was never retrieved" when the task is garbage-collected,
    if at all — the feature just silently isn't there.
    """

    def _report(t: asyncio.Task[T]) -> None:
        if t.cancelled():
            return
        exc = t.exception()
        if exc is not None:
            logger.error("Background task %r crashed", name, exc_info=exc)

    task.add_done_callback(_report)
    return task


async def run_sync(fn: Callable[..., T], *args: Any) -> T:
    """Run a sync provider/store call in the default thread executor.

    Mirrors the ``MCPServer._dispatch`` pattern so synchronous SQLite /
    Chronary calls don't block the shared event loop.
    """
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, fn, *args)

"""Helpers shared across web handlers.

``run_sync`` was promoted to :mod:`sidekick.util` so the new services
layer can use it without taking a dependency on the web package. This
module re-exports it so existing handler imports keep working.
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any

from aiohttp import web
from aiohttp.http_exceptions import HttpProcessingError

from ..util import run_sync

if TYPE_CHECKING:
    from multidict import MultiDictProxy

__all__ = ["client_ip", "read_form", "run_sync"]


async def read_form(request: web.Request) -> MultiDictProxy[Any]:
    """The submitted form; 400 if it can't be read (bad charset, no boundary, ...)."""
    try:
        return await request.post()
    except (HttpProcessingError, LookupError, RuntimeError, ValueError) as exc:
        # RuntimeError: an unknown Content-Transfer-Encoding of a part.
        raise web.HTTPBadRequest(reason="The form could not be read") from exc


def _trust_proxy() -> bool:
    return os.getenv("SIDEKICK_WEB_TRUST_PROXY", "").strip().lower() in {"1", "true", "yes", "on"}


def client_ip(request: web.Request) -> str:
    """Best-effort client address for rate limiting and logging.

    ``X-Forwarded-For`` is client-controlled, so it is only honored when
    ``SIDEKICK_WEB_TRUST_PROXY`` says a reverse proxy in front of us sets it.
    Otherwise a caller could rotate the header to dodge every rate limit.
    """
    if _trust_proxy():
        xff = request.headers.get("X-Forwarded-For", "")
        first = xff.split(",")[0].strip()
        if first:
            return first
    return request.remote or "unknown"

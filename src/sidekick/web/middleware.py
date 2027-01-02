"""aiohttp middlewares for the dashboard's defense-in-depth layer.

* :func:`add_security_headers` — sets CSP, X-Frame-Options,
  Referrer-Policy, X-Content-Type-Options, Permissions-Policy on every
  response. A response signal, not a middleware.
* :func:`csrf_middleware` — verifies the CSRF token on every
  state-changing request. Reads the token from the form field
  ``_csrf`` or the ``X-CSRF-Token`` header. Skips ``/static/`` and
  ``/health`` so monitoring stays trivial.
* :func:`auth_middleware` — when ``SIDEKICK_WEB_AUTH_TOKEN`` is set,
  requires ``Authorization: Bearer <token>`` on every request except
  ``/static/`` and ``/health``.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Awaitable, Callable
from urllib.parse import quote as _urlquote

from aiohttp import web
from aiohttp_session import get_session

from . import csrf
from .api.envelope import from_http_error
from .auth import (
    LOOPBACK_HOSTS,
    constant_time_equals,
    extract_bearer,
    get_auth_token,
    is_login_path,
    is_public_path,
    is_session_authenticated,
    is_webhook_path,
)
from .helpers import read_form

logger = logging.getLogger(__name__)

# Methods we treat as state-changing and therefore require CSRF for.
STATE_CHANGING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


# Locked-down CSP: htmx is loaded from unpkg.com with SRI, everything
# else is same-origin. ``script-src`` includes ``'unsafe-inline'`` only
# because chat.html and reminders.html ship small inline bootstraps that
# would otherwise break. We pin those scripts via SRI in a future PR.
_CSP = (
    "default-src 'self'; "
    "script-src 'self' https://unpkg.com 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "font-src 'self'; "
    "frame-ancestors 'none'; "
    "base-uri 'self'; "
    "form-action 'self'"
)


async def add_security_headers(_request: web.Request, response: web.StreamResponse) -> None:
    """Add standard browser-security headers to every response.

    An ``on_response_prepare`` handler: a middleware only sees responses that
    are *returned*, so it would miss raised redirects and HTTP errors, and the
    500 aiohttp builds for an unhandled exception.
    """
    headers = response.headers
    headers.setdefault("Content-Security-Policy", _CSP)
    headers.setdefault("X-Content-Type-Options", "nosniff")
    headers.setdefault("X-Frame-Options", "DENY")
    headers.setdefault("Referrer-Policy", "no-referrer")
    headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")


def _host_without_port(host_header: str) -> str:
    """``"localhost:8080"`` → ``"localhost"``; ``"[::1]:8080"`` → ``"::1"``."""
    host = host_header.strip().lower()
    if host.startswith("["):
        return host[1:].split("]", 1)[0]
    if host.count(":") == 1:
        return host.split(":", 1)[0]
    return host


def allowed_hosts() -> frozenset[str]:
    """Hostnames the dashboard answers to when it runs without auth."""
    extra = os.getenv("SIDEKICK_WEB_ALLOWED_HOSTS", "")
    configured = {h.strip().lower() for h in extra.split(",") if h.strip()}
    return LOOPBACK_HOSTS | configured


@web.middleware
async def api_errors_middleware(
    request: web.Request,
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
) -> web.StreamResponse:
    """Give ``/api/*`` the JSON envelope for errors raised by the middlewares below.

    The ``/api`` sub-app wraps its own errors, but a request refused for its
    Host, login or CSRF token never gets that far.
    """
    try:
        return await handler(request)
    except web.HTTPException as exc:
        if exc.status < 400 or not request.path.startswith("/api/"):
            raise
        return from_http_error(exc)


@web.middleware
async def host_check_middleware(
    request: web.Request,
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
) -> web.StreamResponse:
    """Reject requests whose ``Host`` isn't ours — DNS-rebinding defense.

    Without an auth token the dashboard trusts anything that reaches its
    loopback socket. A malicious page can rebind its own hostname to
    127.0.0.1 and then make *same-origin* requests (read ``/_csrf``, POST
    ``/chat``...). Those requests still carry the attacker's hostname in
    ``Host``, so pinning Host to known names closes the hole. With auth on,
    the rebound origin has neither the session cookie nor the bearer token,
    so the check is unnecessary (and would get in the way of reverse proxies).

    Webhook paths are exempt: a tunnel delivers them with its *public*
    hostname, and they authenticate by signature, not by being same-origin.
    """
    if get_auth_token() is None and not is_webhook_path(request.path):
        host = _host_without_port(request.headers.get("Host", ""))
        if host not in allowed_hosts():
            logger.warning("Rejected request with unexpected Host header %r", host)
            raise web.HTTPMisdirectedRequest(
                reason="Unrecognized Host — add it to SIDEKICK_WEB_ALLOWED_HOSTS"
            )
    return await handler(request)


async def _extract_csrf_candidate(request: web.Request) -> str | None:
    """Return the CSRF token candidate from the request, or None."""
    header = request.headers.get(csrf.HEADER_NAME)
    if header:
        return header.strip() or None
    ctype = request.headers.get("Content-Type", "")
    if ctype.startswith("application/x-www-form-urlencoded") or ctype.startswith(
        "multipart/form-data"
    ):
        form = await read_form(request)
        value = form.get(csrf.FORM_FIELD)
        if isinstance(value, str):
            return value.strip() or None
    return None


def _has_valid_bearer(request: web.Request) -> bool:
    """True when auth is enabled and the request's bearer token matches it."""
    expected = get_auth_token()
    if expected is None:
        return False
    candidate = extract_bearer(request.headers.get("Authorization"))
    return candidate is not None and constant_time_equals(expected, candidate)


@web.middleware
async def csrf_middleware(
    request: web.Request,
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
) -> web.StreamResponse:
    """Reject state-changing requests that don't echo a valid CSRF token.

    Requests that carry a *valid* ``Authorization: Bearer`` token skip the
    check: browsers never attach that header cross-site, so it is not an
    ambient credential and CSRF does not apply. API clients (the CLI,
    scripts) authenticate that way instead of scraping a CSRF token.
    """
    if (
        request.method in STATE_CHANGING_METHODS
        and not is_public_path(request.path)
        and not is_webhook_path(request.path)
        and not _has_valid_bearer(request)
    ):
        session = await get_session(request)
        candidate = await _extract_csrf_candidate(request)
        if not csrf.validate_token(session, candidate):
            if request.path == "/login" and is_session_authenticated(session):
                # Signed in from another tab, which renewed the token.
                raise web.HTTPSeeOther(location="/")
            logger.warning("Missing or invalid CSRF token, %s %s", request.method, request.path)
            raise web.HTTPForbidden(reason="CSRF token missing or invalid")
    return await handler(request)


@web.middleware
async def auth_middleware(
    request: web.Request,
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
) -> web.StreamResponse:
    """Enforce auth when ``SIDEKICK_WEB_AUTH_TOKEN`` is set.

    Three ways a request can be authenticated:

    1. The path is in :data:`~.auth.PUBLIC_PATH_PREFIXES` or
       :data:`~.auth.LOGIN_PATHS` (always allowed).
    2. The session cookie carries the "authenticated" marker (set by the
       login form). This is the browser path.
    3. The request carries ``Authorization: Bearer <token>``. This keeps
       API clients, CLI scripts, and the test suite working unchanged.

    For unauthenticated browser GETs (``Accept: text/html`` and no bearer
    token; a reverse proxy may add its own ``Basic`` header) we issue a 303 redirect to
    ``/login?next=<original>`` so the user lands on a real form instead
    of a useless 401 page. Everything else (API clients, bad-Bearer
    requests) still gets the standard 401 + ``WWW-Authenticate``
    contract.
    """
    expected = get_auth_token()
    if (
        expected is None
        or is_public_path(request.path)
        or is_login_path(request.path)
        or is_webhook_path(request.path)
    ):
        return await handler(request)

    session = await get_session(request)
    if is_session_authenticated(session):
        return await handler(request)

    candidate = extract_bearer(request.headers.get("Authorization"))
    if candidate and constant_time_equals(expected, candidate):
        return await handler(request)

    accepts_html = "text/html" in request.headers.get("Accept", "")
    if request.method == "GET" and accepts_html and candidate is None:
        target = request.path_qs or "/"
        location = f"/login?next={_urlquote(target, safe='')}"
        raise web.HTTPSeeOther(location=location)

    raise web.HTTPUnauthorized(
        reason="Authentication required",
        headers={"WWW-Authenticate": 'Bearer realm="sidekick"'},
    )

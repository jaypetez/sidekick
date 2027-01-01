"""JSON envelope helpers.

Standardises response shape so every ``/api/*`` handler returns the
same ``{data, error}`` structure. The middleware in :mod:`.app`
catches :class:`aiohttp.web.HTTPException` and unhandled errors and
turns them into the same envelope.
"""

from __future__ import annotations

from typing import Any

from aiohttp import web


def ok(data: Any, *, status: int = 200) -> web.Response:
    """Wrap a successful result."""
    return web.json_response({"data": data, "error": None}, status=status)


def error(code: str, message: str, *, status: int = 400) -> web.Response:
    """Wrap a failure. ``code`` is a stable short string clients can branch on."""
    return web.json_response(
        {"data": None, "error": {"code": code, "message": message}},
        status=status,
    )


_HTTP_ERROR_CODES = {
    400: "bad_request",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    415: "unsupported_media_type",
    421: "unrecognized_host",
    500: "internal_error",
    502: "bad_gateway",
    503: "service_unavailable",
}


def from_http_error(exc: web.HTTPException) -> web.Response:
    """Wrap an aiohttp error, keeping its headers and cookies."""
    response = error(
        _HTTP_ERROR_CODES.get(exc.status, f"http_{exc.status}"),
        exc.reason or exc.__class__.__name__,
        status=exc.status,
    )
    for name, value in exc.headers.items():
        if name.lower() not in {"content-type", "content-length"}:
            response.headers.add(name, value)
    response.cookies.update(exc.cookies)
    return response

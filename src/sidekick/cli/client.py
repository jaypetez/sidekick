"""HTTP client for the sidekick CLI.

Talks to the running bot's ``/api/*`` surface and unwraps the
``{data, error}`` envelope. Base URL resolution order:

1. ``--base-url`` flag (passed in from ``main.py``).
2. ``SIDEKICK_API_URL`` env var.
3. ``http://127.0.0.1:${SIDEKICK_WEB_PORT:-8080}``.
"""

from __future__ import annotations

import json
import os
from typing import Any
from urllib.parse import quote

import httpx

from ..logging_setup import mask_url_credentials
from ..util import loopback_mounts


class CliError(RuntimeError):
    """Raised on any HTTP / envelope error so ``main.py`` can render it cleanly."""

    def __init__(self, code: str, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


def default_base_url() -> str:
    base = os.environ.get("SIDEKICK_API_URL")
    if base:
        return base.rstrip("/")
    port = os.environ.get("SIDEKICK_WEB_PORT", "").strip() or "8080"
    return f"http://127.0.0.1:{port}"


DEFAULT_TIMEOUT = 15.0
# For requests that wait on the LLM: a local model or a turn with several tool
# calls can take minutes. Only reading waits this long; connecting does not.
LLM_TIMEOUT = httpx.Timeout(DEFAULT_TIMEOUT, read=600.0)

_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def default_token() -> str | None:
    """Bearer token for the API: ``SIDEKICK_API_TOKEN``, else the server's own token."""
    token = os.environ.get("SIDEKICK_API_TOKEN") or os.environ.get("SIDEKICK_WEB_AUTH_TOKEN")
    return token.strip() or None if token else None


def path_segment(value: str) -> str:
    """Encode ``value`` so it stays one segment of a URL path.

    Slashes must not split it. "." and ".." are refused, because a proxy may
    resolve them as relative segments even when encoded. Either would address a
    different list or item.
    """
    if value in {".", ".."}:
        raise CliError("invalid_name", f'"{value}" can\'t be used as a name or id here')
    return quote(value, safe="")


def _wants_csrf_token(response: httpx.Response) -> bool:
    """Whether the server refused a request only because it had no CSRF token."""
    return response.status_code == 403 and "CSRF token" in response.text


class ApiClient:
    """Tiny synchronous wrapper around ``httpx.Client``.

    Synchronous keeps the CLI subcommands' code dead simple — no async
    runtime, no event loop to manage just to make one HTTP call.
    """

    def __init__(
        self,
        *,
        base_url: str | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        token: str | None = None,
    ) -> None:
        self.base_url = (base_url or default_base_url()).rstrip("/")
        # A bearer token both authenticates and exempts us from CSRF. Without
        # one (the token-less loopback default) we fetch a CSRF token from
        # /_csrf instead; the client's cookie jar carries the session cookie.
        self._token = token if token is not None else default_token()
        headers = {"Authorization": f"Bearer {self._token}"} if self._token else {}
        try:
            self._client = httpx.Client(
                base_url=self.base_url,
                timeout=timeout,
                headers=headers,
                mounts=loopback_mounts(),
            )
        except httpx.InvalidURL:
            # Not chained or quoted: the error can repeat part of a password.
            raise CliError(
                "invalid_url",
                f"not a valid address: {mask_url_credentials(self.base_url)} "
                "(check SIDEKICK_API_URL or --base-url)",
            ) from None
        self._csrf: str | None = None

    def close(self) -> None:
        self._client.close()

    def _csrf_token(self) -> str:
        """Fetch (once) a CSRF token bound to this client's session cookie."""
        if self._csrf is None:
            response = self._client.get("/_csrf")
            if not response.is_success:
                raise CliError(
                    f"http_{response.status_code}",
                    "could not obtain a CSRF token from /_csrf "
                    "(set SIDEKICK_API_TOKEN if the dashboard requires auth)",
                    status=response.status_code,
                )
            try:
                self._csrf = str(response.json()["csrf"])
            except (ValueError, KeyError, TypeError) as exc:
                raise CliError(
                    "invalid_response",
                    f"{mask_url_credentials(self.base_url)} doesn't answer like Sidekick "
                    "(check SIDEKICK_API_URL or --base-url)",
                    status=response.status_code,
                ) from exc
        return self._csrf

    def __enter__(self) -> ApiClient:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        timeout: httpx.Timeout | None = None,
    ) -> Any:
        sent = False
        try:
            headers: dict[str, str] = {}
            # Once fetched, a CSRF token is needed: see below.
            if method.upper() not in _SAFE_METHODS and (not self._token or self._csrf):
                headers["X-CSRF-Token"] = self._csrf_token()
            while True:
                sent = True
                response = self._client.request(
                    method,
                    path,
                    params=params,
                    json=json_body if json_body is not None else None,
                    headers=headers,
                    timeout=timeout if timeout is not None else self._client.timeout,
                )
                if headers or not _wants_csrf_token(response):
                    break
                # A server without a token ignores ours. Nothing was done yet.
                sent = False
                headers["X-CSRF-Token"] = self._csrf_token()
        except httpx.RequestError as exc:
            if sent and isinstance(exc, httpx.ReadTimeout) and method.upper() not in _SAFE_METHODS:
                raise CliError(
                    "timeout",
                    f"no reply yet from {mask_url_credentials(self.base_url)}{path}. "
                    "The request may still be "
                    "running on the server, so check the result before you retry.",
                ) from exc
            raise CliError(
                "network_error",
                f"could not reach {mask_url_credentials(self.base_url)}{path}: {exc}",
            ) from exc

        try:
            payload = response.json()
        except json.JSONDecodeError as exc:
            raise CliError(
                "invalid_response",
                f"non-JSON response from {mask_url_credentials(self.base_url)}{path}: {response.text[:200]}",
                status=response.status_code,
            ) from exc

        if not response.is_success or (isinstance(payload, dict) and payload.get("error")):
            err: dict[str, Any] = {}
            if isinstance(payload, dict) and isinstance(payload.get("error"), dict):
                err = payload["error"]
            raise CliError(
                str(err.get("code") or f"http_{response.status_code}"),
                str(err.get("message") or response.reason_phrase or "request failed"),
                status=response.status_code,
            )
        return payload.get("data") if isinstance(payload, dict) else payload

    # Sugar
    def get(self, path: str, *, params: dict[str, Any] | None = None) -> Any:
        return self.request("GET", path, params=params)

    def post(
        self, path: str, *, json_body: Any = None, timeout: httpx.Timeout | None = None
    ) -> Any:
        return self.request("POST", path, json_body=json_body, timeout=timeout)

    def patch(self, path: str, *, json_body: Any = None) -> Any:
        return self.request("PATCH", path, json_body=json_body)

    def delete(self, path: str) -> Any:
        return self.request("DELETE", path)

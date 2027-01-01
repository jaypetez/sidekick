"""Verify security headers land on every dashboard response."""

from __future__ import annotations

import pytest

EXPECTED = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
}


def _assert_security_headers(resp):
    assert "default-src 'self'" in resp.headers["Content-Security-Policy"]
    assert {name: resp.headers.get(name) for name in EXPECTED} == EXPECTED


@pytest.mark.asyncio
async def test_security_headers_on_dashboard(client):
    resp = await client.get("/")
    assert resp.status == 200
    headers = resp.headers
    assert "Content-Security-Policy" in headers
    csp = headers["Content-Security-Policy"]
    assert "default-src 'self'" in csp
    assert "frame-ancestors 'none'" in csp
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert headers["Referrer-Policy"] == "no-referrer"
    assert headers["X-Frame-Options"] == "DENY"
    assert headers["Permissions-Policy"] == EXPECTED["Permissions-Policy"]


@pytest.mark.asyncio
async def test_security_headers_on_health(client):
    """Headers must show up even on JSON endpoints (defense in depth)."""
    resp = await client.get("/health")
    assert resp.status == 200
    assert resp.headers["X-Content-Type-Options"] == "nosniff"
    assert resp.headers["X-Frame-Options"] == "DENY"
    assert resp.headers["Referrer-Policy"] == "no-referrer"
    assert "Content-Security-Policy" in resp.headers


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "path", "headers", "status"),
    [
        ("GET", "/nope", {}, 404),
        ("GET", "/api/nope", {}, 404),
        ("POST", "/chat", {"X-CSRF-Token": "bad"}, 403),
        ("GET", "/chat/reset", {}, 405),
        ("GET", "/", {"Host": "evil.example"}, 421),
    ],
)
async def test_security_headers_on_errors(raw_client, method, path, headers, status):
    resp = await raw_client.request(method, path, headers=headers)
    assert resp.status == status
    _assert_security_headers(resp)


@pytest.mark.asyncio
async def test_security_headers_on_auth_redirect_and_401(raw_client, monkeypatch):
    monkeypatch.setenv("SIDEKICK_WEB_AUTH_TOKEN", "t" * 40)
    resp = await raw_client.get("/", headers={"Accept": "text/html"}, allow_redirects=False)
    assert resp.status == 303
    assert resp.headers["Location"] == "/login?next=/"
    _assert_security_headers(resp)

    resp = await raw_client.get("/")
    assert resp.status == 401
    assert resp.headers["WWW-Authenticate"] == 'Bearer realm="sidekick"'
    _assert_security_headers(resp)


@pytest.mark.asyncio
async def test_security_headers_on_unhandled_error(client, bot_data):
    bot_data["agent"].conversation_history.get.side_effect = RuntimeError("boom")
    resp = await client.get("/chat")
    assert resp.status == 500
    _assert_security_headers(resp)


@pytest.mark.asyncio
async def test_security_headers_on_static_files(client):
    resp = await client.get("/static/style.css")
    assert resp.status == 200
    _assert_security_headers(resp)

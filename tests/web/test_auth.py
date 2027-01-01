"""Verify opt-in bearer-token auth on the dashboard."""

from __future__ import annotations

import pytest
import pytest_asyncio

from sidekick.web import make_app


@pytest_asyncio.fixture
async def auth_client(aiohttp_client, bot_data, monkeypatch):
    monkeypatch.setenv("SIDEKICK_WEB_AUTH_TOKEN", "s3cret-token")
    app = make_app(bot_data=bot_data)
    return await aiohttp_client(app)


@pytest.mark.asyncio
async def test_dashboard_requires_token_when_configured(auth_client):
    resp = await auth_client.get("/")
    assert resp.status == 401
    assert "Bearer" in resp.headers.get("WWW-Authenticate", "")


@pytest.mark.asyncio
async def test_dashboard_accepts_valid_token(auth_client):
    resp = await auth_client.get("/", headers={"Authorization": "Bearer s3cret-token"})
    assert resp.status == 200


@pytest.mark.asyncio
async def test_browser_behind_a_basic_auth_proxy_gets_the_login_page(auth_client):
    headers = {"Accept": "text/html", "Authorization": "Basic bWU6cHc="}
    resp = await auth_client.get("/tasks", headers=headers, allow_redirects=False)
    assert resp.status == 303
    assert resp.headers["Location"] == "/login?next=/tasks"

    headers["Authorization"] = "Bearer wrong"
    assert (await auth_client.get("/tasks", headers=headers)).status == 401


@pytest.mark.asyncio
async def test_dashboard_rejects_wrong_token(auth_client):
    resp = await auth_client.get("/", headers={"Authorization": "Bearer wrong"})
    assert resp.status == 401


@pytest.mark.asyncio
async def test_health_returns_minimal_payload_without_token(auth_client):
    """Unauth probes get just the ok bit — no scheduler/MCP leak."""
    resp = await auth_client.get("/health")
    assert resp.status == 200
    payload = await resp.json()
    assert payload == {"status": "ok"}


@pytest.mark.asyncio
async def test_health_returns_full_payload_with_token(auth_client):
    resp = await auth_client.get("/health", headers={"Authorization": "Bearer s3cret-token"})
    payload = await resp.json()
    assert "scheduler" in payload
    assert "mcp" in payload
    assert "tools" in payload


@pytest.mark.asyncio
async def test_static_assets_remain_public(auth_client):
    """We don't want CSS / favicon requests to 401 — they leak nothing."""
    resp = await auth_client.get("/static/style.css")
    # 200 if file exists, 404 if not — but never 401.
    assert resp.status != 401


@pytest.mark.asyncio
async def test_valid_bearer_write_skips_csrf(auth_client, bot_data):
    """API clients authenticate by bearer; that header can't be forged
    cross-site, so they don't need to scrape a CSRF token."""
    resp = await auth_client.post(
        "/api/chat/reset",
        json={},
        headers={"Authorization": "Bearer s3cret-token"},
    )
    assert resp.status == 200


@pytest.mark.asyncio
async def test_wrong_bearer_write_is_an_auth_error(auth_client):
    """Not a CSRF error, which would hide the real problem."""
    resp = await auth_client.post(
        "/api/chat/reset",
        json={},
        headers={"Authorization": "Bearer wrong"},
    )
    assert resp.status == 401
    assert (await resp.json())["error"]["code"] == "unauthorized"


@pytest.mark.asyncio
async def test_bearer_ignored_for_csrf_when_auth_disabled(aiohttp_client, bot_data, monkeypatch):
    """With auth off there is no token to match, so CSRF still applies."""
    monkeypatch.delenv("SIDEKICK_WEB_AUTH_TOKEN", raising=False)
    client = await aiohttp_client(make_app(bot_data=bot_data))
    resp = await client.post(
        "/api/chat/reset", json={}, headers={"Authorization": "Bearer anything"}
    )
    assert resp.status == 403


def _check_envelope(resp, body, code):
    assert resp.content_type == "application/json"
    assert body["data"] is None
    assert body["error"]["code"] == code
    assert body["error"]["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/api/tasks", "/api/no-such-route"])
async def test_api_401_uses_the_envelope(auth_client, path):
    resp = await auth_client.get(path)
    assert resp.status == 401
    assert resp.headers["WWW-Authenticate"] == 'Bearer realm="sidekick"'
    assert resp.headers["X-Content-Type-Options"] == "nosniff"
    _check_envelope(resp, await resp.json(), "unauthorized")


@pytest.mark.asyncio
async def test_api_403_and_421_use_the_envelope(aiohttp_client, bot_data, monkeypatch):
    monkeypatch.delenv("SIDEKICK_WEB_AUTH_TOKEN", raising=False)
    client = await aiohttp_client(make_app(bot_data=bot_data))
    resp = await client.post("/api/chat/reset", json={})
    assert resp.status == 403
    _check_envelope(resp, await resp.json(), "forbidden")
    resp = await client.get("/api/tasks", headers={"Host": "evil.example"})
    assert resp.status == 421
    _check_envelope(resp, await resp.json(), "unrecognized_host")


@pytest.mark.asyncio
async def test_html_errors_are_not_enveloped(auth_client):
    resp = await auth_client.post("/chat", data={"text": "hi"})
    assert resp.status == 401
    assert resp.content_type == "text/plain"

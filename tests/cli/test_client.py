"""Tests for the CLI HTTP client and envelope handling."""

from __future__ import annotations

import httpx
import pytest

from sidekick.cli.client import ApiClient, CliError, default_base_url

from .conftest import CSRF_TOKEN, envelope_err, envelope_ok


def test_default_base_url_respects_env(monkeypatch):
    monkeypatch.setenv("SIDEKICK_API_URL", "http://example.com:9000/")
    assert default_base_url() == "http://example.com:9000"


def test_default_base_url_uses_web_port(monkeypatch):
    monkeypatch.delenv("SIDEKICK_API_URL", raising=False)
    monkeypatch.setenv("SIDEKICK_WEB_PORT", "9999")
    assert default_base_url() == "http://127.0.0.1:9999"


def test_default_base_url_fallback(monkeypatch):
    monkeypatch.delenv("SIDEKICK_API_URL", raising=False)
    monkeypatch.delenv("SIDEKICK_WEB_PORT", raising=False)
    assert default_base_url() == "http://127.0.0.1:8080"


def test_default_base_url_ignores_a_blank_port(monkeypatch):
    monkeypatch.delenv("SIDEKICK_API_URL", raising=False)
    monkeypatch.setenv("SIDEKICK_WEB_PORT", "")
    assert default_base_url() == "http://127.0.0.1:8080"


def test_get_unwraps_envelope_data(make_client):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=envelope_ok({"value": 42}))

    with make_client(handler) as client:
        result = client.get("/api/anything")
    assert result == {"value": 42}


def test_envelope_error_becomes_cli_error(make_client):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json=envelope_err("not_found", "missing"))

    with make_client(handler) as client, pytest.raises(CliError) as exc_info:
        client.get("/api/x")
    assert exc_info.value.code == "not_found"
    assert exc_info.value.status == 404
    assert "missing" in str(exc_info.value)


def test_non_json_response_becomes_cli_error(make_client):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, content=b"<html>boom</html>")

    with make_client(handler) as client, pytest.raises(CliError) as exc_info:
        client.get("/api/x")
    assert exc_info.value.code == "invalid_response"


def test_network_error_becomes_cli_error(monkeypatch):
    """If the bot isn't running, the CLI surfaces a friendly network_error."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    transport = httpx.MockTransport(handler)
    client = ApiClient(base_url="http://test")
    client._client.close()
    client._client = httpx.Client(base_url="http://test", transport=transport)
    with pytest.raises(CliError) as exc_info:
        client.get("/api/x")
    assert exc_info.value.code == "network_error"
    client.close()


def test_write_timeout_says_the_request_may_still_be_running(make_client):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    with make_client(handler) as client:
        with pytest.raises(CliError, match="may still be running") as exc_info:
            client.post("/api/chat", json_body={"text": "hi"})
        assert exc_info.value.code == "timeout"
        # Nothing was started by a read, so nothing can still be running.
        with pytest.raises(CliError) as exc_info:
            client.get("/api/chat")
        assert exc_info.value.code == "network_error"


def test_csrf_timeout_does_not_claim_the_request_was_sent():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/_csrf"
        raise httpx.ReadTimeout("timed out", request=request)

    with ApiClient(base_url="http://test", token="") as client:
        client._client = httpx.Client(
            base_url="http://test", transport=httpx.MockTransport(handler)
        )
        with pytest.raises(CliError) as exc_info:
            client.post("/api/chat", json_body={"text": "hi"})
    assert exc_info.value.code == "network_error"


def test_post_sends_json_body(make_client):
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["method"] = request.method
        captured["content"] = request.content
        return httpx.Response(200, json=envelope_ok({"ok": True}))

    with make_client(handler) as client:
        client.post("/api/things", json_body={"x": 1})
    assert captured["method"] == "POST"
    assert b'"x":1' in captured["content"].replace(b" ", b"")


def test_delete_sends_no_body(make_client):
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["method"] = request.method
        captured["content"] = request.content
        return httpx.Response(200, json=envelope_ok({"deleted": True}))

    with make_client(handler) as client:
        client.delete("/api/things/abc")
    assert captured["method"] == "DELETE"
    assert captured["content"] == b""


def test_write_without_token_sends_csrf_header(make_client):
    """Token-less (loopback) mode: writes carry the token fetched from /_csrf."""
    from .conftest import CSRF_TOKEN

    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=envelope_ok({}))

    with make_client(handler) as client:
        client.get("/api/x")
        client.patch("/api/settings", json_body={"TIMEZONE": "UTC"})
        client.delete("/api/tasks/a")

    assert "X-CSRF-Token" not in seen[0].headers  # GET needs none
    assert seen[1].headers["X-CSRF-Token"] == CSRF_TOKEN
    assert seen[2].headers["X-CSRF-Token"] == CSRF_TOKEN


def test_bearer_token_skips_csrf_fetch(monkeypatch):
    """With a token, the client authenticates by bearer and never hits /_csrf."""
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        assert request.headers["Authorization"] == "Bearer tok-123"
        return httpx.Response(200, json=envelope_ok({}))

    monkeypatch.setenv("SIDEKICK_API_TOKEN", "tok-123")
    client = ApiClient(base_url="http://test")
    headers = dict(client._client.headers)
    client._client.close()
    client._client = httpx.Client(
        base_url="http://test", transport=httpx.MockTransport(handler), headers=headers
    )
    client.post("/api/chat", json_body={"text": "hi"})
    client.close()
    assert paths == ["/api/chat"]


def test_token_for_a_server_without_one_still_writes():
    """Such a server ignores the bearer token and wants a CSRF token."""
    seen: list[tuple[str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        csrf = request.headers.get("X-CSRF-Token")
        seen.append((request.url.path, csrf))
        if request.url.path == "/_csrf":
            return httpx.Response(200, json={"csrf": CSRF_TOKEN})
        if csrf != CSRF_TOKEN:
            return httpx.Response(
                403, json=envelope_err("forbidden", "CSRF token missing or invalid")
            )
        return httpx.Response(200, json=envelope_ok({"done": True}))

    client = ApiClient(base_url="http://test", token="stray")
    client._client.close()
    client._client = httpx.Client(base_url="http://test", transport=httpx.MockTransport(handler))
    assert client.post("/api/a", json_body={}) == {"done": True}
    assert client.delete("/api/b") == {"done": True}
    client.close()
    assert seen == [
        ("/api/a", None),
        ("/_csrf", None),
        ("/api/a", CSRF_TOKEN),
        ("/api/b", CSRF_TOKEN),
    ]


def test_other_refusals_are_not_retried():
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return httpx.Response(403, json=envelope_err("forbidden", "not allowed"))

    client = ApiClient(base_url="http://test", token="tok")
    client._client.close()
    client._client = httpx.Client(base_url="http://test", transport=httpx.MockTransport(handler))
    with pytest.raises(CliError, match="not allowed"):
        client.post("/api/a", json_body={})
    client.close()
    assert paths == ["/api/a"]


def test_csrf_fetch_failure_is_cli_error(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": "auth"})

    monkeypatch.delenv("SIDEKICK_API_TOKEN", raising=False)
    monkeypatch.delenv("SIDEKICK_WEB_AUTH_TOKEN", raising=False)
    client = ApiClient(base_url="http://test")
    client._client.close()
    client._client = httpx.Client(base_url="http://test", transport=httpx.MockTransport(handler))
    with pytest.raises(CliError) as exc_info:
        client.post("/api/chat", json_body={"text": "hi"})
    assert exc_info.value.status == 401
    client.close()


@pytest.mark.parametrize("url", ["http://host:80x", "http://me:hunter2@host:80x"])
def test_malformed_address_is_a_short_error(monkeypatch, capsys, url):
    from sidekick.cli.main import main

    monkeypatch.setenv("SIDEKICK_API_URL", url)
    assert main(["tasks", "list"]) == 1
    err = capsys.readouterr().err
    assert "not a valid address" in err
    assert "hunter2" not in err


@pytest.mark.parametrize(
    "answer", [{"text": "<html>router login</html>"}, {"json": {}}, {"json": ["x"]}]
)
def test_other_web_server_is_a_cli_error(answer):
    client = ApiClient(base_url="http://test", token="")
    client._client.close()
    client._client = httpx.Client(
        base_url="http://test",
        transport=httpx.MockTransport(lambda _request: httpx.Response(200, **answer)),
    )
    with pytest.raises(CliError, match="doesn't answer like Sidekick"):
        client.post("/api/tasks/L/items", json_body={"titles": ["x"]})


def test_errors_mask_credentials_in_the_base_url():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/down":
            raise httpx.ConnectError("refused", request=request)
        return httpx.Response(200, text="not json")

    url = "http://user:hunter2@test"
    with ApiClient(base_url=url, token="t") as client:
        client._client = httpx.Client(base_url=url, transport=httpx.MockTransport(handler))
        for path in ("/down", "/text"):
            with pytest.raises(CliError) as exc_info:
                client.get(path)
            assert f"http://***@test{path}" in str(exc_info.value)
            assert "hunter2" not in str(exc_info.value)


def test_errors_never_show_the_password_in_the_url():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    url = "http://admin:hunter2@test"
    with ApiClient(base_url=url, token="t") as client:
        client._client = httpx.Client(base_url=url, transport=httpx.MockTransport(handler))
        for call in (client.get, client.post):
            with pytest.raises(CliError) as exc_info:
                call("/api/chat")
            assert "hunter2" not in str(exc_info.value)
            assert "test/api/chat" in str(exc_info.value)

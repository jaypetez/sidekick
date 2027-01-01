"""Dashboard Memory page and /api/memories."""

from __future__ import annotations

import sqlite3

import pytest
import pytest_asyncio

from sidekick import runtime_config
from sidekick.storage.sqlite_memory import SQLiteMemoryStore
from sidekick.web import make_app

from .conftest import CsrfClient


@pytest.fixture
def store() -> SQLiteMemoryStore:
    return SQLiteMemoryStore(conn=sqlite3.connect(":memory:", check_same_thread=False))


@pytest_asyncio.fixture
async def mem_client(aiohttp_client, bot_data, store):
    app = make_app(bot_data=bot_data, memory_store=store)
    return CsrfClient(await aiohttp_client(app))


@pytest.mark.asyncio
async def test_page_lists_memories_escaped(mem_client, store):
    store.add("Sarah is the user's sister")
    store.add("<script>alert(1)</script>")

    resp = await mem_client.get("/memory")
    html = await resp.text()

    assert resp.status == 200
    assert "Sarah is the user&#39;s sister" in html
    assert "<script>alert(1)</script>" not in html
    assert 'href="/memory"' in html  # nav link


@pytest.mark.asyncio
async def test_page_says_when_memory_is_off(mem_client):
    runtime_config.set_value("SIDEKICK_MEMORY_ENABLED", "false")
    html = await (await mem_client.get("/memory")).text()
    assert "turned off" in html
    # Adding by hand still works, so the page must not say otherwise.
    assert "nothing new is saved" not in html
    assert "still add" in html


@pytest.mark.asyncio
async def test_add_and_delete_from_page(mem_client, store):
    resp = await mem_client.post("/memory", data={"content": "Prefers tea"}, allow_redirects=False)
    assert resp.status == 303
    (saved,) = store.list_memories()

    resp = await mem_client.post(f"/memory/{saved['id']}/delete", allow_redirects=False)
    assert resp.status == 303
    assert store.list_memories() == []


@pytest.mark.asyncio
async def test_page_add_rejects_empty(mem_client):
    resp = await mem_client.post("/memory", data={"content": "  "}, allow_redirects=False)
    assert resp.status == 400


@pytest.mark.asyncio
async def test_page_delete_unknown_is_404(mem_client):
    for path in ("/memory/999/delete", "/memory/abc/delete"):
        resp = await mem_client.post(path, allow_redirects=False)
        assert resp.status == 404


@pytest.mark.asyncio
async def test_page_without_store_is_503(client):
    resp = await client.get("/memory")
    assert resp.status == 503


@pytest.mark.asyncio
async def test_api_crud(mem_client, store):
    resp = await mem_client.post("/api/memories", json={"content": "Likes oat milk"})
    assert resp.status == 201
    created = (await resp.json())["data"]

    body = await (await mem_client.get("/api/memories")).json()
    assert body["data"]["enabled"] is True
    assert [m["id"] for m in body["data"]["memories"]] == [created["id"]]

    body = await (await mem_client.get("/api/memories?q=coffee")).json()
    assert body["data"]["memories"] == []

    resp = await mem_client.delete(f"/api/memories/{created['id']}")
    assert resp.status == 200
    assert store.list_memories() == []


@pytest.mark.asyncio
async def test_api_errors(mem_client):
    assert (await mem_client.post("/api/memories", json={"content": ""})).status == 400
    assert (await mem_client.post("/api/memories", json=["x"])).status == 400
    long = (await mem_client.post("/api/memories", json={"content": "x" * 600})).status
    assert long == 400
    assert (await mem_client.delete("/api/memories/999")).status == 404
    assert (await mem_client.delete("/api/memories/abc")).status == 404

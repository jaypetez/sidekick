"""Verify task title URL-encoding + id-based round-trip delete."""

from __future__ import annotations

from urllib.parse import quote

import pytest
import pytest_asyncio

from sidekick.storage.sqlite_tasks import SQLiteTaskStore
from sidekick.web import make_app

from .conftest import CsrfClient

WEIRD_TITLE = "weird/title?with#chars and 你好"


@pytest_asyncio.fixture
async def real_client(aiohttp_client, bot_data):
    import sqlite3

    conn = sqlite3.connect(":memory:", check_same_thread=False)
    store = SQLiteTaskStore(conn=conn)
    app = make_app(bot_data=bot_data, task_store=store)
    client = CsrfClient(await aiohttp_client(app))
    return client, store


@pytest.mark.asyncio
async def test_task_title_is_percent_encoded_in_links(real_client):
    """The list & detail pages link to weird-titled lists via percent-encoding."""
    client, store = real_client
    store.add_tasks({"list_name": WEIRD_TITLE, "items": [WEIRD_TITLE]})

    resp = await client.get("/tasks")
    body = await resp.text()
    encoded = quote(WEIRD_TITLE, safe="")
    assert f"/tasks/{encoded}" in body


@pytest.mark.asyncio
async def test_id_based_delete_round_trip(real_client):
    """Even with a weird title, the id-based delete handler removes the row."""
    client, store = real_client
    store.add_tasks({"list_name": "Costco", "items": ["alpha", "beta"]})
    items = store.list_tasks({"list_name": "Costco"})
    alpha_id = next(i["id"] for i in items if i["title"] == "alpha")

    resp = await client.post(f"/tasks/Costco/items/{alpha_id}/delete", allow_redirects=False)
    assert resp.status == 303
    remaining = [i["title"] for i in store.list_tasks({"list_name": "Costco"})]
    assert remaining == ["beta"]


@pytest.mark.asyncio
async def test_id_based_complete_round_trip(real_client):
    client, store = real_client
    store.add_tasks({"list_name": "Costco", "items": ["alpha"]})
    items = store.list_tasks({"list_name": "Costco"})
    item_id = items[0]["id"]

    resp = await client.post(f"/tasks/Costco/items/{item_id}/complete", allow_redirects=False)
    assert resp.status == 303
    # Completed items drop out of list_tasks (which only returns incomplete).
    assert store.list_tasks({"list_name": "Costco"}) == []


@pytest.mark.asyncio
async def test_names_with_braces_work_everywhere(real_client):
    """aiohttp's default pattern for a path variable leaves out { and }."""
    client, store = real_client
    name, title = "Trip {2027}", "fix {name} tag"
    store.add_tasks({"list_name": name, "items": [title, "alpha", "{beta}"]})
    url = f"/tasks/{quote(name, safe='')}"
    alpha = next(i["id"] for i in store.list_tasks({"list_name": name}) if i["title"] == "alpha")

    assert (await client.get(url)).status == 200
    resp = await client.post(f"{url}/items/{alpha}/complete", allow_redirects=False)
    assert resp.status == 303
    assert (await client.get(f"/api{url}")).status == 200
    item = f"/api{url}/items/{quote(title, safe='')}"
    assert (await client.post(f"{item}/complete")).status == 200
    resp = await client.delete(f"/api{url}/items/{quote('{beta}', safe='')}")
    assert resp.status == 200
    assert (await client.post(f"/api{url}/clear-completed")).status == 200
    resp = await client.post(f"{url}/delete", allow_redirects=False)
    assert resp.status == 303
    assert name not in [entry["title"] for entry in store.list_task_lists({})]

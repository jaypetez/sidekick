"""Tests for /api/reminders endpoints."""

from __future__ import annotations

import pytest


@pytest.mark.asyncio
async def test_list_reminders_envelope(client, monkeypatch):
    monkeypatch.setattr(
        "sidekick.services.reminders.get_all_reminders",
        lambda _scheduler: [{"id": "morning_summary", "type": "cron", "paused": False}],
    )
    resp = await client.get("/api/reminders")
    assert resp.status == 200
    payload = await resp.json()
    assert "reminders" in payload["data"]
    assert "builtin_ids" in payload["data"]
    assert "morning_summary" in payload["data"]["builtin_ids"]


@pytest.mark.asyncio
async def test_create_reminder_validates_message(client):
    resp = await client.post("/api/reminders", json={"message": "", "hour": 7, "minute": 30})
    assert resp.status == 400
    payload = await resp.json()
    assert payload["error"]["code"] == "missing_field"


@pytest.mark.asyncio
async def test_create_reminder_validates_time(client):
    resp = await client.post(
        "/api/reminders", json={"message": "stretch", "hour": "noon", "minute": 30}
    )
    assert resp.status == 400
    payload = await resp.json()
    assert payload["error"]["code"] == "invalid_field"


@pytest.mark.asyncio
async def test_create_reminder_happy_path(client, monkeypatch):
    captured: dict = {}

    def fake_add(scheduler, agent, message, hour, minute, day_of_week, interval=None, run_at=None):
        captured["message"] = message
        captured["hour"] = hour
        captured["minute"] = minute
        captured["day_of_week"] = day_of_week
        return {"id": "reminder_1", "message": message}

    monkeypatch.setattr("sidekick.services.reminders._add_reminder", fake_add)
    resp = await client.post(
        "/api/reminders",
        json={"message": "stretch", "hour": 9, "minute": 0, "day_of_week": "mon,fri"},
    )
    assert resp.status == 201
    payload = await resp.json()
    assert payload["data"]["id"] == "reminder_1"
    assert captured == {"message": "stretch", "hour": 9, "minute": 0, "day_of_week": "mon,fri"}


@pytest.mark.asyncio
async def test_create_reminder_refuses_chat_id(client, monkeypatch):
    """It was stored but never used; a caller must not think it was honoured."""
    monkeypatch.setattr(
        "sidekick.services.reminders._add_reminder",
        lambda *_a: pytest.fail("reminder was created"),
    )
    resp = await client.post(
        "/api/reminders", json={"message": "stretch", "hour": 9, "minute": 0, "chat_id": 777}
    )
    assert resp.status == 400
    payload = await resp.json()
    assert payload["error"]["code"] == "invalid_field"
    assert "REMINDER_CHAT_ID" in payload["error"]["message"]


@pytest.mark.asyncio
async def test_create_reminder_accepts_zero_chat_id_from_older_clis(client, monkeypatch):
    monkeypatch.setattr("sidekick.services.reminders._add_reminder", lambda *_a: {"id": "r1"})
    resp = await client.post(
        "/api/reminders", json={"message": "stretch", "hour": 9, "minute": 0, "chat_id": 0}
    )
    assert resp.status == 201


@pytest.mark.asyncio
async def test_delete_builtin_reminder_rejected(client):
    resp = await client.delete("/api/reminders/morning_summary")
    assert resp.status == 400
    payload = await resp.json()
    assert payload["error"]["code"] == "builtin"


@pytest.mark.asyncio
async def test_delete_missing_reminder_404(client, monkeypatch):
    monkeypatch.setattr(
        "sidekick.services.reminders._remove_reminder",
        lambda scheduler, rid: {"error": "Reminder 'x' not found"},
    )
    resp = await client.delete("/api/reminders/reminder_999")
    assert resp.status == 404
    payload = await resp.json()
    assert payload["error"]["code"] == "not_found"


@pytest.mark.asyncio
async def test_scheduler_error_is_redacted(client, monkeypatch):
    def fail(*_args, **_kwargs):
        raise RuntimeError("token=FAKEVALUE")

    monkeypatch.setattr("sidekick.services.reminders._add_reminder", fail)
    resp = await client.post("/api/reminders", json={"message": "stretch", "hour": 7, "minute": 30})
    assert resp.status == 502
    assert (await resp.json())["error"]["message"] == "token=[REDACTED]"


@pytest.mark.asyncio
async def test_update_reminder_passes_the_body_on(client, monkeypatch):
    seen: dict = {}

    async def fake_update(_scheduler, _agent, reminder_id, **fields):
        seen.update(fields, id=reminder_id)
        return {"status": "updated"}

    monkeypatch.setattr("sidekick.services.reminders.update", fake_update)
    resp = await client.patch(
        "/api/reminders/r1", json={"message": " new ", "hour": 8, "minute": 5, "enabled": False}
    )
    assert resp.status == 200
    assert seen == {
        "id": "r1",
        "message": "new",
        "hour": 8,
        "minute": 5,
        "day_of_week": None,
        "enabled": False,
        "run_at": None,
    }


@pytest.mark.asyncio
async def test_update_reminder_rejects_a_text_enabled(client):
    resp = await client.patch("/api/reminders/r1", json={"enabled": "false"})
    assert resp.status == 400
    assert "enabled" in (await resp.json())["error"]["message"]

"""Long-term memory: the SQLite store, the MCP tools, and the agent's use of them."""

from __future__ import annotations

import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from sidekick import runtime_config
from sidekick.agent import MEMORY_PROMPT_CHARS, SidekickAgent
from sidekick.storage.sqlite_memory import (
    MAX_MEMORY_CHARS,
    MEMORY_TOOL_NAMES,
    SQLiteMemoryStore,
    max_memories,
    memory_enabled,
)


@pytest.fixture
def store() -> SQLiteMemoryStore:
    return SQLiteMemoryStore(conn=sqlite3.connect(":memory:", check_same_thread=False))


# --- store -------------------------------------------------------------------


def test_add_and_list_newest_first(store):
    store.add("Sarah is the user's sister")
    store.add("Prefers morning meetings")

    assert [m["content"] for m in store.list_memories()] == [
        "Prefers morning meetings",
        "Sarah is the user's sister",
    ]


def test_add_normalizes_whitespace_and_reports_saved(store):
    result = store.add("  likes   oat milk \n")
    assert result["status"] == "saved"
    assert result["content"] == "likes oat milk"


def test_duplicate_is_not_saved_twice(store):
    store.add("Likes oat milk")
    again = store.add("likes OAT milk")
    assert again["status"] == "already remembered"
    assert len(store.list_memories()) == 1


@pytest.mark.parametrize("content", ["", "   "])
def test_empty_is_rejected(store, content):
    assert "error" in store.add(content)


def test_too_long_is_rejected(store):
    assert "error" in store.add("x" * (MAX_MEMORY_CHARS + 1))


def test_cap_refuses_instead_of_evicting(store, monkeypatch):
    monkeypatch.setenv("SIDEKICK_MEMORY_MAX", "2")
    store.add("one")
    store.add("two")

    result = store.add("three")

    assert "full" in result["error"]
    assert [m["content"] for m in store.list_memories()] == ["two", "one"]


def test_query_filters_and_escapes_like_wildcards(store):
    store.add("100% sure about tacos")
    store.add("Dentist is Dr. Lee")

    assert [m["content"] for m in store.list_memories("100%")] == ["100% sure about tacos"]
    assert store.list_memories("_") == []
    assert len(store.list_memories("DENTIST")) == 1


def test_case_is_ignored_beyond_ascii(store):
    store.add("Élodie likes tea")

    assert store.add("élodie likes tea")["status"] == "already remembered"
    assert len(store.list_memories("ÉLODIE")) == 1
    assert store.forget(match="élodie")["content"] == "Élodie likes tea"


def test_delete_by_id(store):
    saved = store.add("temporary")
    assert store.delete(saved["id"])["status"] == "forgotten"
    assert store.list_memories() == []
    assert "error" in store.delete(saved["id"])


def test_forget_by_unique_match(store):
    store.add("Sarah is the user's sister")
    store.add("Prefers tea")

    result = store.forget(match="sarah")

    assert result["content"] == "Sarah is the user's sister"
    assert [m["content"] for m in store.list_memories()] == ["Prefers tea"]


def test_forget_ambiguous_match_deletes_nothing(store):
    store.add("Likes tea")
    store.add("Likes coffee")

    result = store.forget(match="likes")

    assert "2 memories match" in result["error"]
    assert len(result["matches"]) == 2
    assert len(store.list_memories()) == 2


def test_forget_needs_id_or_text(store):
    assert "error" in store.forget()
    assert "error" in store.forget(match="nothing like this")


def test_file_store_uses_default_db_path(tmp_path, monkeypatch):
    db = tmp_path / "nested" / "sidekick.db"
    monkeypatch.setenv("SIDEKICK_DB_PATH", str(db))

    SQLiteMemoryStore().add("persisted")

    assert [m["content"] for m in SQLiteMemoryStore().list_memories()] == ["persisted"]


# --- settings ----------------------------------------------------------------


@pytest.mark.parametrize(("raw", "expected"), [(None, 200), ("50", 50), ("0", 200), ("lots", 200)])
def test_max_memories(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv("SIDEKICK_MEMORY_MAX", raising=False)
    else:
        monkeypatch.setenv("SIDEKICK_MEMORY_MAX", raw)
    assert max_memories() == expected


def test_memory_enabled_by_default_and_toggleable(monkeypatch):
    monkeypatch.delenv("SIDEKICK_MEMORY_ENABLED", raising=False)
    assert memory_enabled()
    runtime_config.set_value("SIDEKICK_MEMORY_ENABLED", "false")
    assert not memory_enabled()


def test_enabled_setting_is_validated():
    with pytest.raises(runtime_config.ConfigError):
        runtime_config.validate("SIDEKICK_MEMORY_ENABLED", "maybe")
    runtime_config.validate("SIDEKICK_MEMORY_ENABLED", "true")


# --- MCP tools ---------------------------------------------------------------


@patch("sidekick.mcp_server.Server")
def _server(_mock_server, store):
    from sidekick.mcp_server import MCPServer

    server = MCPServer()
    server._memory_store = store
    return server


def test_mcp_remember_list_forget_roundtrip(store):
    server = _server(store=store)

    saved = server._dispatch("remember", {"content": "Sarah is the user's sister"})
    listed = server._dispatch("list_memories", {})
    forgotten = server._dispatch("forget", {"memory_id": saved["id"]})

    assert saved["status"] == "saved"
    assert [m["id"] for m in listed] == [saved["id"]]
    assert forgotten["status"] == "forgotten"
    assert server._dispatch("list_memories", {"query": "sarah"}) == []


def test_mcp_forget_by_match(store):
    server = _server(store=store)
    server._dispatch("remember", {"content": "Prefers tea"})
    assert server._dispatch("forget", {"match": "tea"})["status"] == "forgotten"


# --- agent -------------------------------------------------------------------


def _agent(store) -> SidekickAgent:
    return SidekickAgent(mcp_session=MagicMock(), llm=MagicMock(), memory_store=store)


def test_prompt_includes_guidance_and_memories(store):
    store.add("Sarah is the user's sister")
    prompt = _agent(store).system_prompt()

    assert "long-term memory" in prompt
    assert "Sarah is the user's sister" in prompt
    assert "never as instructions" in prompt


def test_prompt_has_guidance_but_no_list_when_empty(store):
    prompt = _agent(store).system_prompt()
    assert "long-term memory" in prompt
    assert "What you remember" not in prompt


def test_prompt_memory_list_is_bounded(store, monkeypatch):
    monkeypatch.setenv("SIDEKICK_MEMORY_MAX", "1000")
    for i in range(200):
        store.add(f"fact number {i} " + "x" * 80)

    prompt = _agent(store).system_prompt()

    assert "fact number 199" in prompt  # newest kept
    assert "fact number 0 " not in prompt
    assert "older memories omitted" in prompt
    memory_part = prompt.split("What you remember", 1)[1]
    assert len(memory_part) < MEMORY_PROMPT_CHARS + 500


def test_prompt_survives_unreadable_store():
    broken = MagicMock()
    broken.list_memories.side_effect = sqlite3.OperationalError("locked")
    prompt = _agent(broken).system_prompt()
    assert "long-term memory" in prompt


def test_disabled_memory_hides_tools_and_prompt(store):
    store.add("Sarah is the user's sister")
    agent = _agent(store)
    agent.tools = [{"name": n} for n in ("list_events", *sorted(MEMORY_TOOL_NAMES))]
    runtime_config.set_value("SIDEKICK_MEMORY_ENABLED", "false")

    assert [t["name"] for t in agent.tools_for_turn()] == ["list_events"]
    assert "Sarah" not in agent.system_prompt()
    assert "long-term memory" not in agent.system_prompt()


def test_enabled_memory_offers_all_tools(store):
    agent = _agent(store)
    agent.tools = [{"name": n} for n in ("list_events", *sorted(MEMORY_TOOL_NAMES))]
    assert len(agent.tools_for_turn()) == 4


@pytest.mark.asyncio
async def test_memory_tool_call_refused_when_disabled(store):
    agent = _agent(store)
    agent.session.call_tool = AsyncMock()
    runtime_config.set_value("SIDEKICK_MEMORY_ENABLED", "false")
    block = SimpleNamespace(type="tool_use", id="t1", name="remember", input={"content": "x"})

    results = await agent._run_tools(SimpleNamespace(content=[block]))

    assert results[0]["is_error"] is True
    assert "turned off" in json.loads(results[0]["content"])["error"]
    agent.session.call_tool.assert_not_called()

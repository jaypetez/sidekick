"""Long-term memory: facts and preferences the user asked Sidekick to keep.

"Remember that my sister is Sarah", "I prefer morning meetings". Stored in
the same SQLite file as the task lists (``paths.db_path()``), in a
``memories`` table. Several processes open it (the MCP subprocess writes via
the ``remember`` / ``forget`` tools; the agent reads it for every system
prompt; the web dashboard lists and deletes), which WAL handles.

The store is deliberately small and explicit: plain text facts, newest
first, a hard cap (``SIDEKICK_MEMORY_MAX``) instead of silent eviction, and
nothing is ever saved without a tool call the model makes in the open.
"""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .. import paths, runtime_config

SCHEMA = """
PRAGMA journal_mode = WAL;

CREATE TABLE IF NOT EXISTS memories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""

# The MCP tools backed by this store (the agent hides them when memory is off).
MEMORY_TOOL_NAMES = frozenset({"remember", "list_memories", "forget"})

DEFAULT_MAX_MEMORIES = 200
# One fact, not a document: keeps the system prompt bounded and discourages
# pasting whole notes in.
MAX_MEMORY_CHARS = 500


def max_memories() -> int:
    """Effective cap from ``SIDEKICK_MEMORY_MAX`` (falls back on a bad value)."""
    raw = runtime_config.get("SIDEKICK_MEMORY_MAX")
    try:
        value = int(raw) if raw else DEFAULT_MAX_MEMORIES
    except ValueError:
        return DEFAULT_MAX_MEMORIES
    return value if value > 0 else DEFAULT_MAX_MEMORIES


def memory_enabled() -> bool:
    """``SIDEKICK_MEMORY_ENABLED`` (default on). Read live: the Settings page edits it."""
    raw = (runtime_config.get("SIDEKICK_MEMORY_ENABLED") or "true").strip().lower()
    return raw not in {"0", "false", "no", "off"}


class SQLiteMemoryStore:
    def __init__(
        self, db_path: str | None = None, *, conn: sqlite3.Connection | None = None
    ) -> None:
        """Pass ``conn`` (tests use ``:memory:``) or open ``db_path`` / the default."""
        if conn is None:
            path = db_path or paths.db_path()
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            # Shared across executor threads; every method takes the lock.
            conn = sqlite3.connect(path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.executescript(SCHEMA)
        # SQLite's NOCASE and LIKE only fold A-Z.
        conn.create_function("casefold", 1, str.casefold, deterministic=True)
        self._conn = conn
        self._lock = threading.RLock()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock, self._conn:
            yield self._conn

    def add(self, content: str) -> dict[str, Any]:
        """Save one fact. Returns the row, or ``{"error": ...}`` if full/invalid/duplicate."""
        text = " ".join(content.split())
        if not text:
            return {"error": "Nothing to remember"}
        if len(text) > MAX_MEMORY_CHARS:
            return {"error": f"Too long to remember (max {MAX_MEMORY_CHARS} characters)"}
        cap = max_memories()
        with self._tx() as conn:
            dup = conn.execute(
                "SELECT id, content, created_at FROM memories "
                "WHERE casefold(content) = casefold(?)",
                (text,),
            ).fetchone()
            if dup is not None:
                return {**dict(dup), "status": "already remembered"}
            (count,) = conn.execute("SELECT COUNT(*) FROM memories").fetchone()
            if count >= cap:
                return {
                    "error": f"Memory is full ({cap} items). Forget something first, "
                    "or raise SIDEKICK_MEMORY_MAX."
                }
            created = datetime.now(UTC).isoformat(timespec="seconds")
            cur = conn.execute(
                "INSERT INTO memories (content, created_at) VALUES (?, ?)", (text, created)
            )
        return {"id": cur.lastrowid, "content": text, "created_at": created, "status": "saved"}

    def list_memories(self, query: str | None = None) -> list[dict[str, Any]]:
        """All memories, newest first; ``query`` filters by case-insensitive substring."""
        sql = "SELECT id, content, created_at FROM memories"
        params: tuple[str, ...] = ()
        if query:
            sql += " WHERE instr(casefold(content), casefold(?)) > 0"
            params = (query,)
        sql += " ORDER BY id DESC"
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, params).fetchall()]

    def delete(self, memory_id: int) -> dict[str, Any]:
        with self._tx() as conn:
            row = conn.execute(
                "SELECT id, content FROM memories WHERE id = ?", (memory_id,)
            ).fetchone()
            if row is None:
                return {"error": f"No memory with id {memory_id}"}
            conn.execute("DELETE FROM memories WHERE id = ?", (memory_id,))
        return {"status": "forgotten", "id": row["id"], "content": row["content"]}

    def forget(self, memory_id: int | None = None, match: str | None = None) -> dict[str, Any]:
        """Delete by id, or by text match when it identifies exactly one memory."""
        if memory_id is not None:
            return self.delete(int(memory_id))
        if not match or not match.strip():
            return {"error": "Give the memory's id or some of its text"}
        hits = self.list_memories(match.strip())
        if not hits:
            return {"error": f"No memory matches {match!r}"}
        if len(hits) > 1:
            return {
                "error": f"{len(hits)} memories match {match!r}; say which by id",
                "matches": hits,
            }
        return self.delete(int(hits[0]["id"]))

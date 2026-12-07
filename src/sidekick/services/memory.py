"""Long-term memory service functions (dashboard, ``/api`` and CLI).

Thin async wrappers around :class:`SQLiteMemoryStore`; sync calls go through
``run_sync`` so the shared event loop stays responsive.
"""

from __future__ import annotations

from typing import Any

from ..storage.sqlite_memory import memory_enabled
from ..util import run_sync


async def list_all(store: Any, query: str | None = None) -> list[dict[str, Any]]:
    """Every saved memory, newest first (optionally filtered by text)."""
    return list(await run_sync(store.list_memories, query))


async def add(store: Any, content: str) -> dict[str, Any]:
    return dict(await run_sync(store.add, content))


async def delete(store: Any, memory_id: int) -> dict[str, Any]:
    return dict(await run_sync(store.delete, memory_id))


def enabled() -> bool:
    return memory_enabled()


__all__ = ["list_all", "add", "delete", "enabled"]

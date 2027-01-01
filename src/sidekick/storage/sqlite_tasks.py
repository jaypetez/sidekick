"""Local SQLite TaskStore.

Replaces GoogleTasksStore. Stores task lists and tasks in a SQLite
database (default path: ~/.config/sidekick/sidekick.db, override via
SIDEKICK_DB_PATH).

stdlib sqlite3 is fine here: the MCP dispatch already shunts sync
provider calls onto a thread executor (see mcp_server._dispatch), so
adding aiosqlite would be unnecessary complexity.

Schema:
  task_lists(id, name)              UNIQUE name (case-insensitive via COLLATE NOCASE
                                    for A-Z; lookups also fold other letters)
  tasks(id, list_id, title, status) status ∈ {incomplete, completed}, FK cascade
"""

import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .. import paths
from .base import TaskStore

SCHEMA = """
PRAGMA foreign_keys = ON;
PRAGMA journal_mode = WAL;

CREATE TABLE IF NOT EXISTS task_lists (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE
);

CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    list_id INTEGER NOT NULL REFERENCES task_lists(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'incomplete'
        CHECK (status IN ('incomplete', 'completed')),
    completed_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_tasks_list_status
    ON tasks(list_id, status);
"""


BLANK_LIST_NAME = "the list name cannot be blank"


def default_db_path() -> str:
    """Effective tasks database path (``SIDEKICK_DB_PATH`` or the default)."""
    return _default_db_path()


def _default_db_path() -> str:
    return paths.db_path()


def _connect(db_path: str) -> sqlite3.Connection:
    """Open a connection with foreign keys + WAL enabled.

    ``check_same_thread=False`` is required because the web layer constructs
    the store on the asyncio loop thread but dispatches every call through
    ``loop.run_in_executor``, which hands off to worker threads.

    That flag alone does **not** make sharing safe: transaction state is per
    *connection*, so without serialization one thread's ``commit()`` can
    commit another thread's half-finished write. :class:`SQLiteTaskStore`
    therefore guards every method with a lock and wraps writes in
    :meth:`SQLiteTaskStore._tx`. (WAL only helps *separate* connections —
    e.g. the MCP subprocess and the web process.)
    """
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn


def _fold(text: str) -> str:
    """Names and titles are the same if they only differ in case or outer spaces."""
    return text.strip().casefold()


class SQLiteTaskStore(TaskStore):
    def __init__(
        self, db_path: str | None = None, *, conn: sqlite3.Connection | None = None
    ) -> None:
        """Either pass an explicit `conn` (tests use ":memory:") or let it open
        a file connection from `db_path` / SIDEKICK_DB_PATH."""
        if conn is not None:
            self._conn = conn
            # Ensure schema exists on the injected connection.
            self._conn.executescript(SCHEMA)
            if self._conn.row_factory is None:
                self._conn.row_factory = sqlite3.Row
        else:
            self._conn = _connect(db_path or _default_db_path())
        # NOCASE only folds A-Z. Used in queries only, never in the schema, so
        # other connections can still open the file without this function.
        self._conn.create_function("casefold", 1, str.casefold, deterministic=True)
        self._conn.create_function("fold", 1, _fold, deterministic=True)
        # One connection is shared by every executor thread; see _connect().
        self._lock = threading.RLock()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        """Serialize access and run the block as one transaction.

        Commits on success and rolls back on *any* exception, so a failure
        part-way through a multi-row write (or a constraint violation) never
        leaves an open transaction for the next caller to commit by accident.
        """
        with self._lock, self._conn:
            yield self._conn

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def find_task_list(self, list_name: str) -> int | None:
        """Find a task list id by name, ignoring case and surrounding spaces.

        Older databases can hold lists that differ only in non-ASCII case
        ("Épicerie" and "épicerie") or in spaces ("Groceries" and
        "Groceries "). The closest spelling wins, so each stays reachable. A
        name that fits several lists equally well matches none of them,
        rather than a guess.
        """
        name = list_name.strip()
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, CASE WHEN name = ? COLLATE NOCASE THEN 0 "
                "WHEN casefold(name) = casefold(?) THEN 1 "
                "WHEN name = ? COLLATE NOCASE THEN 2 "
                "WHEN casefold(name) = casefold(?) THEN 3 ELSE 4 END AS distance "
                "FROM task_lists WHERE fold(name) = fold(?) ORDER BY distance LIMIT 2",
                (list_name, list_name, name, name, name),
            ).fetchall()
        if rows and (len(rows) == 1 or rows[0]["distance"] < rows[1]["distance"]):
            return int(rows[0]["id"])
        return None

    def get_or_create_task_list(self, list_name: str) -> int:
        with self._tx():
            return self._get_or_create_locked(list_name)

    def _get_or_create_locked(self, list_name: str) -> int:
        """Caller holds the lock / transaction. Raises ValueError on a blank name.

        The INSERT checks again, so another process creating the same list in
        between doesn't cause a duplicate.
        """
        list_id = self.find_task_list(list_name)
        if list_id is not None:
            return list_id
        name = list_name.strip()
        if not name:
            raise ValueError(BLANK_LIST_NAME)
        self._conn.execute(
            "INSERT OR IGNORE INTO task_lists (name) SELECT ? WHERE "
            "(SELECT COUNT(*) FROM task_lists WHERE fold(name) = fold(?)) != 1",
            (name, name),
        )
        list_id = self.find_task_list(name)
        assert list_id is not None
        return list_id

    def _missing_list(self, list_name: str) -> dict[str, Any]:
        return {"error": f"Task list '{list_name}' not found"}

    def find_task_by_title(self, list_id: int, title: str) -> dict[str, Any] | None:
        """First incomplete task with this title, ignoring case and outer spaces.

        The closest spelling wins when several titles match.

        **Behavior change (PR #1 of security tier):** previously this used a
        ``LIKE %title%`` partial match, which the web UI relied on to map
        button clicks back to rows. The web layer now uses the ``*_by_id``
        variants below; the title-based methods retain only exact-match
        semantics so the chat-driven flow (where Claude echoes the exact
        item it just listed) stays predictable.
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT id, title, status FROM tasks "
                "WHERE list_id = ? AND status = 'incomplete' "
                "AND fold(title) = fold(?) "
                "ORDER BY title = ? DESC, title = ? COLLATE NOCASE DESC, "
                "casefold(title) = casefold(?) DESC, id LIMIT 1",
                (list_id, title, title, title, title),
            ).fetchone()
        return dict(row) if row else None

    def get_item_by_id(self, item_id: int) -> dict[str, Any] | None:
        """Return a task row by its primary key, or None if missing."""
        with self._lock:
            row = self._conn.execute(
                "SELECT id, list_id, title, status FROM tasks WHERE id = ?",
                (item_id,),
            ).fetchone()
        return dict(row) if row else None

    def complete_item_by_id(self, item_id: int) -> dict[str, Any]:
        """Mark a task complete by primary key.

        Used by the web handlers — id-based ops sidestep the title-encoding
        and partial-match hazards that the original LIKE-based lookup
        introduced.
        """
        with self._tx() as conn:
            row = self.get_item_by_id(item_id)
            if not row:
                return {"error": f"No task with id {item_id}"}
            conn.execute(
                "UPDATE tasks SET status = 'completed', "
                "completed_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now') WHERE id = ?",
                (item_id,),
            )
        return {"status": "completed", "title": row["title"], "id": item_id}

    def delete_item_by_id(self, item_id: int) -> dict[str, Any]:
        """Delete a task by primary key. Returns error dict when missing."""
        with self._tx() as conn:
            row = self.get_item_by_id(item_id)
            if not row:
                return {"error": f"No task with id {item_id}"}
            conn.execute("DELETE FROM tasks WHERE id = ?", (item_id,))
        return {"status": "deleted", "title": row["title"], "id": item_id}

    # ------------------------------------------------------------------
    # TaskStore interface
    # ------------------------------------------------------------------

    def list_tasks(self, args: dict[str, Any]) -> list[dict[str, Any]]:
        # Read-only: looking at a list that doesn't exist (a typo, "Costoc")
        # must not create it.
        list_id = self.find_task_list(args["list_name"])
        if list_id is None:
            return []
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, title, status FROM tasks "
                "WHERE list_id = ? AND status = 'incomplete' ORDER BY id",
                (list_id,),
            ).fetchall()
        return [{"id": r["id"], "title": r["title"], "status": r["status"]} for r in rows]

    def add_tasks(self, args: dict[str, Any]) -> dict[str, Any]:
        items = args.get("items")
        # A bare string would be iterated character by character
        # ("milk" -> "m", "i", "l", "k").
        if isinstance(items, str) or not isinstance(items, list):
            return {"error": "items must be a list of task titles"}
        if not all(isinstance(item, str) and item.strip() for item in items):
            return {"error": "every item must be a non-empty string"}
        items = [item.strip() for item in items]
        with self._tx() as conn:
            try:
                list_id = self._get_or_create_locked(args["list_name"])
            except ValueError as exc:
                return {"error": str(exc)}
            conn.executemany(
                "INSERT INTO tasks (list_id, title) VALUES (?, ?)",
                [(list_id, item) for item in items],
            )
        return {"status": "added", "items": items, "list": args["list_name"]}

    def complete_task(self, args: dict[str, Any]) -> dict[str, Any]:
        with self._tx() as conn:
            list_id = self.find_task_list(args["list_name"])
            if list_id is None:
                return self._missing_list(args["list_name"])
            task = self.find_task_by_title(list_id, args["task_title"])
            if not task:
                return {
                    "error": (
                        f"No task matching '{args['task_title']}' found in {args['list_name']}"
                    )
                }
            conn.execute(
                "UPDATE tasks SET status = 'completed', "
                "completed_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now') WHERE id = ?",
                (task["id"],),
            )
        return {"status": "completed", "title": task["title"]}

    def delete_task(self, args: dict[str, Any]) -> dict[str, Any]:
        with self._tx() as conn:
            list_id = self.find_task_list(args["list_name"])
            if list_id is None:
                return self._missing_list(args["list_name"])
            task = self.find_task_by_title(list_id, args["task_title"])
            if not task:
                return {
                    "error": (
                        f"No task matching '{args['task_title']}' found in {args['list_name']}"
                    )
                }
            conn.execute("DELETE FROM tasks WHERE id = ?", (task["id"],))
        return {"status": "deleted", "title": task["title"]}

    def clear_completed(self, args: dict[str, Any]) -> dict[str, Any]:
        with self._tx() as conn:
            list_id = self.find_task_list(args["list_name"])
            if list_id is None:
                return self._missing_list(args["list_name"])
            conn.execute(
                "DELETE FROM tasks WHERE list_id = ? AND status = 'completed'",
                (list_id,),
            )
        return {"status": "cleared", "list": args["list_name"]}

    def list_task_lists(self, args: dict[str, Any]) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT id, name FROM task_lists ORDER BY name").fetchall()
        return [{"title": r["name"], "id": str(r["id"])} for r in rows]

    def delete_task_list(self, args: dict[str, Any]) -> dict[str, Any]:
        with self._tx() as conn:
            list_id = self.find_task_list(args["list_name"])
            if list_id is None:
                return self._missing_list(args["list_name"])
            conn.execute("DELETE FROM task_lists WHERE id = ?", (list_id,))
        return {"status": "deleted", "list": args["list_name"]}

    def rename_task_list(self, args: dict[str, Any]) -> dict[str, Any]:
        new_name = args["new_name"].strip()
        if not new_name:
            return {"error": BLANK_LIST_NAME}
        try:
            with self._tx() as conn:
                list_id = self.find_task_list(args["list_name"])
                if list_id is None:
                    return self._missing_list(args["list_name"])
                cur = conn.execute(
                    "UPDATE task_lists SET name = ? WHERE id = ? AND NOT EXISTS "
                    "(SELECT 1 FROM task_lists WHERE fold(name) = fold(?) AND id != ?)",
                    (new_name, list_id, new_name, list_id),
                )
        except sqlite3.IntegrityError:
            # _tx() already rolled back — no transaction left open.
            return {"error": f"A task list named '{new_name}' already exists"}
        if cur.rowcount == 0:
            return {"error": f"A task list named '{new_name}' already exists"}
        return {
            "status": "renamed",
            "old_name": args["list_name"],
            "new_name": new_name,
        }

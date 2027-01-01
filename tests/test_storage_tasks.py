"""Tests for SQLiteTaskStore using an in-memory database."""

import asyncio
import sqlite3
import threading

import pytest

from sidekick.storage.sqlite_tasks import SQLiteTaskStore


@pytest.fixture
def store():
    conn = sqlite3.connect(":memory:")
    return SQLiteTaskStore(conn=conn)


@pytest.fixture
def file_store(tmp_path):
    """A file-backed store, like production. Exercises the _connect path."""
    db_path = tmp_path / "test.db"
    return SQLiteTaskStore(db_path=str(db_path))


def test_file_backed_store_works_across_threads(file_store):
    """The web layer constructs the store on the asyncio loop thread but
    every call hops to a ThreadPoolExecutor worker. Without
    ``check_same_thread=False`` in _connect, sqlite3 raises
    ProgrammingError on the first cross-thread call.
    """
    file_store.add_tasks({"list_name": "Costco", "items": ["milk"]})

    result: dict = {}

    def worker() -> None:
        try:
            result["lists"] = file_store.list_task_lists({})
            result["items"] = file_store.list_tasks({"list_name": "Costco"})
        except Exception as exc:
            result["error"] = exc

    t = threading.Thread(target=worker)
    t.start()
    t.join(timeout=5)
    assert "error" not in result, f"Cross-thread call raised: {result.get('error')}"
    assert [r["title"] for r in result["lists"]] == ["Costco"]
    assert [r["title"] for r in result["items"]] == ["milk"]


def test_file_backed_store_works_from_executor(file_store):
    """End-to-end: mirror the exact flow the web layer uses (loop.run_in_executor)."""

    async def runner() -> list:
        loop = asyncio.get_running_loop()
        file_store.add_tasks({"list_name": "Home", "items": ["paint"]})
        return await loop.run_in_executor(None, file_store.list_task_lists, {})

    lists = asyncio.run(runner())
    assert any(row["title"] == "Home" for row in lists)


# -------------------------------------------------------------------
# Lists
# -------------------------------------------------------------------


def test_list_task_lists_empty(store):
    assert store.list_task_lists({}) == []


def test_add_tasks_auto_creates_list(store):
    result = store.add_tasks({"list_name": "Costco", "items": ["milk", "eggs"]})
    assert result["status"] == "added"
    assert result["items"] == ["milk", "eggs"]

    lists = store.list_task_lists({})
    assert len(lists) == 1
    assert lists[0]["title"] == "Costco"


def test_list_task_lists_sorts_alphabetically(store):
    store.add_tasks({"list_name": "Zebra", "items": ["a"]})
    store.add_tasks({"list_name": "Apple", "items": ["a"]})
    store.add_tasks({"list_name": "Mango", "items": ["a"]})

    titles = [r["title"] for r in store.list_task_lists({})]
    assert titles == ["Apple", "Mango", "Zebra"]


# -------------------------------------------------------------------
# find_task_list — case-insensitive
# -------------------------------------------------------------------


def test_find_task_list_case_insensitive(store):
    store.add_tasks({"list_name": "Costco", "items": ["x"]})
    assert store.find_task_list("costco") is not None
    assert store.find_task_list("COSTCO") is not None
    assert store.find_task_list("Trader Joe's") is None


def test_get_or_create_returns_existing(store):
    id1 = store.get_or_create_task_list("Costco")
    id2 = store.get_or_create_task_list("costco")  # case-insensitive
    assert id1 == id2


# -------------------------------------------------------------------
# Tasks
# -------------------------------------------------------------------


def test_list_tasks_only_incomplete(store):
    store.add_tasks({"list_name": "X", "items": ["a", "b", "c"]})
    store.complete_task({"list_name": "X", "task_title": "b"})

    titles = [t["title"] for t in store.list_tasks({"list_name": "X"})]
    assert titles == ["a", "c"]


def test_complete_task_exact_match_case_insensitive(store):
    """Previously partial-match; PR #1 of security tier dropped LIKE
    to remove an injection-shaped surprise. Lookup is still
    case-insensitive but title must match in full."""
    store.add_tasks({"list_name": "X", "items": ["Buy organic MILK"]})
    # Exact (case-insensitive) match succeeds.
    result = store.complete_task({"list_name": "X", "task_title": "buy organic milk"})
    assert result["status"] == "completed"
    assert "MILK" in result["title"]


def test_complete_task_partial_no_longer_matches(store):
    """The old LIKE %title% behavior is gone — a partial substring won't match."""
    store.add_tasks({"list_name": "X", "items": ["Buy organic MILK"]})
    result = store.complete_task({"list_name": "X", "task_title": "milk"})
    assert "error" in result


def test_complete_task_not_found(store):
    store.add_tasks({"list_name": "X", "items": ["a"]})
    result = store.complete_task({"list_name": "X", "task_title": "nonexistent"})
    assert "error" in result


def test_delete_task_removes_row(store):
    store.add_tasks({"list_name": "X", "items": ["a", "b"]})
    store.delete_task({"list_name": "X", "task_title": "a"})

    titles = [t["title"] for t in store.list_tasks({"list_name": "X"})]
    assert titles == ["b"]


def test_complete_item_by_id_marks_completed(store):
    """The web layer uses id-based ops to sidestep title encoding."""
    store.add_tasks({"list_name": "X", "items": ["alpha"]})
    items = store.list_tasks({"list_name": "X"})
    item_id = items[0]["id"]

    result = store.complete_item_by_id(item_id)
    assert result == {"status": "completed", "title": "alpha", "id": item_id}
    assert store.list_tasks({"list_name": "X"}) == []


def test_complete_item_by_id_returns_error_when_missing(store):
    assert "error" in store.complete_item_by_id(99999)


def test_delete_item_by_id_removes_row(store):
    store.add_tasks({"list_name": "X", "items": ["alpha", "beta"]})
    items = store.list_tasks({"list_name": "X"})
    alpha_id = next(i["id"] for i in items if i["title"] == "alpha")

    result = store.delete_item_by_id(alpha_id)
    assert result["status"] == "deleted"
    assert [i["title"] for i in store.list_tasks({"list_name": "X"})] == ["beta"]


def test_delete_item_by_id_returns_error_when_missing(store):
    assert "error" in store.delete_item_by_id(99999)


def test_get_item_by_id_returns_row(store):
    store.add_tasks({"list_name": "X", "items": ["alpha"]})
    item_id = store.list_tasks({"list_name": "X"})[0]["id"]
    row = store.get_item_by_id(item_id)
    assert row is not None
    assert row["title"] == "alpha"
    assert row["status"] == "incomplete"


def test_get_item_by_id_returns_none_for_missing(store):
    assert store.get_item_by_id(99999) is None


def test_delete_task_not_found(store):
    store.add_tasks({"list_name": "X", "items": ["a"]})
    result = store.delete_task({"list_name": "X", "task_title": "nonexistent"})
    assert "error" in result


def test_clear_completed_removes_only_completed(store):
    store.add_tasks({"list_name": "X", "items": ["a", "b", "c"]})
    store.complete_task({"list_name": "X", "task_title": "a"})
    store.complete_task({"list_name": "X", "task_title": "c"})

    store.clear_completed({"list_name": "X"})

    # Should not affect incomplete tasks
    titles = [t["title"] for t in store.list_tasks({"list_name": "X"})]
    assert titles == ["b"]


# -------------------------------------------------------------------
# List management
# -------------------------------------------------------------------


def test_delete_task_list_cascades(store):
    store.add_tasks({"list_name": "X", "items": ["a", "b"]})
    list_id = store.find_task_list("X")
    assert list_id is not None

    store.delete_task_list({"list_name": "X"})

    # List gone
    assert store.find_task_list("X") is None
    # Tasks cascade-deleted too (foreign key)
    rows = store._conn.execute("SELECT * FROM tasks").fetchall()
    assert rows == []


def test_delete_task_list_not_found(store):
    result = store.delete_task_list({"list_name": "Nope"})
    assert "error" in result


def test_rename_task_list_changes_name(store):
    store.add_tasks({"list_name": "Costco", "items": ["a"]})
    result = store.rename_task_list({"list_name": "Costco", "new_name": "Costco Weekly"})
    assert result == {"status": "renamed", "old_name": "Costco", "new_name": "Costco Weekly"}
    assert store.find_task_list("Costco Weekly") is not None
    assert store.find_task_list("Costco") is None


def test_rename_task_list_not_found(store):
    result = store.rename_task_list({"list_name": "Nope", "new_name": "Still Nope"})
    assert "error" in result


def test_rename_to_existing_name_returns_error(store):
    store.add_tasks({"list_name": "A", "items": ["x"]})
    store.add_tasks({"list_name": "B", "items": ["y"]})
    result = store.rename_task_list({"list_name": "A", "new_name": "B"})
    assert "error" in result


# -------------------------------------------------------------------
# Schema integrity
# -------------------------------------------------------------------


def test_status_check_constraint_rejects_invalid_value(store):
    """Schema CHECK constraint must reject statuses other than the enum."""
    store.add_tasks({"list_name": "X", "items": ["a"]})
    with pytest.raises(sqlite3.IntegrityError):
        store._conn.execute("UPDATE tasks SET status = 'bogus' WHERE title = 'a'")
        store._conn.commit()


def test_unique_list_name_constraint(store):
    """task_lists.name has a UNIQUE constraint (case-insensitive)."""
    store.add_tasks({"list_name": "X", "items": ["a"]})
    with pytest.raises(sqlite3.IntegrityError):
        store._conn.execute("INSERT INTO task_lists (name) VALUES ('X')")
        store._conn.commit()


# -------------------------------------------------------------------
# Case-insensitive beyond ASCII
# -------------------------------------------------------------------


@pytest.fixture
def legacy_store(store):
    """Lists differing only in non-ASCII case, as older versions created them."""
    for name, item in (("Épicerie", "pain"), ("épicerie", "lait")):
        cur = store._conn.execute("INSERT INTO task_lists (name) VALUES (?)", (name,))
        store._conn.execute(
            "INSERT INTO tasks (list_id, title) VALUES (?, ?)", (cur.lastrowid, item)
        )
    store._conn.commit()
    return store


def _titles(store, list_name):
    return [t["title"] for t in store.list_tasks({"list_name": list_name})]


def test_non_ascii_list_name_reuses_the_existing_list(store):
    store.add_tasks({"list_name": "Épicerie", "items": ["pain"]})
    store.add_tasks({"list_name": "épicerie", "items": ["lait"]})

    assert [r["title"] for r in store.list_task_lists({})] == ["Épicerie"]
    assert _titles(store, "ÉPICERIE") == ["pain", "lait"]


@pytest.mark.parametrize("method", ["complete_task", "delete_task"])
def test_non_ascii_task_title_matches(store, method):
    store.add_tasks({"list_name": "X", "items": ["Éclairs"]})
    result = getattr(store, method)({"list_name": "X", "task_title": "éclairs"})
    assert result.get("title") == "Éclairs"
    assert _titles(store, "X") == []


def test_closest_task_title_wins(store):
    store.add_tasks({"list_name": "X", "items": ["Éclairs", "éclairs"]})
    assert store.complete_task({"list_name": "X", "task_title": "éclairs"})["title"] == "éclairs"
    assert _titles(store, "X") == ["Éclairs"]


def test_existing_lists_differing_in_non_ascii_case_stay_separate(legacy_store):
    legacy_store.add_tasks({"list_name": "Épicerie", "items": ["sel"]})
    legacy_store.add_tasks({"list_name": "épicerie", "items": ["riz"]})
    assert _titles(legacy_store, "Épicerie") == ["pain", "sel"]
    assert _titles(legacy_store, "épicerie") == ["lait", "riz"]

    legacy_store.delete_task_list({"list_name": "épicerie"})
    assert _titles(legacy_store, "Épicerie") == ["pain", "sel"]


def test_ambiguous_list_name_is_not_guessed(store):
    store._conn.executemany(
        "INSERT INTO task_lists (name) VALUES (?)", [("Éléphant",), ("éléphant",)]
    )
    store._conn.commit()

    assert "error" in store.delete_task_list({"list_name": "ÉLÉPHANT"})
    store.add_tasks({"list_name": "ÉLÉPHANT", "items": ["x"]})
    assert _titles(store, "Éléphant") == _titles(store, "éléphant") == []
    assert _titles(store, "ÉLÉPHANT") == ["x"]


def test_rename_to_existing_non_ascii_name_returns_error(store):
    store.add_tasks({"list_name": "Épicerie", "items": ["pain"]})
    store.add_tasks({"list_name": "B", "items": ["y"]})
    assert "error" in store.rename_task_list({"list_name": "B", "new_name": "épicerie"})
    assert _titles(store, "B") == ["y"]


def test_rename_can_change_only_the_case(store):
    store.add_tasks({"list_name": "Épicerie", "items": ["pain"]})
    store.rename_task_list({"list_name": "Épicerie", "new_name": "épicerie"})
    assert [r["title"] for r in store.list_task_lists({})] == ["épicerie"]


def test_two_connections_share_one_non_ascii_list(tmp_path):
    """The MCP subprocess and the web app open the same file separately."""
    path = str(tmp_path / "test.db")
    first, second = SQLiteTaskStore(path), SQLiteTaskStore(path)
    first.add_tasks({"list_name": "Épicerie", "items": ["pain"]})
    second.add_tasks({"list_name": "épicerie", "items": ["lait"]})
    assert _titles(first, "Épicerie") == ["pain", "lait"]

    # A connection without the custom function can still use the file.
    plain = sqlite3.connect(path)
    plain.execute("INSERT INTO task_lists (name) VALUES ('Plain')")
    assert plain.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    plain.close()


# -------------------------------------------------------------------
# Blank and padded names
# -------------------------------------------------------------------


def _insert_list(store, name):
    with store._tx() as conn:
        return conn.execute("INSERT INTO task_lists (name) VALUES (?)", (name,)).lastrowid


def _names(store):
    return [entry["title"] for entry in store.list_task_lists({})]


def test_padded_names_and_titles_match_and_are_stored_trimmed(store):
    store.add_tasks({"list_name": " Groceries ", "items": [" milk "]})
    store.add_tasks({"list_name": "groceries\t", "items": ["eggs"]})
    assert _names(store) == ["Groceries"]
    titles = [t["title"] for t in store.list_tasks({"list_name": "Groceries "})]
    assert titles == ["milk", "eggs"]
    args = {"list_name": "Groceries", "task_title": "milk "}
    assert store.complete_task(args)["status"] == "completed"


def test_blank_list_names_are_refused(store):
    assert "blank" in store.add_tasks({"list_name": "  ", "items": ["milk"]})["error"]
    with pytest.raises(ValueError, match="blank"):
        store.get_or_create_task_list("")
    assert _names(store) == []

    store.add_tasks({"list_name": "Groceries", "items": ["milk"]})
    assert "blank" in store.rename_task_list({"list_name": "Groceries", "new_name": " "})["error"]
    assert _names(store) == ["Groceries"]


def test_rename_trims_and_checks_the_trimmed_name(store):
    store.add_tasks({"list_name": "Food", "items": ["milk"]})
    store.add_tasks({"list_name": "Work", "items": ["email"]})
    result = store.rename_task_list({"list_name": "Food", "new_name": " Groceries "})
    assert result["new_name"] == "Groceries"
    result = store.rename_task_list({"list_name": "Work", "new_name": "groceries "})
    assert "already exists" in result["error"]
    assert _names(store) == ["Groceries", "Work"]


def test_existing_padded_and_blank_rows_stay_reachable(store):
    plain, padded = _insert_list(store, "Groceries"), _insert_list(store, "Groceries ")
    assert store.find_task_list("Groceries") == plain
    assert store.find_task_list("Groceries ") == padded
    assert store.find_task_list(" groceries") == plain
    assert store.get_or_create_task_list(" groceries") == plain

    alone = _insert_list(store, " Work ")
    assert store.find_task_list("work") == alone
    with store._tx() as conn:
        conn.execute("INSERT INTO tasks (list_id, title) VALUES (?, ' email ')", (alone,))
    assert "error" not in store.delete_task({"list_name": "Work", "task_title": "email"})
    # Its own padding can be renamed away.
    assert "error" not in store.rename_task_list({"list_name": "Work", "new_name": "Work"})

    blank = _insert_list(store, "")
    assert store.find_task_list("") == blank
    assert "error" not in store.rename_task_list({"list_name": "", "new_name": "Misc"})
    assert _names(store) == ["Groceries", "Groceries ", "Misc", "Work"]

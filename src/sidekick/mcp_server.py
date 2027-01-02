"""
MCP server exposing Chronary calendar + local SQLite task store as tools.

Exposes sixteen tools to Claude:
  - list_events, create_event, update_event, delete_event,
    find_free_time                                          (Chronary)
  - list_task_lists, list_tasks, add_tasks, complete_task,
    delete_task, clear_completed, delete_task_list, rename_task_list
                                                            (SQLite)
  - remember, list_memories, forget                         (SQLite memory)
"""

import asyncio
import json
import os
from typing import Any

import mcp.types as types
from mcp.server import Server

from . import runtime_config
from .calendar.chronary import DEFAULT_MAX_EVENTS, MAX_EVENTS, ChronaryProvider
from .logging_setup import redact_error
from .storage.sqlite_memory import SQLiteMemoryStore
from .storage.sqlite_tasks import SQLiteTaskStore


class MCPServer:
    def __init__(self) -> None:
        # Sidekick passes the timezone it is running with. runtime.json may hold
        # a newer one that waits for a restart of Sidekick, not of this process.
        self.timezone = os.environ.get("TIMEZONE", "").strip() or runtime_config.timezone_name()
        self._calendar: ChronaryProvider | None = None
        self._tasks_store: SQLiteTaskStore | None = None
        self._memory_store: SQLiteMemoryStore | None = None
        self.server = Server("sidekick")
        self._register_tools()

    # ------------------------------------------------------------------
    # Provider accessors — calendar pulls IDs from env (set by
    # `sidekick-init`); task store opens a local SQLite database at
    # SIDEKICK_DB_PATH (default ~/.config/sidekick/sidekick.db).
    # ------------------------------------------------------------------

    @property
    def calendar(self) -> ChronaryProvider:
        if self._calendar is None:
            self._calendar = ChronaryProvider(timezone=self.timezone)
        return self._calendar

    @property
    def tasks_store(self) -> SQLiteTaskStore:
        if self._tasks_store is None:
            self._tasks_store = SQLiteTaskStore()
        return self._tasks_store

    @property
    def memory_store(self) -> SQLiteMemoryStore:
        if self._memory_store is None:
            self._memory_store = SQLiteMemoryStore()
        return self._memory_store

    # ------------------------------------------------------------------
    # Tool registration
    # ------------------------------------------------------------------

    def _register_tools(self) -> None:
        @self.server.list_tools()  # type: ignore[no-untyped-call, untyped-decorator]
        async def handle_list_tools() -> list[types.Tool]:
            return [
                types.Tool(
                    name="list_events",
                    description=(
                        "List calendar events in a date range of at most 365 days, including "
                        "ones already in progress when it starts. Each "
                        "occurrence of a recurring series is listed separately, but all of "
                        "them have the same id: recurring_event_id is set, and "
                        "occurrence_start tells them apart."
                    ),
                    inputSchema={
                        "type": "object",
                        "properties": {
                            "start_date": {
                                "type": "string",
                                "description": "Start date in ISO format (YYYY-MM-DD)",
                            },
                            "end_date": {
                                "type": "string",
                                "description": "End date in ISO format (YYYY-MM-DD)",
                            },
                            "max_results": {
                                "type": "integer",
                                "description": (
                                    "Maximum number of events to return (default 100, max 250)"
                                ),
                                "default": 100,
                            },
                        },
                        "required": ["start_date", "end_date"],
                    },
                ),
                types.Tool(
                    name="create_event",
                    description="Create a new calendar event.",
                    inputSchema={
                        "type": "object",
                        "properties": {
                            "summary": {
                                "type": "string",
                                "description": "Event title",
                            },
                            "start_datetime": {
                                "type": "string",
                                "description": "Start date/time in ISO 8601 format with timezone (e.g. 2026-03-25T14:00:00-06:00). For all-day events use YYYY-MM-DD.",
                            },
                            "end_datetime": {
                                "type": "string",
                                "description": "End date/time in ISO 8601 format with timezone. For all-day events use YYYY-MM-DD, the day after the last day (April 15 to 16 ends on the 17th).",
                            },
                            "description": {
                                "type": "string",
                                "description": "Event description (optional)",
                            },
                            "location": {
                                "type": "string",
                                "description": "Event location (optional)",
                            },
                            "attendees": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "List of attendee email addresses (optional)",
                            },
                        },
                        "required": ["summary", "start_datetime", "end_datetime"],
                    },
                ),
                types.Tool(
                    name="update_event",
                    description=(
                        "Update an existing calendar event. Provide the event_id and only the "
                        "fields you want to change. Recurring events (recurring_event_id is set) "
                        "can only be updated as a whole series. To change just one occurrence, "
                        "delete it with delete_event and its occurrence_start, then create a new "
                        "event in its place."
                    ),
                    inputSchema={
                        "type": "object",
                        "properties": {
                            "event_id": {
                                "type": "string",
                                "description": "The calendar event ID",
                            },
                            "summary": {"type": "string"},
                            "start_datetime": {
                                "type": "string",
                                "description": (
                                    "New start, ISO 8601 with timezone. YYYY-MM-DD makes it an "
                                    "all-day event. To switch between timed and all-day, give "
                                    "both start and end."
                                ),
                            },
                            "end_datetime": {
                                "type": "string",
                                "description": (
                                    "New end, in the same form as the start. For an all-day "
                                    "event, the day after its last day."
                                ),
                            },
                            "description": {"type": "string"},
                            "location": {"type": "string"},
                            "whole_series": {
                                "type": "boolean",
                                "description": (
                                    "Recurring events only: true to change every occurrence. Set "
                                    "it only if the user clearly asked for that. New times must "
                                    "then be on the date of the series' first occurrence."
                                ),
                            },
                        },
                        "required": ["event_id"],
                    },
                ),
                types.Tool(
                    name="delete_event",
                    description=(
                        "Delete a calendar event by its ID. For a recurring event "
                        "(recurring_event_id is set), also give occurrence_start to delete one "
                        "occurrence, or whole_series to delete all of them. If it isn't clear "
                        "which one the user means, ask first."
                    ),
                    inputSchema={
                        "type": "object",
                        "properties": {
                            "event_id": {
                                "type": "string",
                                "description": "The calendar event ID to delete",
                            },
                            "occurrence_start": {
                                "type": "string",
                                "description": (
                                    "Recurring events only: the occurrence to delete, exactly as "
                                    "occurrence_start was given by list_events"
                                ),
                            },
                            "whole_series": {
                                "type": "boolean",
                                "description": (
                                    "Recurring events only: true to delete every occurrence, "
                                    "past and future. Set it only if the user clearly asked for "
                                    "that."
                                ),
                            },
                        },
                        "required": ["event_id"],
                    },
                ),
                types.Tool(
                    name="find_free_time",
                    description=(
                        "Find free time on the calendar: open windows of at least "
                        "duration_minutes between start_date and end_date, within "
                        "earliest_hour-latest_hour local time each day. Use this for "
                        "'when am I free?' or 'find me an hour on Thursday' instead of "
                        "working it out from list_events. If the result has "
                        "availability_state, the calendar data may be incomplete: "
                        "tell the user the windows might not all be free."
                    ),
                    inputSchema={
                        "type": "object",
                        "properties": {
                            "start_date": {
                                "type": "string",
                                "description": "First day to search (YYYY-MM-DD)",
                            },
                            "end_date": {
                                "type": "string",
                                "description": (
                                    "Last day to search (YYYY-MM-DD). Defaults to start_date. "
                                    "A search covers at most 14 days, counting both."
                                ),
                            },
                            "duration_minutes": {
                                "type": "integer",
                                "description": "Shortest useful window in minutes (default 30)",
                            },
                            "earliest_hour": {
                                "type": "integer",
                                "description": (
                                    "Local hour (0-23) the day starts (default 8). "
                                    "E.g. 12 for 'afternoon'."
                                ),
                            },
                            "latest_hour": {
                                "type": "integer",
                                "description": (
                                    "Local hour (1-24) the day ends (default 20). "
                                    "E.g. 17 for 'during work hours'."
                                ),
                            },
                        },
                        "required": ["start_date"],
                    },
                ),
                types.Tool(
                    name="list_task_lists",
                    description="List all task lists. Use this to discover what lists exist before creating duplicates.",
                    inputSchema={
                        "type": "object",
                        "properties": {},
                    },
                ),
                types.Tool(
                    name="list_tasks",
                    description="List incomplete tasks from a task list.",
                    inputSchema={
                        "type": "object",
                        "properties": {
                            "list_name": {
                                "type": "string",
                                "description": "Name of the task list (e.g. 'Costco', 'Home Renovation', 'To-Do')",
                            },
                        },
                        "required": ["list_name"],
                    },
                ),
                types.Tool(
                    name="add_tasks",
                    description="Add one or more tasks to a task list. The list is created automatically if it doesn't exist.",
                    inputSchema={
                        "type": "object",
                        "properties": {
                            "list_name": {
                                "type": "string",
                                "description": "Name of the task list (e.g. 'Costco', 'Home Renovation', 'To-Do')",
                            },
                            "items": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "List of task titles to add",
                            },
                        },
                        "required": ["list_name", "items"],
                    },
                ),
                types.Tool(
                    name="complete_task",
                    description="Mark a task as completed by its title (exact title, case-insensitive; list the tasks first).",
                    inputSchema={
                        "type": "object",
                        "properties": {
                            "list_name": {
                                "type": "string",
                                "description": "Name of the task list",
                            },
                            "task_title": {
                                "type": "string",
                                "description": "Exact title of the task to complete (as listed)",
                            },
                        },
                        "required": ["list_name", "task_title"],
                    },
                ),
                types.Tool(
                    name="delete_task",
                    description="Delete a task entirely by its title (exact title, case-insensitive; list the tasks first).",
                    inputSchema={
                        "type": "object",
                        "properties": {
                            "list_name": {
                                "type": "string",
                                "description": "Name of the task list",
                            },
                            "task_title": {
                                "type": "string",
                                "description": "Exact title of the task to delete (as listed)",
                            },
                        },
                        "required": ["list_name", "task_title"],
                    },
                ),
                types.Tool(
                    name="clear_completed",
                    description="Remove all completed tasks from a task list.",
                    inputSchema={
                        "type": "object",
                        "properties": {
                            "list_name": {
                                "type": "string",
                                "description": "Name of the task list",
                            },
                        },
                        "required": ["list_name"],
                    },
                ),
                types.Tool(
                    name="delete_task_list",
                    description="Delete an entire task list and all its tasks.",
                    inputSchema={
                        "type": "object",
                        "properties": {
                            "list_name": {
                                "type": "string",
                                "description": "Name of the task list to delete",
                            },
                        },
                        "required": ["list_name"],
                    },
                ),
                types.Tool(
                    name="rename_task_list",
                    description="Rename an existing task list.",
                    inputSchema={
                        "type": "object",
                        "properties": {
                            "list_name": {
                                "type": "string",
                                "description": "Current name of the task list",
                            },
                            "new_name": {
                                "type": "string",
                                "description": "New name for the task list",
                            },
                        },
                        "required": ["list_name", "new_name"],
                    },
                ),
                types.Tool(
                    name="remember",
                    description=(
                        "Save a lasting fact or preference about the user so you know it in "
                        "future chats (e.g. 'Sarah is my sister', 'prefers morning "
                        "meetings'). Only when the user asks you to remember something or "
                        "states a lasting preference. Never save passwords, codes or other "
                        "secrets. One short fact per call, written in the third person."
                    ),
                    inputSchema={
                        "type": "object",
                        "properties": {
                            "content": {
                                "type": "string",
                                "description": "The fact, max 500 characters",
                            },
                        },
                        "required": ["content"],
                    },
                ),
                types.Tool(
                    name="list_memories",
                    description=(
                        "List what you remember about the user, newest first, with ids. "
                        "Optionally filter by text."
                    ),
                    inputSchema={
                        "type": "object",
                        "properties": {
                            "query": {
                                "type": "string",
                                "description": "Only memories containing this text",
                            },
                        },
                    },
                ),
                types.Tool(
                    name="forget",
                    description=(
                        "Delete a saved memory, by id (from list_memories) or by a piece "
                        "of its text that matches exactly one memory."
                    ),
                    inputSchema={
                        "type": "object",
                        "properties": {
                            "memory_id": {"type": "integer"},
                            "match": {
                                "type": "string",
                                "description": "Text the memory contains",
                            },
                        },
                    },
                ),
            ]

        @self.server.call_tool()  # type: ignore[untyped-decorator]
        async def handle_call_tool(
            name: str, arguments: dict[str, Any] | None
        ) -> list[types.TextContent]:
            args = arguments or {}
            try:
                result = await asyncio.get_event_loop().run_in_executor(
                    None, self._dispatch, name, args
                )
                return [types.TextContent(type="text", text=json.dumps(result))]
            except Exception as e:
                import logging

                logging.getLogger(__name__).error(
                    "Unexpected error calling %s: %s", name, e, exc_info=True
                )
                error = {"error": redact_error(e)}
                return [types.TextContent(type="text", text=json.dumps(error))]

    def _dispatch(self, name: str, args: dict[str, Any]) -> dict[str, Any] | list[dict[str, Any]]:
        """Synchronous dispatch to the appropriate provider call."""
        dispatch: dict[str, Any] = {
            "list_events": self._list_events,
            "create_event": self._create_event,
            "update_event": self._update_event,
            "delete_event": self._delete_event,
            "find_free_time": self._find_free_time,
            "list_task_lists": self._list_task_lists,
            "list_tasks": self._list_tasks,
            "add_tasks": self._add_tasks,
            "complete_task": self._complete_task,
            "delete_task": self._delete_task,
            "clear_completed": self._clear_completed,
            "delete_task_list": self._delete_task_list,
            "rename_task_list": self._rename_task_list,
            "remember": self._remember,
            "list_memories": self._list_memories,
            "forget": self._forget,
        }
        handler = dispatch.get(name)
        if handler:
            result: dict[str, Any] | list[dict[str, Any]] = handler(args)
            return result
        return {"error": f"Unknown tool: {name}"}

    # ------------------------------------------------------------------
    # Tool implementations — delegate to providers.
    # ------------------------------------------------------------------

    def _list_events(self, args: dict[str, Any]) -> list[dict[str, Any]] | dict[str, Any]:
        """The events, or an object that also says so if there are more of them."""
        limit = max(1, min(int(args.get("max_results") or DEFAULT_MAX_EVENTS), MAX_EVENTS))
        # Ask for one more, to tell a list that was cut from one that just fits.
        events = self.calendar.list_events({**args, "max_results": limit + 1})
        if len(events) <= limit and len(events) < MAX_EVENTS:
            return events
        # Events already in progress come first, and only when there is room: one
        # of them, not the last event of the range, is then the one too many.
        first_day = str(args.get("start_date") or "")
        if len(events) > limit and str(events[0].get("start") or "")[:10] < first_day:
            events = events[1:]
            missing = f"some that began before {first_day} and still go on may be missing"
        else:
            events = events[:limit]
            missing = f"there may be more after {events[-1].get('start')}"
        return {
            "events": events,
            "truncated": True,
            "note": (
                f"Only {len(events)} events are listed, and {missing}. List a shorter or later "
                "range, or raise max_results, before saying that something is not on the calendar."
            ),
        }

    def _create_event(self, args: dict[str, Any]) -> dict[str, Any]:
        return self.calendar.create_event(args)

    def _update_event(self, args: dict[str, Any]) -> dict[str, Any]:
        return self.calendar.update_event(args)

    def _delete_event(self, args: dict[str, Any]) -> dict[str, Any]:
        return self.calendar.delete_event(args)

    def _find_free_time(self, args: dict[str, Any]) -> dict[str, Any]:
        return self.calendar.find_free_time(args)

    def _remember(self, args: dict[str, Any]) -> dict[str, Any]:
        return self.memory_store.add(str(args.get("content", "")))

    def _list_memories(self, args: dict[str, Any]) -> list[dict[str, Any]]:
        return self.memory_store.list_memories(args.get("query"))

    def _forget(self, args: dict[str, Any]) -> dict[str, Any]:
        memory_id = args.get("memory_id")
        return self.memory_store.forget(
            int(memory_id) if memory_id is not None else None, args.get("match")
        )

    # Helpers kept so tests / external callers can poke at the store
    def _find_task_list(self, list_name: str) -> int | None:
        return self.tasks_store.find_task_list(list_name)

    def _get_or_create_task_list(self, list_name: str) -> int:
        return self.tasks_store.get_or_create_task_list(list_name)

    def _find_task_by_title(self, list_id: int, title: str) -> dict[str, Any] | None:
        return self.tasks_store.find_task_by_title(list_id, title)

    def _list_tasks(self, args: dict[str, Any]) -> list[dict[str, Any]]:
        return self.tasks_store.list_tasks(args)

    def _add_tasks(self, args: dict[str, Any]) -> dict[str, Any]:
        return self.tasks_store.add_tasks(args)

    def _complete_task(self, args: dict[str, Any]) -> dict[str, Any]:
        return self.tasks_store.complete_task(args)

    def _delete_task(self, args: dict[str, Any]) -> dict[str, Any]:
        return self.tasks_store.delete_task(args)

    def _clear_completed(self, args: dict[str, Any]) -> dict[str, Any]:
        return self.tasks_store.clear_completed(args)

    def _list_task_lists(self, args: dict[str, Any]) -> list[dict[str, Any]]:
        return self.tasks_store.list_task_lists(args)

    def _delete_task_list(self, args: dict[str, Any]) -> dict[str, Any]:
        return self.tasks_store.delete_task_list(args)

    def _rename_task_list(self, args: dict[str, Any]) -> dict[str, Any]:
        return self.tasks_store.rename_task_list(args)


if __name__ == "__main__":
    import asyncio

    from mcp.server.stdio import stdio_server

    async def _serve() -> None:
        server: MCPServer = MCPServer()
        async with stdio_server() as (read_stream, write_stream):
            await server.server.run(
                read_stream,
                write_stream,
                server.server.create_initialization_options(),
            )

    asyncio.run(_serve())

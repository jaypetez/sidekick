"""Calendar provider abstraction.

The method surface mirrors the MCP tool surface exposed to Claude
(list_events, create_event, update_event, delete_event, find_free_time). Step 3 will
delete the Google implementation and ship ChronaryProvider as the
only concrete impl.

Each method accepts the raw dict arguments Claude passes via tool
calls; this keeps the boundary with mcp_server.py simple.
"""

from abc import ABC, abstractmethod
from typing import Any


class CalendarInputError(ValueError):
    """The dates or times given for an event can't be used.

    Only for what the caller can correct. A plain ``ValueError`` can also come
    from an unreadable reply of the calendar service.
    """


class RecurringEventError(ValueError):
    """A change was refused because it would hit a whole recurring series.

    Every occurrence of a series has the series' event ID, so an ID alone
    doesn't say whether one occurrence or all of them was meant. Nothing has
    been changed when this is raised.
    """


class CalendarProvider(ABC):
    @abstractmethod
    def list_events(self, args: dict[str, Any]) -> list[dict[str, Any]]: ...

    @abstractmethod
    def create_event(self, args: dict[str, Any]) -> dict[str, Any]: ...

    @abstractmethod
    def update_event(self, args: dict[str, Any]) -> dict[str, Any]: ...

    @abstractmethod
    def delete_event(self, args: dict[str, Any]) -> dict[str, Any]: ...

    @abstractmethod
    def find_free_time(self, args: dict[str, Any]) -> dict[str, Any]: ...

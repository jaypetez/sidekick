"""The parent process's handle on the MCP subprocess.

The agent and the scheduled reminder jobs are given one :class:`McpConnection`
at startup and keep it for good. When the subprocess dies, ``bot.py`` starts
another one and attaches its session here, so every holder gets it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from typing import Any, TypeVar

import anyio
from mcp import ClientSession, McpError
from mcp.types import CONNECTION_CLOSED, CallToolResult, ListToolsResult

T = TypeVar("T")

_NOT_SENT = "the calendar and task service is restarting, try again shortly"
_LOST = (
    "the calendar and task service stopped during this call, so it may or may not "
    "have taken effect; it is being restarted"
)


class McpUnavailableError(RuntimeError):
    """The MCP subprocess is down. The message is shown to the LLM."""


class McpConnection:
    """Forwards calls to the current ``ClientSession``, if there is one."""

    def __init__(self) -> None:
        self._session: ClientSession | None = None
        # Resolved when the current session is lost.
        self._lost: asyncio.Future[None] | None = None

    @property
    def connected(self) -> bool:
        """True while a subprocess is up and initialized."""
        return self._session is not None

    def attach(self, session: ClientSession) -> None:
        self._session = session
        self._lost = asyncio.get_running_loop().create_future()

    def detach(self) -> None:
        """Mark the subprocess as gone and fail the calls still waiting on it."""
        self._session = None
        if self._lost is not None and not self._lost.done():
            self._lost.set_result(None)

    async def list_tools(self) -> ListToolsResult:
        return await self._request(lambda session: session.list_tools())

    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> CallToolResult:
        """Call a tool. Never retried: a lost call may already have taken effect."""
        return await self._request(lambda session: session.call_tool(name, arguments))

    async def _request(self, send: Callable[[ClientSession], Coroutine[Any, Any, T]]) -> T:
        """Run one request; raise ``McpUnavailableError`` if the subprocess is or goes down."""
        session, lost = self._session, self._lost
        if session is None or lost is None:
            raise McpUnavailableError(_NOT_SENT)
        # The SDK doesn't always wake a pending request when its transport
        # breaks, and one that never returns would hang the chat turn.
        request = asyncio.create_task(send(session))
        waiting: set[asyncio.Future[Any]] = {request, lost}
        try:
            await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
            if request.done():
                return request.result()
        except (anyio.BrokenResourceError, anyio.ClosedResourceError) as exc:
            # The transport refused the request, so the subprocess never saw it.
            raise McpUnavailableError(_NOT_SENT) from exc
        except McpError as exc:
            if exc.error.code != CONNECTION_CLOSED:
                raise
            raise McpUnavailableError(_LOST) from exc
        finally:
            request.cancel()
        raise McpUnavailableError(_LOST)

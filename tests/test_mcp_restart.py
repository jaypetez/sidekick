"""The MCP subprocess is restarted when it dies, and every holder of the
connection reaches the new one.

These spawn real child processes, but a tiny stdlib-only JSON-RPC server
instead of ``sidekick.mcp_server``, so each start takes milliseconds.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys
from contextlib import asynccontextmanager
from unittest.mock import MagicMock

import anyio
import pytest
from mcp import McpError, StdioServerParameters
from mcp.types import CONNECTION_CLOSED, INVALID_PARAMS, ErrorData

from sidekick import bot as bot_module
from sidekick.mcp_client import McpConnection, McpUnavailableError
from sidekick.services import system

_SERVER = """
import json, os, sys

def reply(msg, result):
    print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}), flush=True)

for line in sys.stdin:
    msg = json.loads(line)
    method = msg.get("method")
    if method == "initialize":
        reply(msg, {
            "protocolVersion": msg["params"]["protocolVersion"],
            "capabilities": {},
            "serverInfo": {"name": "fake", "version": "0"},
        })
    elif method == "tools/list":
        reply(msg, {"tools": [{"name": "pid", "inputSchema": {"type": "object"}}]})
    elif method == "tools/call" and msg["params"]["name"] == "pid":
        reply(msg, {"content": [{"type": "text", "text": str(os.getpid())}]})
    # Any other tool call is never answered.
"""


@pytest.fixture(autouse=True)
def _fast_restart(monkeypatch):
    monkeypatch.setattr(bot_module, "MCP_RESTART_DELAY_SECONDS", 0.05)


@asynccontextmanager
async def _running(server: str = _SERVER):
    """Run the supervisor against ``server``; yields its ``bot_data``."""
    bot_data: dict = {}
    ready, shutdown = asyncio.Event(), asyncio.Event()
    params = StdioServerParameters(command=sys.executable, args=["-c", server])
    task = asyncio.create_task(bot_module._run_mcp_subprocess(params, ready, shutdown, bot_data))
    bot_data["mcp_task"] = task
    try:
        await asyncio.wait_for(ready.wait(), timeout=10)
        yield bot_data
    finally:
        shutdown.set()
        await asyncio.wait_for(task, timeout=10)


async def _pid(connection: McpConnection) -> int:
    result = await asyncio.wait_for(connection.call_tool("pid", {}), timeout=10)
    return int(result.content[0].text)


async def _until(condition) -> None:
    async with asyncio.timeout(10):
        while not condition():
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_killed_subprocess_is_logged_and_replaced(caplog, monkeypatch):
    monkeypatch.setattr(bot_module, "MCP_RESTART_DELAY_SECONDS", 0.5)
    async with _running() as bot_data:
        connection = bot_data["mcp_session"]  # what the agent and jobs keep
        first = await _pid(connection)
        assert (await system.status(bot_data))["mcp"] is True

        with caplog.at_level(logging.INFO, logger="sidekick.bot"):
            os.kill(first, signal.SIGKILL)
            await _until(lambda: not connection.connected)
            assert (await system.status(bot_data))["mcp"] is False
            with pytest.raises(McpUnavailableError, match="restarting"):
                await connection.call_tool("pid", {})

            await _until(lambda: connection.connected)

        assert await _pid(connection) != first
        assert bot_data["mcp_session"] is connection
        assert (await system.status(bot_data))["mcp"] is True
    assert "MCP subprocess is down" in caplog.text
    assert "MCP subprocess restarted" in caplog.text
    assert connection.connected is False


@pytest.mark.asyncio
async def test_calls_in_flight_when_the_subprocess_dies_fail_instead_of_hanging():
    async with _running() as bot_data:
        connection = bot_data["mcp_session"]
        pid = await _pid(connection)
        calls = [asyncio.create_task(connection.call_tool("hang", {})) for _ in range(5)]
        await asyncio.sleep(0.1)
        os.kill(pid, signal.SIGKILL)
        results = await asyncio.wait_for(asyncio.gather(*calls, return_exceptions=True), 10)
        # The LLM sees this text, and must not assume the calls did nothing.
        assert all(isinstance(r, McpUnavailableError) for r in results)
        assert all("may or may not" in str(r) for r in results)


@pytest.mark.asyncio
async def test_shutdown_is_not_reported_as_a_crash(caplog):
    with caplog.at_level(logging.INFO, logger="sidekick.bot"):
        async with _running():
            pass
    assert "down" not in caplog.text


@pytest.mark.asyncio
async def test_shutdown_does_not_wait_for_a_stuck_restart(tmp_path):
    # Answers on the first run; later runs read their input but never reply.
    server = f"""
import os, sys
if os.path.exists({str(tmp_path / "ran")!r}):
    open({str(tmp_path / "stuck")!r}, "w").close()
    sys.stdin.read()
open({str(tmp_path / "ran")!r}, "w").close()
{_SERVER}"""
    loop = asyncio.get_running_loop()
    async with _running(server) as bot_data:
        os.kill(await _pid(bot_data["mcp_session"]), signal.SIGKILL)
        await _until((tmp_path / "stuck").exists)
        await asyncio.sleep(0.1)
        started = loop.time()
    assert loop.time() - started < 5  # _shutdown_services gives up after 5 s


@pytest.mark.asyncio
async def test_first_start_failure_is_raised():
    with pytest.raises(Exception, match="Connection closed|unhandled errors"):
        await bot_module._run_mcp_subprocess(
            StdioServerParameters(command=sys.executable, args=["-c", "raise SystemExit(1)"]),
            asyncio.Event(),
            asyncio.Event(),
            {},
        )


# --- McpConnection (no processes) --------------------------------------------


def _requests(connection: McpConnection):
    return [connection.call_tool("add_task", {}), connection.list_tools()]


def _attached(side_effect) -> McpConnection:
    connection = McpConnection()
    connection.attach(MagicMock(call_tool=side_effect, list_tools=side_effect))
    return connection


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (anyio.ClosedResourceError(), "restarting, try again"),
        (anyio.BrokenResourceError(), "restarting, try again"),
        (
            McpError(ErrorData(code=CONNECTION_CLOSED, message="Connection closed")),
            "may or may not",
        ),
    ],
)
@pytest.mark.asyncio
async def test_lost_connection_errors_say_whether_the_call_was_sent(error, message):
    async def fail(*args):
        raise error

    for request in _requests(_attached(fail)):
        with pytest.raises(McpUnavailableError, match=message):
            await request


@pytest.mark.asyncio
async def test_other_errors_are_passed_through():
    async def fail(*args):
        raise McpError(ErrorData(code=INVALID_PARAMS, message="bad arguments"))

    for request in _requests(_attached(fail)):
        with pytest.raises(McpError, match="bad arguments"):
            await request


@pytest.mark.asyncio
async def test_requests_the_sdk_never_wakes_fail_when_the_connection_is_lost():
    async def hang(*args):
        await asyncio.Event().wait()

    connection = _attached(hang)
    requests = [asyncio.create_task(r) for r in _requests(connection)]
    await asyncio.sleep(0)
    connection.detach()
    results = await asyncio.wait_for(asyncio.gather(*requests, return_exceptions=True), 5)
    assert all(isinstance(r, McpUnavailableError) for r in results)


# --- Backoff (no processes) --------------------------------------------------


async def _delays(monkeypatch, *, uptime: float, restarts: int) -> list[float]:
    """Restart delays when every subprocess dies after ``uptime`` seconds."""
    clock = 0.0
    delays: list[float] = []
    ready, shutdown = asyncio.Event(), asyncio.Event()

    async def serve(params, connection, session_ready, shutdown_event):
        nonlocal clock
        session_ready.set()
        clock += uptime
        raise RuntimeError("died")

    async def wait_for(awaitable, timeout):
        awaitable.close()
        delays.append(timeout)
        if len(delays) == restarts:
            return None  # shutdown requested during the wait
        raise TimeoutError

    monkeypatch.setattr(bot_module, "MCP_RESTART_DELAY_SECONDS", 1.0)
    monkeypatch.setattr(bot_module, "_serve_mcp_session", serve)
    monkeypatch.setattr(bot_module.asyncio, "wait_for", wait_for)
    monkeypatch.setattr(
        bot_module.asyncio, "get_running_loop", lambda: MagicMock(time=lambda: clock)
    )
    await bot_module._run_mcp_subprocess(MagicMock(), ready, shutdown, {})
    return delays


@pytest.mark.asyncio
async def test_crash_loop_backs_off_to_a_cap(monkeypatch):
    delays = await _delays(monkeypatch, uptime=0.1, restarts=8)
    assert delays == [1, 2, 4, 8, 16, 32, 60, 60]


@pytest.mark.asyncio
async def test_backoff_starts_over_after_a_stable_run(monkeypatch):
    assert await _delays(monkeypatch, uptime=3600, restarts=3) == [1, 1, 1]

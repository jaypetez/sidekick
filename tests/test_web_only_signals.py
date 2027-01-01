"""Signal handling in web-only mode.

Runs ``bot.main()`` in a real child process, because the point is what the
process does with the signal. The services are stubbed, so it starts fast.
"""

from __future__ import annotations

import asyncio
import os
import signal
import socket
import subprocess
import sys

import aiohttp
import pytest
from aiohttp import web

from sidekick import bot as bot_module

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")

_CHILD = """
import asyncio, signal
from sidekick import bot

# A child of a background job inherits SIGINT as ignored; start from the default.
signal.signal(signal.SIGINT, signal.default_int_handler)

async def bootstrap(bot_data, bot):
    print("ready", flush=True)
    if {block_in_bootstrap}:
        await asyncio.Event().wait()

async def shutdown(bot_data):
    print("shutting down", flush=True)
    await asyncio.sleep({shutdown_seconds})
    print("clean", flush=True)

bot._bootstrap_services = bootstrap
bot._shutdown_services = shutdown
bot.main()
"""


def _start(tmp_path, *, block_in_bootstrap=False, shutdown_seconds=0.0) -> subprocess.Popen[str]:
    code = _CHILD.format(block_in_bootstrap=block_in_bootstrap, shutdown_seconds=shutdown_seconds)
    env = {**os.environ, "TELEGRAM_BOT_TOKEN": "", "SIDEKICK_CONFIG_DIR": str(tmp_path)}
    proc = subprocess.Popen(
        [sys.executable, "-c", code],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        env=env,
    )
    assert proc.stdout is not None
    assert proc.stdout.readline() == "ready\n"
    return proc


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT])
@pytest.mark.parametrize("block_in_bootstrap", [False, True])
def test_signal_shuts_down_cleanly(tmp_path, signum, block_in_bootstrap):
    with _start(tmp_path, block_in_bootstrap=block_in_bootstrap) as proc:
        try:
            proc.send_signal(signum)
            out, _ = proc.communicate(timeout=10)
        finally:
            proc.kill()
    assert out == "shutting down\nclean\n"
    assert proc.returncode == 0


def test_repeated_sigterm_does_not_interrupt_shutdown(tmp_path):
    with _start(tmp_path, shutdown_seconds=0.5) as proc:
        try:
            proc.send_signal(signal.SIGTERM)
            assert proc.stdout is not None
            assert proc.stdout.readline() == "shutting down\n"
            proc.send_signal(signal.SIGTERM)
            out, _ = proc.communicate(timeout=10)
        finally:
            proc.kill()
    assert out == "clean\n"
    assert proc.returncode == 0


@pytest.mark.asyncio
async def test_shutdown_does_not_wait_for_a_long_web_request(tmp_path, monkeypatch):
    """A slow chat turn must not use up the time `docker stop` allows."""
    monkeypatch.setattr(bot_module, "WEB_SHUTDOWN_TIMEOUT_SECONDS", 0.1, raising=False)
    monkeypatch.setenv("SIDEKICK_DB_PATH", str(tmp_path / "sidekick.db"))
    monkeypatch.delenv("CHRONARY_API_KEY", raising=False)
    monkeypatch.delenv("SIDEKICK_WEB_AUTH_TOKEN", raising=False)
    monkeypatch.setenv("SIDEKICK_WEB_HOST", "127.0.0.1")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    monkeypatch.setenv("SIDEKICK_WEB_PORT", str(port))

    in_handler = asyncio.Event()
    mcp_stopped = False

    async def slow(request: web.Request) -> web.Response:
        in_handler.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    def make_app(**kwargs) -> web.Application:
        app = web.Application()
        app.router.add_get("/", slow)
        return app

    async def mcp(shutdown_event: asyncio.Event) -> None:
        nonlocal mcp_stopped
        await shutdown_event.wait()
        mcp_stopped = True

    async def request() -> None:
        async with aiohttp.ClientSession() as session:
            while True:
                try:
                    await session.get(f"http://127.0.0.1:{port}/")
                except aiohttp.ClientConnectorError:
                    await asyncio.sleep(0.01)  # not listening yet

    monkeypatch.setattr(bot_module, "make_web_app", make_app)
    shutdown_event = asyncio.Event()
    bot_data = {
        "shutdown_event": shutdown_event,
        "mcp_task": asyncio.create_task(mcp(shutdown_event)),
        "web_task": asyncio.create_task(bot_module._run_web({})),
    }
    client = asyncio.create_task(request())
    try:
        await asyncio.wait_for(in_handler.wait(), 10)
        shutdown = asyncio.create_task(bot_module._shutdown_services(bot_data))
        # Not wait_for(): _shutdown_services absorbs the cancellation it sends.
        done, _ = await asyncio.wait({shutdown}, timeout=5)
        assert done, "still waiting for the web request"
    finally:
        client.cancel()
        bot_data["web_task"].cancel()
        await asyncio.gather(client, return_exceptions=True)
    assert mcp_stopped

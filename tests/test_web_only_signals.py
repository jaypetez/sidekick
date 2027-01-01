"""Signal handling in web-only mode.

Runs ``bot.main()`` in a real child process, because the point is what the
process does with the signal. The services are stubbed, so it starts fast.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys

import pytest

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

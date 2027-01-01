"""Tests for the demo data in scripts/capture_screenshots.py (no browser)."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from sidekick.services import system

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "capture_screenshots.py"


@pytest.mark.asyncio
async def test_demo_shows_every_component_as_up():
    spec = importlib.util.spec_from_file_location("capture_screenshots", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    status = await system.status(module._demo_bot_data(ZoneInfo(module.DEMO_TZ)))
    assert status["scheduler"] is True
    assert status["mcp"] is True
    assert status["reminders"] > 0

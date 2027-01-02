"""Sidekick first-run bootstrap.

Creates a Chronary agent + default calendar, writes the IDs to
~/.config/sidekick/config.json, and prints them so they can be dropped
into .env (CHRONARY_AGENT_ID, CHRONARY_CALENDAR_ID).

Usage:
    sidekick-init          # reads CHRONARY_API_KEY from the env or ./.env

In Docker the image's entrypoint is ``sidekick``, so override it:
    docker compose run --rm --entrypoint sidekick-init sidekick
"""

import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv

from . import paths, runtime_config


def _id_of(obj: Any) -> Any:
    """Chronary SDK objects may be Pydantic models or plain dicts; tolerate both."""
    if isinstance(obj, dict):
        return obj["id"]
    return obj.id


def main() -> None:
    # Same as the bot and sidekick-webhook: a bare-metal run picks up ./.env.
    # Already-exported variables win (load_dotenv doesn't override them).
    load_dotenv()
    api_key = os.environ.get("CHRONARY_API_KEY", "").strip()
    if not api_key:
        print(
            "CHRONARY_API_KEY is not set. Get an org key from "
            "https://console.chronary.ai and export it before running.",
            file=sys.stderr,
        )
        sys.exit(1)

    try:
        from chronary import Chronary
    except ImportError:
        print(
            "The `chronary` package isn't installed. Run: pip install chronary",
            file=sys.stderr,
        )
        sys.exit(1)

    # Same file the agent reads (honors CONFIG_FILE / SIDEKICK_CONFIG_DIR).
    config_path = Path(paths.personality_file())
    # Before creating anything in Chronary: every failed run would leave another
    # agent and calendar there.
    try:
        config_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryFile(dir=config_path.parent):
            pass
        if config_path.exists() and not os.access(config_path, os.R_OK | os.W_OK):
            raise PermissionError(f"no access to {config_path}")
    except OSError as exc:
        print(f"Can't write to {config_path.parent}: {exc}", file=sys.stderr)
        print(
            "Nothing was created. With Docker, give the container's user the data folder:\n"
            "  docker compose run --rm --user root --entrypoint chown sidekick "
            "-R app:app /home/app/.config/sidekick",
            file=sys.stderr,
        )
        sys.exit(1)

    # Same reason; the bot treats a blank value as the default too.
    timezone = runtime_config.timezone_name().strip()
    try:
        ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        print(
            f"TIMEZONE is not a known time zone: {timezone!r}. Use a name like "
            "America/Chicago. Nothing was created.",
            file=sys.stderr,
        )
        sys.exit(1)

    client = Chronary(api_key=api_key)

    print("Creating Chronary agent for sidekick...")
    agent = client.agents.create(name="sidekick", type="ai")
    agent_id = _id_of(agent)
    print(f"  agent_id = {agent_id}")

    print("Creating default calendar...")
    calendar = client.agents.calendars.create(
        agent_id,
        name="Sidekick",
        timezone=timezone,
    )
    calendar_id = _id_of(calendar)
    print(f"  calendar_id = {calendar_id}")

    existing: dict[str, Any] = {}
    if config_path.exists():
        try:
            existing = json.loads(config_path.read_text())
        except json.JSONDecodeError:
            existing = {}

    existing["chronary_agent_id"] = agent_id
    existing["chronary_calendar_id"] = calendar_id
    config_path.write_text(json.dumps(existing, indent=2))
    # Match the agent's own writes (agent._write_config): owner-only.
    # chmod's group/other bits are a no-op on Windows.
    try:
        os.chmod(config_path, 0o600)
    except OSError as exc:
        print(f"warning: could not chmod {config_path}: {exc}", file=sys.stderr)

    print()
    print(f"Wrote {config_path}")
    print()
    print("Add these to your .env file (or export them):")
    print(f"  CHRONARY_AGENT_ID={agent_id}")
    print(f"  CHRONARY_CALENDAR_ID={calendar_id}")


if __name__ == "__main__":
    main()

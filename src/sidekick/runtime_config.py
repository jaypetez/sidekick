"""Runtime configuration overlay.

At process start ``dotenv`` has loaded ``.env`` into ``os.environ``.
This module layers runtime overrides on top: values written through
``set_value()`` are persisted to ``~/.config/sidekick/runtime.json``
and win over the environment when ``get()`` is called.

Only an explicit whitelist of keys is editable through this layer.
Secrets (API tokens) are stored verbatim in that JSON file — the file
is chmod'd to 0600 on POSIX (best-effort on Windows) and is never
returned in full from ``as_dict(redacted=True)``.

The personality JSON managed by ``agent.py`` lives in a separate file
(``config.json`` in the same directory) so the two concerns don't
collide.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import stat
import tempfile
import time
from collections.abc import Mapping
from pathlib import Path
from threading import RLock
from typing import Any, Final
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import paths
from .logging_setup import has_masked_credentials, mask_url_credentials

logger = logging.getLogger(__name__)

EDITABLE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "LLM_PROVIDER",
        "ANTHROPIC_API_KEY",
        "CLAUDE_MODEL",
        "OLLAMA_BASE_URL",
        "OLLAMA_MODEL",
        "OLLAMA_NUM_CTX",
        "OLLAMA_NUM_GPU",
        "OLLAMA_KEEP_ALIVE",
        "TIMEZONE",
        "MORNING_REMINDER_TIME",
        "PRE_EVENT_REMINDER_MINUTES",
        "PRE_EVENT_SOURCE",
        "SIDEKICK_MEMORY_ENABLED",
    }
)

# Where pre-event reminders come from: "poll" (check the calendar every 5
# minutes; works anywhere) or "webhook" (Chronary pushes event.reminder to
# /webhooks/chronary; needs a public HTTPS URL). Unset means "poll".
PRE_EVENT_SOURCES: Final[frozenset[str]] = frozenset({"poll", "webhook"})

SECRET_KEYS: Final[frozenset[str]] = frozenset(
    {
        "ANTHROPIC_API_KEY",
        "TELEGRAM_BOT_TOKEN",
        "CHRONARY_API_KEY",
        "SLACK_BOT_TOKEN",
        "SLACK_APP_TOKEN",
        "CHRONARY_WEBHOOK_SECRET",
    }
)


# Not secret as a whole, but may embed ``user:pass@``, which is masked whenever
# the value is shown.
URL_KEYS: Final[frozenset[str]] = frozenset({"OLLAMA_BASE_URL", "SIDEKICK_API_URL"})


class ConfigError(ValueError):
    """Raised on attempts to set non-whitelisted keys."""


DEFAULT_TIMEZONE: Final = "America/Chicago"

# Keys whose new value only takes effect after a process restart (the calendar
# providers, the MCP subprocess and registered cron triggers capture TIMEZONE
# at startup; pin_timezone() holds everything else to the same value).
RESTART_REQUIRED_KEYS: Final[frozenset[str]] = frozenset({"TIMEZONE"})

# What Ollama accepts for ``keep_alive``: seconds, or a duration such as "1h30m".
_KEEP_ALIVE_RE = re.compile(r"-?\d+|[-+]?(?:\d+(?:\.\d+)?(?:ns|us|µs|ms|s|m|h))+")
_HHMM_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


def _default_path() -> str:
    explicit = os.getenv("SIDEKICK_RUNTIME_CONFIG", "").strip()
    if explicit:
        return os.path.expanduser(explicit)
    return str(paths.config_dir() / "runtime.json")


_lock = RLock()
# Resolved lazily (see current_path) so a SIDEKICK_CONFIG_DIR loaded from
# .env after this module is imported is still honored. use_path() pins it.
_path: str | None = None
_overlay: dict[str, str] | None = None  # lazy-loaded; None means "not yet read"
# Why the file is damaged, while it still sits at its own path because moving it
# aside failed. _persist() must not overwrite it.
_unmoved_damage: str | None = None
_pinned_timezone: str | None = None  # see pin_timezone()


def _load() -> dict[str, str]:
    global _overlay
    with _lock:
        if _overlay is None:
            _overlay = _read_overlay(Path(current_path()))
        return _overlay


def _read_overlay(path: Path) -> dict[str, str]:
    """Read the overrides in ``path``. Returns ``{}`` if it doesn't exist.

    A file that exists but doesn't parse is moved aside (and logged) rather
    than treated as empty, so the next save can't erase what was in it. If it
    can't be moved, :func:`_persist` tries again and refuses to overwrite it.
    One that can't be read stays where it is (the cause may be temporary, or a
    wrong owner) until a save would replace it, and is moved aside then.
    """
    global _unmoved_damage
    _unmoved_damage = None
    try:
        # utf-8-sig: some editors add a BOM, which json.loads would reject.
        raw: Any = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}
    except OSError as exc:
        _unmoved_damage = f"cannot be read: {exc.strerror}"
        logger.exception("Cannot read %s; its saved settings are not in effect", path)
        return {}
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        _quarantine(path, str(exc))
        return {}
    if not isinstance(raw, dict):
        _quarantine(path, f"expected a JSON object, got {type(raw).__name__}")
        return {}
    # null means "not set"; str() would make it the text "None".
    return {str(k): str(v) for k, v in raw.items() if v is not None}


def _quarantine(path: Path, reason: str) -> None:
    """Move a damaged file to ``<name>.corrupt-<ts>``, owner-only (it can hold API keys)."""
    global _unmoved_damage
    quarantine = path.with_name(f"{path.name}.corrupt-{int(time.time())}")
    try:
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
    except OSError:
        logger.debug("Could not chmod %s — non-POSIX filesystem?", path)
    try:
        path.replace(quarantine)
    except FileNotFoundError:
        _unmoved_damage = None  # someone else moved it; nothing left to protect
        return
    except OSError:
        # Don't raise: every setting is read through here, including at startup.
        _unmoved_damage = reason
        logger.exception("%s is damaged (%s) and could not be moved aside", path, reason)
        return
    _unmoved_damage = None
    # A running Sidekick never re-reads the file and would overwrite a repaired one.
    logger.error(
        "%s is damaged (%s), so its saved settings are not in effect. Moved it to %s. "
        "To recover them, stop Sidekick, fix that file, move it back, then start Sidekick.",
        path,
        reason,
        quarantine,
    )


def get(key: str, default: str | None = None) -> str | None:
    """Return the effective value: overlay wins, then ``os.environ``, then default."""
    overlay = _load()
    if key in overlay:
        return overlay[key]
    return os.environ.get(key, default)


SOURCE_OVERRIDE: Final = "override"
SOURCE_ENV: Final = "env"
SOURCE_DEFAULT: Final = "default"


def source(key: str) -> str:
    """Where ``get(key)`` resolves from: ``override``, ``env`` or ``default``.

    ``default`` means neither layer has a value, so the caller's built-in
    default (if any) applies.
    """
    if key in _load():
        return SOURCE_OVERRIDE
    if key in os.environ:
        return SOURCE_ENV
    return SOURCE_DEFAULT


def get_bool(key: str, default: bool = False) -> bool:
    raw = get(key)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def get_int(key: str, default: int | None = None) -> int | None:
    raw = get(key)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError:
        logger.warning("runtime_config: %s=%r is not an int; returning default", key, raw)
        return default


def timezone_name() -> str:
    """IANA timezone name in effect (overlay → env → America/Chicago).

    In the running bot this is the value from startup; ``get("TIMEZONE")``
    returns the saved one, which may be waiting for a restart.
    """
    return _pinned_timezone or get("TIMEZONE") or DEFAULT_TIMEZONE


def pin_timezone() -> None:
    """Hold :func:`timezone_name` at its current value until the process exits.

    Called once at startup, so a saved ``TIMEZONE`` change applies everywhere
    at the next restart instead of to only some components right away.
    """
    global _pinned_timezone
    _pinned_timezone = get("TIMEZONE") or DEFAULT_TIMEZONE


def pre_event_source() -> str:
    """Effective pre-event reminder source: ``"poll"`` (default) or ``"webhook"``."""
    value = (get("PRE_EVENT_SOURCE") or "poll").strip().lower()
    return value if value in PRE_EVENT_SOURCES else "poll"


def validate(key: str, value: str) -> None:
    """Raise :class:`ConfigError` if ``value`` is not acceptable for ``key``.

    An empty string is always valid: it means "remove the override".
    """
    if key not in EDITABLE_KEYS:
        raise ConfigError(f"{key} is not user-editable")
    if value == "":
        return
    if key == "TIMEZONE":
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ConfigError(f"TIMEZONE: unknown timezone {value!r}") from exc
    elif key == "MORNING_REMINDER_TIME":
        if not _HHMM_RE.match(value):
            raise ConfigError("MORNING_REMINDER_TIME must be HH:MM (24-hour)")
    elif key == "PRE_EVENT_REMINDER_MINUTES":
        if not value.isdigit():
            raise ConfigError("PRE_EVENT_REMINDER_MINUTES must be a whole number ≥ 0")
    elif key in {"OLLAMA_NUM_CTX", "OLLAMA_NUM_GPU"}:
        try:
            int(value)
        except ValueError as exc:
            raise ConfigError(f"{key} must be an integer") from exc
    elif key == "OLLAMA_KEEP_ALIVE" and not _KEEP_ALIVE_RE.fullmatch(value.strip()):
        raise ConfigError(
            "OLLAMA_KEEP_ALIVE must be a duration such as 5m or 24h, a number of seconds, "
            "or -1 to keep the model loaded"
        )
    elif key in URL_KEYS and has_masked_credentials(value):
        # Never store the mask, and never fill the saved password in for a
        # different URL: that would send it to whatever host was typed.
        raise ConfigError(
            f"{key}: the user name and password are masked. Enter them again to change "
            "the URL (write a literal * as %2A)"
        )
    elif key == "OLLAMA_BASE_URL":
        # The scheme is optional, as it is for the Ollama client itself.
        try:
            _ = urlsplit(value if "://" in value else f"http://{value}").port
        except ValueError:
            # Not chained or echoed: the value may contain a password.
            raise ConfigError(
                "OLLAMA_BASE_URL is not a valid URL (check the host and port, and "
                "percent-encode special characters in a user name or password)"
            ) from None
    elif key == "LLM_PROVIDER" and value.lower() not in {"anthropic", "ollama"}:
        raise ConfigError("LLM_PROVIDER must be 'anthropic' or 'ollama'")
    elif key == "PRE_EVENT_SOURCE" and value.lower() not in PRE_EVENT_SOURCES:
        raise ConfigError("PRE_EVENT_SOURCE must be 'poll' or 'webhook'")
    elif key == "SIDEKICK_MEMORY_ENABLED" and value.lower() not in {"true", "false"}:
        raise ConfigError("SIDEKICK_MEMORY_ENABLED must be 'true' or 'false'")


def is_masked_current(key: str, value: str) -> bool:
    """True when ``value`` is the masked form of what ``key`` is already set to."""
    current = get(key) or ""
    return key in URL_KEYS and value != current and value == mask_url_credentials(current)


def set_value(key: str, value: str, *, persist: bool = True) -> None:
    """Set an editable key. Raises :class:`ConfigError` for non-whitelisted keys."""
    validate(key, value)
    with _lock:
        _commit({**_load(), key: value}, persist=persist)


def unset(key: str, *, persist: bool = True) -> None:
    """Remove an overlay entry. Subsequent reads fall back to ``os.environ``."""
    validate(key, "")
    with _lock:
        overlay = _load()
        if key in overlay:
            _commit({k: v for k, v in overlay.items() if k != key}, persist=persist)


# Internal state kept in the same file, not an editable setting: the built-in
# reminders the user paused, comma-separated.
_PAUSED_BUILTINS_KEY: Final = "_PAUSED_BUILTIN_REMINDERS"


def builtin_paused(reminder_id: str) -> bool:
    """True if the user paused this built-in reminder.

    Says nothing about jobs that are idle for another reason (pre-event
    source is ``webhook``, or the lead time is 0).
    """
    return reminder_id in _load().get(_PAUSED_BUILTINS_KEY, "").split(",")


def set_builtin_paused(reminder_id: str, paused: bool) -> None:
    """Persist whether the user paused this built-in reminder."""
    with _lock:
        overlay = _load()
        ids = {i for i in overlay.get(_PAUSED_BUILTINS_KEY, "").split(",") if i}
        if (reminder_id in ids) == paused:
            return
        ids ^= {reminder_id}
        updated = {k: v for k, v in overlay.items() if k != _PAUSED_BUILTINS_KEY}
        if ids:
            updated[_PAUSED_BUILTINS_KEY] = ",".join(sorted(ids))
        _commit(updated, persist=True)


def update(changes: Mapping[str, str]) -> None:
    """Apply a batch of changes in one write; an empty value removes the override.

    All or nothing: a bad key or value, or a failed write, changes no setting.
    """
    for key, value in changes.items():
        validate(key, value)
    with _lock:
        overlay = _load()
        updated = {k: v for k, v in {**overlay, **changes}.items() if changes.get(k) != ""}
        # The file can go missing under a running bot; then memory alone isn't saved.
        if updated != overlay or (updated and not os.path.exists(current_path())):
            _commit(updated, persist=True)


def _commit(updated: dict[str, str], *, persist: bool) -> None:
    """Make ``updated`` the overlay, but only once it is safely on disk."""
    global _overlay
    if persist:
        _persist(updated)
    _overlay = updated


def _persist(overlay: dict[str, str]) -> None:
    """Atomically write the overlay, owner-only from the moment it exists.

    The file can hold API keys, so it is created 0600 (``mkstemp``) rather
    than written then chmod'd, and swapped in with ``os.replace`` so a crash
    mid-write can never leave a truncated file that would drop every override.
    Raises ``OSError`` rather than overwrite a damaged file it can't move aside.
    """
    path = Path(current_path())
    if _unmoved_damage is not None:
        _quarantine(path, _unmoved_damage)
        if _unmoved_damage is not None:
            raise OSError(f"{path} is damaged and could not be moved aside; not overwriting it")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".runtime-", suffix=".json", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(overlay, indent=2, sort_keys=True))
        try:
            os.chmod(tmp, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            logger.debug("Could not chmod %s — non-POSIX filesystem?", tmp)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _preview(value: str) -> str:
    """Short, opaque hint for the UI — never enough to reconstruct the value."""
    if len(value) <= 4:
        return "set"
    return f"…{value[-4:]}"


def as_dict(*, redacted: bool) -> dict[str, Any]:
    """Return effective values for every editable key.

    With ``redacted=True``, secret keys return
    ``{"set": bool, "preview": "...abcd"}`` instead of the raw value.
    Credentials embedded in a URL (``URL_KEYS``) are masked.
    With ``redacted=False``, raw values are returned — only use this in
    trusted code paths (never on a response that leaves the process).
    """
    out: dict[str, Any] = {}
    for key in sorted(EDITABLE_KEYS):
        value = get(key)
        if key in SECRET_KEYS and redacted:
            if value:
                out[key] = {"set": True, "preview": _preview(value)}
            else:
                out[key] = {"set": False, "preview": ""}
            continue
        if value and key in URL_KEYS and redacted:
            value = mask_url_credentials(value)
        out[key] = value or ""
    return out


# ---------------------------------------------------------------------------
# Test / runtime hooks
# ---------------------------------------------------------------------------


def reset_cache() -> None:
    """Force the next ``get()`` to re-read the file from disk.

    Intended for tests and for tools that mutate ``runtime.json`` out-of-band.
    """
    global _overlay
    with _lock:
        _overlay = None


def use_path(new_path: str | None) -> None:
    """Swap the persistence path, drop the cache and unpin the timezone. Test helper.

    ``None`` restores lazy resolution from the environment.
    """
    global _path, _overlay, _pinned_timezone
    with _lock:
        _path = new_path
        _overlay = None
        _pinned_timezone = None


def current_path() -> str:
    """Return the path the overlay is being read from / persisted to."""
    return _path if _path is not None else _default_path()

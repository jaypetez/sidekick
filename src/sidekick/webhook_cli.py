"""``sidekick-webhook`` — manage the Chronary ``event.reminder`` webhook.

Talks to Chronary directly (not to the running bot). Typical flow once the
dashboard is reachable at a public HTTPS URL (tunnel / reverse proxy)::

    sidekick-webhook register --url https://hooks.example.com/webhooks/chronary
    # the signing secret is saved to $SIDEKICK_CONFIG_DIR/chronary_webhook.secret
    # (0600) — never printed. Paste CHRONARY_WEBHOOK_ID into .env, restart,
    # then set PRE_EVENT_SOURCE=webhook (settings page or .env)
    sidekick-webhook test
    sidekick-webhook status
    sidekick-webhook update   # after changing PRE_EVENT_REMINDER_MINUTES
    sidekick-webhook delete

Chronary refuses private / localhost destinations (the endpoint is
deactivated with ``unsafe_destination_url``), so ``register`` requires an
``https://`` URL.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from collections.abc import Callable, Sequence
from typing import Any
from urllib.parse import urlparse

from chronary import ChronaryError, NotFoundError
from dotenv import load_dotenv

from . import runtime_config
from .web.auth import write_private_file
from .webhooks import REMINDER_EVENT_TYPE, WEBHOOK_PATH, secret_file_path, secret_owner_path

ClientFactory = Callable[[str], Any]

TEST_POLL_SECONDS = 20


def _default_client(api_key: str) -> Any:
    from chronary import Chronary

    return Chronary(api_key=api_key)


def _require_env(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise SystemExit(f"{name} is not set (add it to .env or export it).")
    return value


def _get(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def cmd_register(client: Any, args: argparse.Namespace) -> int:
    url = args.url.strip()
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname:
        print("--url must be a public https:// URL (Chronary rejects private ones).")
        return 2
    if parsed.path.rstrip("/") != WEBHOOK_PATH:
        print(f"note: Sidekick serves webhooks at {WEBHOOK_PATH}; got path {parsed.path!r}.")

    if os.getenv("CHRONARY_WEBHOOK_ID", "").strip() and not args.force:
        print(
            "CHRONARY_WEBHOOK_ID is already set. Run `sidekick-webhook delete` first, "
            "or pass --force to create another subscription. To change only the lead time, "
            "run `sidekick-webhook update`."
        )
        return 2

    secret_path = secret_file_path()
    secret_path.parent.mkdir(parents=True, exist_ok=True)

    webhook = client.webhooks.create(url=url, events=[REMINDER_EVENT_TYPE])
    webhook_id, secret = _get(webhook, "id"), _get(webhook, "secret")
    # The subscription is live from here on. Print its id and store the secret
    # before anything else can fail: without the id it can't be deleted, and
    # Chronary returns the secret exactly once.
    print(f"Registered webhook {webhook_id} -> {url}")

    # Stored owner-only rather than printed, so it never ends up in scrollback
    # or logs; the server reads this file when CHRONARY_WEBHOOK_SECRET is unset.
    write_private_file(secret_path, str(secret).encode("utf-8"))
    write_private_file(secret_owner_path(), str(webhook_id).encode("utf-8"))
    print(f"Signing secret saved to {secret_path} (mode 0600).")
    print()
    print("Add this to your .env:")
    print(f"  CHRONARY_WEBHOOK_ID={webhook_id}")
    print()
    print("Then restart Sidekick and set PRE_EVENT_SOURCE=webhook (settings page or .env).")

    minutes = runtime_config.get_int("PRE_EVENT_REMINDER_MINUTES", 30) or 0
    calendar_id = os.getenv("CHRONARY_CALENDAR_ID", "").strip()
    if calendar_id and minutes > 0:
        # Chronary fires one event.reminder per offset; make the calendar
        # default match Sidekick's lead time (events without their own
        # `reminders` inherit it).
        print()
        try:
            client.calendars.update(calendar_id, default_reminders=[minutes])
        except ChronaryError as exc:
            print(f"Could not set the default reminder on calendar {calendar_id}: {exc}")
            print("The webhook above is registered, but its reminders won't use your lead time.")
            print("To start over: add the id to .env, run `sidekick-webhook delete`, remove the")
            print("id, check CHRONARY_CALENDAR_ID, and run register again.")
            return 1
        print(f"Calendar {calendar_id}: default reminder set to {minutes} minutes.")
    return 0


def cmd_update(client: Any, _args: argparse.Namespace) -> int:
    """Push the current lead time to the calendar; the subscription is untouched."""
    calendar_id = _require_env("CHRONARY_CALENDAR_ID")
    minutes = runtime_config.get_int("PRE_EVENT_REMINDER_MINUTES", 30) or 0
    if minutes <= 0:
        print("PRE_EVENT_REMINDER_MINUTES is 0: Sidekick ignores pre-event webhooks.")
        print("Nothing to change in Chronary. Run this again after setting a lead time.")
        return 0
    client.calendars.update(calendar_id, default_reminders=[minutes])
    print(f"Calendar {calendar_id}: default reminder set to {minutes} minutes.")
    return 0


def cmd_status(client: Any, _args: argparse.Namespace) -> int:
    webhook_id = _require_env("CHRONARY_WEBHOOK_ID")
    webhook = client.webhooks.get(webhook_id)
    print(f"Webhook {webhook_id}")
    print(f"  url:     {_get(webhook, 'url')}")
    print(f"  events:  {', '.join(_get(webhook, 'events') or [])}")
    print(f"  active:  {_get(webhook, 'active')}")
    reason = _get(webhook, "deactivated_reason")
    if reason:
        print(f"  deactivated: {reason}")
    deliveries = client.webhooks.list_deliveries(webhook_id, limit=5)
    rows = _get(deliveries, "data") or []
    print(f"  recent deliveries: {len(rows)}")
    for row in rows:
        print(
            f"    {_get(row, 'created_at')}  {_get(row, 'event_type')}  "
            f"{_get(row, 'status')}  attempts={_get(row, 'attempts')}"
        )
    return 0 if _get(webhook, "active") else 1


def cmd_test(
    client: Any, _args: argparse.Namespace, *, sleep: Callable[[float], None] = time.sleep
) -> int:
    webhook_id = _require_env("CHRONARY_WEBHOOK_ID")
    sent = client.webhooks.send_test(webhook_id, event_type=REMINDER_EVENT_TYPE)
    delivery_id = _get(sent, "delivery_id")
    print(f"Test delivery {delivery_id} queued; waiting for the result...")
    deadline = time.monotonic() + TEST_POLL_SECONDS
    status = "pending"
    detail: Any = None
    while time.monotonic() < deadline:
        detail = client.webhooks.get_delivery(webhook_id, delivery_id)
        status = _get(detail, "status", "pending")
        if status != "pending":
            break
        sleep(1)
    code = _get(detail, "last_response_status")
    error = _get(detail, "last_error_code")
    print(f"  status: {status}  http: {code}  error: {error or '-'}")
    return 0 if status == "delivered" else 1


def cmd_delete(client: Any, _args: argparse.Namespace) -> int:
    webhook_id = _require_env("CHRONARY_WEBHOOK_ID")
    try:
        owner = secret_owner_path().read_text(encoding="utf-8").strip()
    except OSError:
        owner = ""  # registered by a version that didn't note it
    try:
        client.webhooks.delete(webhook_id)
    except NotFoundError:
        print(f"Chronary has no webhook {webhook_id}.")
        if owner != webhook_id:
            # Maybe just a mistyped id: the secret of a live webhook can't be
            # fetched again, so keep it.
            print("Nothing was deleted. Check CHRONARY_WEBHOOK_ID and CHRONARY_API_KEY.")
            if owner:
                print(f"The stored signing secret belongs to webhook {owner}; keep it.")
                print(f"If .env still has the old id, set CHRONARY_WEBHOOK_ID={owner}")
            elif secret_file_path().exists():
                print(f"If the webhook is gone for good, remove {secret_file_path()} yourself.")
            return 1
    if owner and owner != webhook_id:
        # `register --force` replaced the secret; the old webhook's is gone already.
        print(f"Deleted webhook {webhook_id}.")
        print(f"Kept the stored signing secret: it belongs to webhook {owner}.")
        print(f"If .env still has the old id, set CHRONARY_WEBHOOK_ID={owner}")
        return 0
    secret_file_path().unlink(missing_ok=True)
    secret_owner_path().unlink(missing_ok=True)
    print(f"Webhook {webhook_id} and its stored signing secret are deleted.")
    print("Remove CHRONARY_WEBHOOK_ID (and CHRONARY_WEBHOOK_SECRET, if you set it) from .env")
    print("and set PRE_EVENT_SOURCE=poll so the 5-minute check takes over again.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sidekick-webhook", description="Manage Sidekick's Chronary reminder webhook."
    )
    sub = parser.add_subparsers(dest="command", required=True)
    reg = sub.add_parser("register", help="create the event.reminder subscription")
    reg.add_argument("--url", required=True, help=f"public https URL ending in {WEBHOOK_PATH}")
    reg.add_argument("--force", action="store_true", help="register even if one is configured")
    sub.add_parser("update", help="apply PRE_EVENT_REMINDER_MINUTES to the Chronary calendar")
    sub.add_parser("status", help="show the subscription and recent deliveries")
    sub.add_parser("test", help="send a signed test event.reminder and report the result")
    sub.add_parser("delete", help="delete the subscription")
    return parser


COMMANDS: dict[str, Callable[[Any, argparse.Namespace], int]] = {
    "register": cmd_register,
    "update": cmd_update,
    "status": cmd_status,
    "test": cmd_test,
    "delete": cmd_delete,
}


def main(argv: Sequence[str] | None = None, *, client_factory: ClientFactory | None = None) -> int:
    load_dotenv()
    args = build_parser().parse_args(argv)
    client = (client_factory or _default_client)(_require_env("CHRONARY_API_KEY"))
    try:
        return COMMANDS[args.command](client, args)
    except ChronaryError as exc:
        print(f"Chronary refused the request: {exc}", file=sys.stderr)
        if isinstance(exc, NotFoundError):
            print("Check the ids and CHRONARY_API_KEY in your .env.", file=sys.stderr)
        return 1


def entrypoint() -> None:
    sys.exit(main())

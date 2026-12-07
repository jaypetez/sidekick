"""Build Chronary-style signed webhook deliveries for tests.

Mirrors Chronary's v2 scheme (chronary.webhook._v2_message): ``sha256=`` +
hex HMAC-SHA256, keyed with the raw secret string, over these fields joined by
newlines: ``v2``, timestamp, delivery id, event type, ``1``/``0`` test flag,
replay-of id (empty), then the raw body. The deprecated v1 ``X-Signature``
(over ``{timestamp}.{body}``) is sent too, as Chronary does; the SDK ignores it.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from typing import Any

SECRET = "whsec_test_secret_value"
CALENDAR_ID = "cal_ours"


def reminder_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "event_id": "evt_1",
        "calendar_id": CALENDAR_ID,
        "title": "Strategy sync",
        "start_time": "2026-04-17T14:00:00Z",
        "end_time": "2026-04-17T14:30:00Z",
        "reminder_minutes": 10,
    }
    payload.update(overrides)
    return payload


def signed(
    payload: dict[str, Any] | bytes,
    *,
    secret: str = SECRET,
    event_type: str = "event.reminder",
    delivery_id: str = "whd_1",
    timestamp: int | None = None,
    test: bool = False,
) -> tuple[bytes, dict[str, str]]:
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    ts = str(int(time.time()) if timestamp is None else timestamp)
    v2_message = "\n".join(["v2", ts, delivery_id, event_type, "1" if test else "0", "", ""])
    v2 = hmac.new(secret.encode(), v2_message.encode() + body, hashlib.sha256).hexdigest()
    v1 = hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    headers = {
        "Content-Type": "application/json",
        "X-Timestamp": ts,
        "X-Signature-V2": f"sha256={v2}",
        "X-Signature": f"sha256={v1}",
        "X-Chronary-Event-Type": event_type,
        "X-Delivery-Id": delivery_id,
    }
    if test:
        headers["X-Chronary-Test"] = "1"
    return body, headers

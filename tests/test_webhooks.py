"""Unit tests for sidekick.webhooks (verify, parse, format, dedupe)."""

from __future__ import annotations

import sqlite3
import time
from datetime import UTC, datetime, timedelta

import pytest
from chronary import SignatureVerificationError

from sidekick import webhooks
from sidekick.webhooks import DeliveryLog, InvalidPayload, format_reminder, parse_reminder

from .webhook_helpers import CALENDAR_ID, SECRET, reminder_payload, signed


def _parse(body, headers, *, calendar_id=CALENDAR_ID):
    return parse_reminder(body, headers, secret=SECRET, calendar_id=calendar_id)


def test_valid_reminder_parses():
    notice = _parse(*signed(reminder_payload()))
    assert notice is not None
    assert notice.delivery_id == "whd_1"
    assert notice.event_id == "evt_1"
    assert notice.title == "Strategy sync"
    assert notice.start_time == datetime(2026, 4, 17, 14, 0, tzinfo=UTC)
    assert notice.reminder_minutes == 10
    assert notice.is_test is False


def test_bad_signature_rejected():
    body, headers = signed(reminder_payload(), secret="whsec_attacker")
    with pytest.raises(SignatureVerificationError):
        _parse(body, headers)


def test_tampered_body_rejected():
    body, headers = signed(reminder_payload())
    with pytest.raises(SignatureVerificationError):
        _parse(body.replace(b"Strategy", b"Phishing"), headers)


def test_stale_timestamp_rejected():
    body, headers = signed(reminder_payload(), timestamp=int(time.time()) - 3600)
    with pytest.raises(SignatureVerificationError):
        _parse(body, headers)


def test_missing_signature_rejected():
    body, headers = signed(reminder_payload())
    del headers["X-Signature-V2"]
    with pytest.raises(SignatureVerificationError):
        _parse(body, headers)


def test_v1_only_delivery_is_rejected():
    """v1 doesn't cover the delivery id or event type; never fall back to it."""
    body, headers = signed(reminder_payload())
    del headers["X-Signature-V2"]
    assert "X-Signature" in headers
    with pytest.raises(SignatureVerificationError):
        _parse(body, headers)


def test_forged_event_type_breaks_signature():
    body, headers = signed(reminder_payload(), event_type="event.created")
    headers["X-Chronary-Event-Type"] = "event.reminder"
    with pytest.raises(SignatureVerificationError):
        _parse(body, headers)


def test_other_event_types_ignored():
    assert _parse(*signed(reminder_payload(), event_type="event.created")) is None


def test_other_calendar_in_org_ignored():
    assert _parse(*signed(reminder_payload(calendar_id="cal_someone_else"))) is None


def test_test_delivery_passes_the_calendar_filter():
    """Chronary's docs: test payloads carry placeholder ids ending in ``_test``."""
    sample = reminder_payload(event_id="evt_test", calendar_id="cal_test")
    notice = _parse(*signed(sample, test=True))
    assert notice is not None and notice.is_test
    _, plain = format_reminder(notice, "UTC")
    assert plain.startswith("[test] ⏰ Strategy sync starts now (")


def test_calendar_filter_skipped_when_unconfigured():
    notice = _parse(*signed(reminder_payload(calendar_id="cal_x")), calendar_id=None)
    assert notice is not None


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        b"[1, 2]",
        b'{"calendar_id": "cal_ours"}',
        b'{"event_id": "e", "start_time": "soon"}',
    ],
)
def test_signed_but_unusable_payloads_raise(body):
    with pytest.raises(InvalidPayload):
        _parse(*signed(body))


def test_missing_delivery_id_rejected():
    """The v2 signature covers X-Delivery-Id, so a delivery without it is invalid."""
    body, headers = signed(reminder_payload())
    del headers["X-Delivery-Id"]
    with pytest.raises(SignatureVerificationError):
        _parse(body, headers)


def test_delivery_id_comes_from_header():
    notice = _parse(*signed(reminder_payload(), delivery_id="whd_42"))
    assert notice is not None and notice.delivery_id == "whd_42"


@pytest.mark.parametrize("occurrence", [123, "garbage", {"at": "noon"}, "", None])
def test_unusable_occurrence_start_falls_back_to_start_time(occurrence):
    notice = _parse(*signed(reminder_payload(occurrence_start=occurrence)))
    assert notice is not None
    assert notice.start_time == datetime(2026, 4, 17, 14, 0, tzinfo=UTC)


def test_test_header_flagged():
    notice = _parse(*signed(reminder_payload(), test=True))
    assert notice is not None and notice.is_test


def test_blank_title_becomes_untitled():
    notice = _parse(*signed(reminder_payload(title="  ")))
    assert notice is not None and notice.title == "(untitled)"


# --- format_reminder ---------------------------------------------------------------


START = datetime(2026, 4, 17, 14, 0, tzinfo=UTC)  # reminder_payload()'s start_time


def _notice(**overrides):
    payload = reminder_payload(**overrides)
    notice = _parse(*signed(payload))
    assert notice is not None
    return notice


def test_format_converts_to_local_time_same_day():
    now = datetime(2026, 4, 17, 13, 50, tzinfo=UTC)
    v2, plain = format_reminder(_notice(), "America/Chicago", now=now)
    assert plain == "⏰ Strategy sync starts in 10 minutes (9:00 AM)"
    assert "*Strategy sync*" in v2
    assert "\\(9:00 AM\\)" in v2


def test_format_other_day_includes_date_and_day_lead():
    now = datetime(2026, 4, 16, 14, 0, tzinfo=UTC)
    _, plain = format_reminder(_notice(reminder_minutes=1440), "UTC", now=now)
    assert plain == "⏰ Strategy sync starts tomorrow (Fri Apr 17, 2:00 PM)"


@pytest.mark.parametrize(
    ("minutes", "phrase"),
    [
        (1, "in 1 minute"),
        (45, "in 45 minutes"),
        (60, "in 1 hour"),
        (120, "in 2 hours"),
        (90, "in 90 minutes"),
        (150, "in 2 hours 30 minutes"),
        (2880, "in 2 days"),
    ],
)
def test_lead_time_phrases(minutes, phrase):
    now = START - timedelta(minutes=minutes)
    _, plain = format_reminder(_notice(reminder_minutes=minutes), "UTC", now=now)
    assert f"starts {phrase} (" in plain


@pytest.mark.parametrize(
    ("configured", "left", "phrase"),
    [
        (30, timedelta(minutes=29, seconds=40), "starts in 30 minutes"),  # normal delay
        (1440, timedelta(hours=23, minutes=59), "starts tomorrow"),
        (30, timedelta(minutes=12), "starts in 12 minutes"),  # retried later
        (30, timedelta(seconds=5), "starts in 1 minute"),
        (1440, timedelta(hours=20, minutes=30), "starts in 20 hours 30 minutes"),
        (None, timedelta(minutes=10), "starts in 10 minutes"),
        (0, timedelta(seconds=30), "starts in 1 minute"),
        (30, timedelta(0), "already started"),
        (30, timedelta(minutes=-90), "already started"),
    ],
)
def test_late_delivery_states_the_real_time_left(configured, left, phrase):
    notice = _notice(reminder_minutes=configured)
    v2, plain = format_reminder(notice, "UTC", now=START - left)
    assert f"Strategy sync {phrase} (" in plain
    assert f"*Strategy sync* {phrase} " in v2


def test_recurring_reminder_uses_the_occurrence_start():
    """If the two ever differ, occurrence_start is the one that names this occurrence."""
    notice = _notice(
        start_time="2026-01-02T14:00:00Z",
        occurrence_start="2026-04-17T14:00:00Z",
    )
    _, plain = format_reminder(notice, "UTC", now=START - timedelta(minutes=10))
    assert plain == "⏰ Strategy sync starts in 10 minutes (2:00 PM)"


def test_format_escapes_markdown_in_title_and_marks_tests():
    notice = _parse(*signed(reminder_payload(title="Q3_review *draft*"), test=True))
    assert notice is not None
    v2, plain = format_reminder(notice, "UTC", now=datetime(2026, 4, 17, tzinfo=UTC))
    assert "Q3\\_review \\*draft\\*" in v2
    assert plain.startswith("[test] ")
    assert v2.startswith("\\[test\\] ")


# --- DeliveryLog ---------------------------------------------------------------------


def test_delivery_log_dedupes():
    log = DeliveryLog(conn=sqlite3.connect(":memory:", check_same_thread=False))
    assert log.record("whd_1") is True
    assert log.record("whd_1") is False
    assert log.record("whd_2") is True


def test_delivery_log_survives_restart(tmp_path):
    db = str(tmp_path / "s.db")
    assert DeliveryLog(db).record("whd_1") is True
    assert DeliveryLog(db).record("whd_1") is False


def test_delivery_log_prunes_old_ids(monkeypatch):
    log = DeliveryLog(conn=sqlite3.connect(":memory:", check_same_thread=False))
    clock = [1_000_000.0]
    monkeypatch.setattr(webhooks.time, "time", lambda: clock[0])
    log.record("old")
    clock[0] += webhooks.DELIVERY_RETENTION_SECONDS + 1
    log.record("new")
    rows = log._conn.execute("SELECT delivery_id FROM webhook_deliveries").fetchall()
    assert [r[0] for r in rows] == ["new"]


def test_helper_signature_matches_sdk_signer():
    """Guard against the test helper drifting from Chronary's real scheme."""
    from chronary.webhook import _compute_signature, _v2_message

    body, headers = signed(reminder_payload(), test=True)
    message = _v2_message(
        headers["X-Timestamp"], headers["X-Delivery-Id"], "event.reminder", True, None, body
    )
    assert headers["X-Signature-V2"] == _compute_signature(SECRET, message)

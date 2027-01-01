"""Verify the logging redaction filter scrubs common secret patterns."""

from __future__ import annotations

import ast
import logging
from pathlib import Path

import pytest

import sidekick
from sidekick.logging_setup import install_redaction_filter, redact_error, safe_repr


@pytest.fixture
def redacted_root(caplog: pytest.LogCaptureFixture) -> logging.Logger:
    from sidekick.logging_setup import RedactionFilter

    install_redaction_filter()
    # caplog uses its own handler — attach the filter to it explicitly so
    # captured records reflect what real handlers would emit.
    caplog.handler.addFilter(RedactionFilter())
    return logging.getLogger()


def test_filter_redacts_api_key_in_message(
    caplog: pytest.LogCaptureFixture, redacted_root: logging.Logger
) -> None:
    caplog.set_level(logging.INFO)
    logger = logging.getLogger("sidekick.test.redact")
    logger.info("api_key=secret123 should not appear")
    blob = caplog.text
    assert "secret123" not in blob
    assert "[REDACTED]" in blob


def test_filter_redacts_token_in_arg(
    caplog: pytest.LogCaptureFixture, redacted_root: logging.Logger
) -> None:
    caplog.set_level(logging.INFO)
    logger = logging.getLogger("sidekick.test.redact")
    logger.info("payload: %s", "token=abc.def.ghi")
    blob = caplog.text
    assert "abc.def.ghi" not in blob
    assert "[REDACTED]" in blob


def test_own_messages_are_not_garbled() -> None:
    """``TOKEN not set`` is logged as ``TOKEN [REDACTED] set``, the opposite.

    Reword a message that fails here: put a comma, a full stop or a bracket
    after the setting's name. Don't loosen the filter.
    """
    garbled = []
    for path in Path(sidekick.__file__).parent.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "logger"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and "[REDACTED]" in redact_error(Exception(node.args[0].value))
            ):
                garbled.append(f"{path.name}:{node.lineno}: {node.args[0].value}")
    assert garbled == []


def test_install_is_idempotent() -> None:
    install_redaction_filter()
    install_redaction_filter()
    root = logging.getLogger()
    from sidekick.logging_setup import RedactionFilter

    assert sum(isinstance(f, RedactionFilter) for f in root.filters) == 1


def test_safe_repr_truncates_long_strings() -> None:
    s = "x" * 500
    out = safe_repr(s)
    assert len(out) < len(s)
    assert "truncated" in out


def test_safe_repr_redacts() -> None:
    out = safe_repr("password=hunter2")
    assert "hunter2" not in out
    assert "[REDACTED]" in out


_FAKE_BOT_TOKEN = "123456789:AAH4fakeFAKEfake_fake-FAKEfake1234567"


def test_filter_redacts_bare_telegram_token_in_url(
    caplog: pytest.LogCaptureFixture, redacted_root: logging.Logger
) -> None:
    """python-telegram-bot's URLs carry the token with no ``token=`` keyword."""
    caplog.set_level(logging.INFO)
    logging.getLogger("sidekick.test.redact").info(
        "HTTP Request: POST %s", f"https://api.telegram.org/bot{_FAKE_BOT_TOKEN}/getUpdates"
    )
    assert "AAH4fake" not in caplog.text
    assert "bot123456789:[REDACTED]" in caplog.text


def test_filter_redacts_non_string_args(
    caplog: pytest.LogCaptureFixture, redacted_root: logging.Logger
) -> None:
    """httpx passes an ``httpx.URL`` object, not a str, as the log arg."""
    import httpx

    caplog.set_level(logging.INFO)
    url = httpx.URL(f"https://api.telegram.org/bot{_FAKE_BOT_TOKEN}/getMe")
    logging.getLogger("sidekick.test.redact").info("HTTP Request: GET %s", url)
    assert "AAH4fake" not in caplog.text


def test_filter_keeps_numeric_args_intact(
    caplog: pytest.LogCaptureFixture, redacted_root: logging.Logger
) -> None:
    caplog.set_level(logging.INFO)
    logging.getLogger("sidekick.test.redact").info("retry %d of %d", 2, 5)
    assert "retry 2 of 5" in caplog.text


def test_httpx_logger_is_quiet_after_bot_import() -> None:
    """Belt and braces: bot.py drops httpx below INFO so URLs never log."""
    import os

    os.environ.setdefault("TELEGRAM_BOT_TOKEN", "test-token-not-real")
    import sidekick.bot  # noqa: F401

    assert logging.getLogger("httpx").getEffectiveLevel() >= logging.WARNING


@pytest.mark.parametrize(
    "text",
    [
        "Authorization: Bearer FAKEVALUE",
        "authorization=Bearer FAKEVALUE",
        "Authorization: Basic FAKEVALUE",
        "Bearer FAKEVALUE",
        '{"api_key": "FAKEVALUE"}',
        "{'api_key': 'FAKEVALUE'}",
        "{b'api_key': b'FAKEVALUE'}",
        '{"Authorization": "Bearer FAKEVALUE"}',
        '{"password":"two words, FAKEVALUE"}',
        r'{"password": "a\"FAKEVALUE"}',
        r'{"body": "{\"api_key\": \"FAKEVALUE\"}"}',
        '{"api_key": "FAKEVALUE',  # cut short
        "Incorrect API key provided: FAKEVALUE",
        "API key: FAKEVALUE",
        "secret_key=FAKEVALUE",
        "SECRET-KEY: 'FAKEVALUE'",
        "[(b'x-api-key', b'FAKEVALUE')]",
        '("token", "FAKEVALUE")',
        "{'token': ['first', 'FAKEVALUE']}",
        "{'token': [b'FAKEVALUE",  # cut short
        "token: bearer token FAKEVALUE",
        "connecting to http://user:FAKEVALUE@gpu-box:11434/api",
    ],
)
def test_redacts_common_credential_shapes(text: str) -> None:
    out = safe_repr(text)
    assert "FAKEVALUE" not in out
    assert "[REDACTED]" in out or "***@" in out
    assert safe_repr(out) == out  # the filter can run twice on one record


def test_redaction_keeps_the_rest_of_the_text() -> None:
    assert (
        safe_repr('{"api_key": "FAKEVALUE", "model": "m"} from http://host:1/a')
        == '{"api_key": "[REDACTED]", "model": "m"} from http://host:1/a'
    )
    assert safe_repr("Authorization: Bearer FAKEVALUE ok") == "Authorization: Bearer [REDACTED] ok"
    assert safe_repr("max_tokens: 1024, mail a@example.com") == (
        "max_tokens: 1024, mail a@example.com"
    )


def test_filter_redacts_secret_named_only_in_format_string(
    caplog: pytest.LogCaptureFixture, redacted_root: logging.Logger
) -> None:
    logging.getLogger("sidekick.test.redact").warning("token=%s for %s", "FAKEVALUE", "alice")
    assert "token=[REDACTED] for alice" in caplog.text


def test_filter_survives_unformattable_record(
    caplog: pytest.LogCaptureFixture, redacted_root: logging.Logger
) -> None:
    logging.getLogger("sidekick.test.redact").warning("count %d", "token=FAKEVALUE")
    assert "count %d" in caplog.text
    assert "FAKEVALUE" not in caplog.text


def test_filter_redacts_traceback_but_keeps_it(
    caplog: pytest.LogCaptureFixture, redacted_root: logging.Logger
) -> None:
    try:
        try:
            raise ValueError(f"The token `{_FAKE_BOT_TOKEN}` was rejected by the server.")
        except ValueError as exc:
            raise RuntimeError("startup failed") from exc
    except RuntimeError:
        logging.getLogger("sidekick.test.redact").exception("boom")
    assert "AAH4fake" not in caplog.text
    assert "Traceback (most recent call last)" in caplog.text
    assert "test_logging_redaction.py" in caplog.text
    assert "was rejected by the server." in caplog.text
    assert "RuntimeError: startup failed" in caplog.text


def test_filter_redacts_stack_info(
    caplog: pytest.LogCaptureFixture, redacted_root: logging.Logger
) -> None:
    record = logging.LogRecord("x", logging.INFO, "f.py", 1, "hi", (), None)
    record.stack_info = "Stack:\n  password=FAKEVALUE"
    logging.getLogger("sidekick.test.redact").handle(record)
    assert "Stack:" in caplog.text
    assert "FAKEVALUE" not in caplog.text


def test_uncaught_exception_is_redacted_on_stderr() -> None:
    """Run a real interpreter: the hook has to cover what Python itself prints."""
    import subprocess
    import sys

    code = (
        "from sidekick.logging_setup import install_redacting_excepthook\n"
        "install_redacting_excepthook()\n"
        "parts = ['123456789', 'AAH4fake' * 5]\n"
        "raise RuntimeError('rejected ' + ':'.join(parts))\n"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert proc.returncode == 1
    assert "Traceback (most recent call last)" in proc.stderr
    assert "RuntimeError: rejected bot123456789:[REDACTED]" in proc.stderr
    assert "AAH4fake" not in proc.stderr


@pytest.mark.parametrize(
    ("raw", "shown"),
    [
        ("http://user:hunter2@gpu-box:11434", "http://***@gpu-box:11434"),
        ("user:hunter2@gpu-box:11434", "***@gpu-box:11434"),
        ("http://user:hun/ter2@gpu-box", "http://***@gpu-box"),
        ("http://user:hun#ter2@gpu-box", "http://***@gpu-box"),
        ("http://user:hun@ter2@gpu-box", "http://***@gpu-box"),
        ("user:x://hunter2@gpu-box", "***@gpu-box"),
        ("http://user:hunter2@gpu-box:abc", "http://***@gpu-box:abc"),
        ("http://gpu-box:11434", "http://gpu-box:11434"),
        ("gpu-box:11434", "gpu-box:11434"),
    ],
)
def test_mask_url_credentials(raw: str, shown: str) -> None:
    from sidekick.logging_setup import mask_url_credentials

    assert mask_url_credentials(raw) == shown
    assert mask_url_credentials(shown) == shown


def test_redaction_of_lists_and_key_phrases_keeps_the_rest() -> None:
    assert safe_repr("{'token': ['a', 'b'], 'n': 1}") == "{'token': [REDACTED], 'n': 1}"
    assert safe_repr("The API key is not valid") == "The API key is not valid"


@pytest.mark.parametrize(
    "text",
    [
        "token " * 20000,
        "token: [" * 20000,
        "token: ['" * 20000,
        "'token', " * 20000,
        "api key " * 20000,
    ],
)
def test_redaction_time_does_not_explode(text: str) -> None:
    import time

    start = time.perf_counter()
    safe_repr(text)
    assert time.perf_counter() - start < 2


def test_redact_error() -> None:
    from sidekick.logging_setup import redact_error

    exc = ValueError("Illegal header value b'Bearer FAKEVALUE '")
    assert redact_error(exc) == "Illegal header value b'Bearer [REDACTED] '"
    assert redact_error(ValueError("calendar not found")) == "calendar not found"

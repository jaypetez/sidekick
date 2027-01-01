"""Logging setup with a redaction filter for accidentally-logged secrets.

Installs a logging filter on the root logger that scans the formatted
message and any traceback for common secret patterns (``api_key=...``,
``token: ...``, ``Authorization: Bearer ...``, ``{"password": "..."}``,
``scheme://user:pass@host``) and replaces the value with ``[REDACTED]``
(``***`` in URLs). ``install_redacting_excepthook`` does the same for an
uncaught exception, which Python prints to stderr without using logging.

This is defense-in-depth: code should not log secrets in the first place,
but a stray ``logger.info("payload=%s", payload)`` should never reveal a
bearer token to anyone tailing logs.
"""

from __future__ import annotations

import logging
import re
import sys
import traceback
from types import TracebackType

_SECRET_RE = re.compile(
    r"(?i)(?P<key>api[-_]?key|api key(?: provided)?(?=\s*[:=])|token|secret(?:[-_]key)?"
    r"|password|authorization|bearer)"
    # ``key=``, ``key: ``, ``"key": `` (also backslash-escaped), ``"key", "``
    # (a header tuple), or a plain space. Only spaces within a line count, so a
    # source line that ends in "token" doesn't eat the next line of a traceback.
    r"(?P<sep>(?:\\*['\"])?\s*[:=]\s*(?:b(?=['\"]))?|\\*['\"]\s*,\s*b?(?=\\*['\"])|[^\S\r\n]+)"
    r"(?:"
    # A quoted value runs to its closing quote, or to the end of the line if
    # the text was cut short.
    r"(?P<quote>\\*['\"])(?:(?!(?P=quote))(?:\\.|[^\\\r\n]))*(?:(?P=quote))?"
    # A list of quoted values goes as a whole. ``REDACTED`` keeps a second pass
    # from changing the text.
    r"|\[(?:REDACTED|\s*b?\\*['\"][^\]\r\n]*)\]?"
    # A bare value is one word, after an optional auth scheme.
    r"|(?P<scheme>(?:(?:bearer|basic|digest|token)[^\S\r\n]+)+)?[^\s'\",;]+"
    r")"
)

# Telegram bot tokens (``123456789:AA...``, 35-char secret part) carry no
# ``token=`` keyword — they appear bare inside API URLs like
# ``https://api.telegram.org/bot<TOKEN>/getUpdates``.
_TELEGRAM_TOKEN_RE = re.compile(r"\b(?:bot)?(\d{6,12}):[A-Za-z0-9_-]{30,}")

# ``user:pass@`` in the authority of a URL anywhere in the text.
_URL_USERINFO_RE = re.compile(r"://[^\s/?#'\"]+@")

_URL_SCHEME_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://")

# Stands in for the ``user:pass`` part of a URL shown to people.
URL_MASK = "***"


def _redact_match(m: re.Match[str]) -> str:
    quote = m["quote"] or ""
    return f"{m['key']}{m['sep']}{m['scheme'] or ''}{quote}[REDACTED]{quote}"


def _redact(text: str) -> str:
    text = _SECRET_RE.sub(_redact_match, text)
    text = _URL_USERINFO_RE.sub(f"://{URL_MASK}@", text)
    return _TELEGRAM_TOKEN_RE.sub(lambda m: f"bot{m.group(1)}:[REDACTED]", text)


def redact_error(exc: BaseException) -> str:
    """``str(exc)`` with secrets removed, for error text that leaves the process.

    A library's error can quote what it was given, such as a request header.
    """
    return _redact(str(exc))


def mask_url_credentials(value: str) -> str:
    """Mask ``user:pass@`` in a setting whose whole value is a URL.

    Deliberately not a URL parser: the scheme may be missing and the password
    may contain an unescaped ``/``, ``#`` or ``@``, so everything up to the
    last ``@`` is hidden. An ``@`` in the path hides too much, never too little.
    """
    scheme = _URL_SCHEME_RE.match(value)
    start = scheme.end() if scheme else 0
    _, at, rest = value[start:].rpartition("@")
    return f"{value[:start]}{URL_MASK}@{rest}" if at else value


def has_masked_credentials(value: str) -> bool:
    """True when the credentials in a URL contain the mask, not a real value."""
    return URL_MASK in value.rpartition("@")[0]


_MAX_STR_LEN = 200


def safe_repr(value: object) -> str:
    """Return a redacted, length-bounded repr of *value* for logging."""
    s = value if isinstance(value, str) else repr(value)
    s = _redact(s)
    if len(s) > _MAX_STR_LEN:
        s = s[:_MAX_STR_LEN] + "...[truncated]"
    return s


class RedactionFilter(logging.Filter):
    """Logging filter that scrubs secrets from messages and tracebacks."""

    def filter(self, record: logging.LogRecord) -> bool:
        # Scan the finished message: a secret passed as an argument may only be
        # recognizable next to the format string (``"token=%s"``).
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001 — a broken log call must never kill the caller
            # logging would print the raw arguments to stderr; drop them instead.
            template = _redact(record.msg) if isinstance(record.msg, str) else type(record.msg)
            record.msg = f"{template} [message could not be formatted]"
            record.args = ()
        else:
            redacted = _redact(message)
            if redacted != message:
                record.msg = redacted
                record.args = ()
        # Formatters reuse ``exc_text`` when it is set, so every handler prints
        # the redacted traceback.
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = _redact(record.exc_text)
        if record.stack_info:
            record.stack_info = _redact(record.stack_info)
        return True


def install_redaction_filter() -> None:
    """Attach the redaction filter to the root logger and all its handlers.

    The filter is attached both to the root logger (in case handlers are
    added later) and to every existing root handler (because logger-level
    filters do not apply to records that arrive via propagation from
    child loggers — only handler-level filters do).
    """
    flt = RedactionFilter()
    root = logging.getLogger()
    if not any(isinstance(f, RedactionFilter) for f in root.filters):
        root.addFilter(flt)
    for handler in root.handlers:
        if not any(isinstance(f, RedactionFilter) for f in handler.filters):
            handler.addFilter(flt)


def _redacting_excepthook(
    exc_type: type[BaseException], exc: BaseException, tb: TracebackType | None
) -> None:
    if sys.stderr is not None:
        sys.stderr.write(_redact("".join(traceback.format_exception(exc_type, exc, tb))))
        sys.stderr.flush()


def install_redacting_excepthook() -> None:
    """Redact the traceback Python prints when an exception ends the process."""
    sys.excepthook = _redacting_excepthook

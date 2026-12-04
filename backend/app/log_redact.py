"""Secret masking for log output (URL `key=` params, API keys, bearer tokens).

httpx logs every request URL at INFO, and `raise_for_status()` errors embed the URL too,
so a `?key=<secret>` query string would otherwise land in log files verbatim.
"""

from __future__ import annotations

import logging
import re
from typing import Any

MASK = "***"

_QUERY_SECRET_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9])((?:api[_-]?key|access[_-]?token|key|token|secret|password|signature)=)"
    r"[^&\s\"'#)>\]]+"
    # OAuth authorization codes are long; short `code=1` (exit codes) stays readable
    r"|(?<![A-Za-z0-9])(code=)[^&\s\"'#)>\]]{16,}"
)
_TOKEN_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"AIza[0-9A-Za-z_\-]{20,}"), "AIza" + MASK),
    (re.compile(r"gsk_[0-9A-Za-z]{20,}"), "gsk_" + MASK),
    (re.compile(r"\bchr_[0-9A-Za-z_\-]{16,}"), "chr_" + MASK),
    (re.compile(r"(?i)\b(Bearer\s+)[0-9A-Za-z._~+/\-]{12,}=*"), r"\1" + MASK),
    # session JWTs, Telegram bot tokens, OpenAI-style / GitHub / Google OAuth client secrets
    (re.compile(r"\beyJ[0-9A-Za-z_\-]{8,}\.[0-9A-Za-z_\-]{8,}\.[0-9A-Za-z_\-]{8,}"), "eyJ" + MASK),
    (re.compile(r"\b\d{8,10}:[0-9A-Za-z_\-]{30,50}"), "tg:" + MASK),
    (re.compile(r"\bsk-[0-9A-Za-z_\-]{20,}"), "sk-" + MASK),
    (re.compile(r"\b(?:ghp|gho|ghs|github_pat)_[0-9A-Za-z_]{20,}"), "gh_" + MASK),
    (re.compile(r"\bGOCSPX-[0-9A-Za-z_\-]{10,}"), "GOCSPX-" + MASK),
)

SENSITIVE_LOGGERS = ("httpx", "httpcore", "uvicorn.access", "uvicorn.error")


def redact_text(text: str) -> str:
    if not text:
        return text
    out = _QUERY_SECRET_RE.sub(lambda m: (m.group(1) or m.group(2)) + MASK, text)
    for pattern, repl in _TOKEN_PATTERNS:
        out = pattern.sub(repl, out)
    return out


def redact_value(value: Any) -> Any:
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        return {k: redact_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return type(value)(redact_value(v) for v in value)
    return value


def structlog_redact_processor(_logger: Any, _method: str, event_dict: dict) -> dict:
    """structlog processor: masks secrets in every string field (also stdlib records via foreign_pre_chain)."""
    return {k: redact_value(v) for k, v in event_dict.items()}


class RedactingFilter(logging.Filter):
    """Logger-level filter for stdlib loggers that have their own handlers (uvicorn)."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            # Preserve uvicorn.access's 5-tuple record.args (AccessFormatter unpacks it).
            if isinstance(record.args, tuple) and record.args:
                if isinstance(record.msg, str):
                    record.msg = redact_text(record.msg)
                record.args = tuple(redact_value(a) for a in record.args)
            elif isinstance(record.args, dict) and record.args:
                if isinstance(record.msg, str):
                    record.msg = redact_text(record.msg)
                record.args = {k: redact_value(v) for k, v in record.args.items()}
            else:
                record.msg = redact_text(record.getMessage())
                record.args = ()
            if record.exc_text:
                record.exc_text = redact_text(record.exc_text)
        except Exception:
            pass
        return True


def install_redaction(level_for_http: int = logging.WARNING) -> None:
    """Attach the filter to URL-logging loggers and keep httpx/httpcore at WARNING (no per-request URLs)."""
    for name in SENSITIVE_LOGGERS:
        lg = logging.getLogger(name)
        if not any(isinstance(f, RedactingFilter) for f in lg.filters):
            lg.addFilter(RedactingFilter())
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(level_for_http)

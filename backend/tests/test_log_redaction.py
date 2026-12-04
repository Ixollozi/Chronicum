"""Secrets must not reach log output: httpx request URLs (`?key=`), error strings, bearer tokens."""

from __future__ import annotations

import io
import logging

import httpx
import pytest
import structlog

from app import logging_setup
from app.log_redact import RedactingFilter, install_redaction, redact_text

FAKE_GOOGLE = "AIza" + "Sy" + "A" * 33
FAKE_GROQ = "gsk_" + "b" * 40
URL = f"https://generativelanguage.googleapis.com/v1beta/models/m:embedContent?key={FAKE_GOOGLE}"


def test_redact_text_masks_url_key_and_known_token_shapes():
    assert redact_text(URL).endswith("embedContent?key=***")
    assert FAKE_GOOGLE not in redact_text(f"bare {FAKE_GOOGLE} inside text")
    assert redact_text(f"GET /x?a=1&api_key={FAKE_GROQ}&b=2") == "GET /x?a=1&api_key=***&b=2"
    assert FAKE_GROQ not in redact_text(f"token {FAKE_GROQ}")
    assert "abcdef1234567890" not in redact_text("Authorization: Bearer abcdef1234567890")
    assert redact_text("plain text without secrets: sort_order=asc monkey=1") == (
        "plain text without secrets: sort_order=asc monkey=1"
    )


def _snapshot_http() -> dict:
    """Save httpx/httpcore logger state; other tests (alembic fileConfig) may leave them disabled."""
    state = {}
    for n in ("httpx", "httpcore"):
        lg = logging.getLogger(n)
        state[n] = (lg.level, list(lg.filters), lg.disabled)
        lg.disabled = False
    return state


def _restore_http(state: dict) -> None:
    for n, (lvl, flt, dis) in state.items():
        lg = logging.getLogger(n)
        lg.setLevel(lvl)
        lg.filters = flt
        lg.disabled = dis


@pytest.fixture()
def captured_root():
    """Real project formatter on a StringIO handler; restores root logging state afterwards."""
    root = logging.getLogger()
    saved = (list(root.handlers), root.level)
    saved_http = _snapshot_http()
    buf = io.StringIO()
    handler = logging.StreamHandler(buf)
    handler.setFormatter(logging_setup.build_formatter())
    root.handlers = [handler]
    root.setLevel(logging.INFO)
    structlog.configure(
        processors=[*logging_setup.build_shared_processors(), structlog.stdlib.ProcessorFormatter.wrap_for_formatter],
        logger_factory=structlog.stdlib.LoggerFactory(),
        cache_logger_on_first_use=False,
    )
    try:
        yield buf
    finally:
        root.handlers, root.level = saved[0], saved[1]
        _restore_http(saved_http)


@pytest.mark.asyncio
async def test_httpx_request_log_never_contains_key_even_at_info(captured_root):
    logging.getLogger("httpx").setLevel(logging.INFO)
    logging.getLogger("httpx").addFilter(RedactingFilter())

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await client.post(URL, json={})

    out = captured_root.getvalue()
    lg = logging.getLogger("httpx")
    assert "HTTP Request" in out, (lg.level, lg.disabled, lg.propagate, logging.root.manager.disable, lg.handlers)
    assert FAKE_GOOGLE not in out
    assert "key=***" in out


@pytest.mark.asyncio
async def test_pipeline_masks_key_without_logger_filter(captured_root):
    """Formatter-level processor is the safety net for records from any logger."""
    logging.getLogger("some.other.lib").info("calling %s", URL)
    out = captured_root.getvalue()
    assert FAKE_GOOGLE not in out and "key=***" in out


def test_structlog_error_string_and_exception_are_masked(captured_root):
    log = structlog.get_logger("test")
    try:
        raise RuntimeError(f"Client error '429' for url '{URL}'")
    except RuntimeError as exc:
        log.warning("google_embed_failed", error=str(exc)[:300], extra={"url": URL})
        logging.getLogger("x").error("boom", exc_info=True)
    out = captured_root.getvalue()
    assert FAKE_GOOGLE not in out
    assert out.count("key=***") >= 3


def test_install_redaction_keeps_httpx_quiet_and_is_idempotent():
    saved_http = _snapshot_http()
    try:
        for n in saved_http:
            logging.getLogger(n).filters = []
        install_redaction()
        install_redaction()
        for name in ("httpx", "httpcore"):
            lg = logging.getLogger(name)
            assert lg.level == logging.WARNING
            assert sum(isinstance(f, RedactingFilter) for f in lg.filters) == 1
    finally:
        _restore_http(saved_http)


def test_setup_logging_writes_masked_file(tmp_path, monkeypatch):
    monkeypatch.setattr(logging_setup, "PROJECT_ROOT", tmp_path)
    root = logging.getLogger()
    saved = (list(root.handlers), root.level)
    saved_http = _snapshot_http()
    try:
        logging_setup.setup_logging("INFO")
        structlog.get_logger("t").warning("leak_check", detail=f"GET {URL}")
        logging.getLogger("httpx").warning("HTTP Request: POST %s", URL)
        for h in root.handlers:
            h.flush()
        text = (tmp_path / "data" / "logs" / "chronicum.log").read_text(encoding="utf-8")
        assert "leak_check" in text and "HTTP Request" in text
        assert FAKE_GOOGLE not in text
    finally:
        for h in root.handlers:
            if h not in saved[0]:
                h.close()
        root.handlers, root.level = saved
        _restore_http(saved_http)


def test_redacting_filter_preserves_uvicorn_access_5_tuple():
    from uvicorn.logging import AccessFormatter

    rec = logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg='%s - "%s %s HTTP/%s" %d',
        args=("192.168.68.110:5555", "GET", f"/api/auth/google/callback?code=4/0AfJohXn1234567890abcdef&key={FAKE_GOOGLE}", "1.1", 307),
        exc_info=None,
    )
    assert RedactingFilter().filter(rec) is True
    formatted = AccessFormatter().format(rec)
    assert "307" in formatted
    assert FAKE_GOOGLE not in formatted
    assert "4/0AfJohXn1234567890abcdef" not in formatted
    assert "code=***" in formatted and "key=***" in formatted



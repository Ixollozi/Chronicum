from __future__ import annotations

import asyncio
from urllib.parse import urljoin, urlparse

import httpx

from app.logging_setup import get_logger
from app.pipelines.web_reader import (
    WebExtractResult,
    extract_html_locally,
    get_web_reader_mode,
    is_antibot_or_challenge,
    is_github_structured_url,
    needs_rich_web_reader,
    read_web_with_agent_reach,
)

log = get_logger(__name__)

MAX_ARTICLE_BYTES = 5 * 1024 * 1024  # 5 MiB cap for fetched HTML/text
MAX_REDIRECTS = 5
_DIRECT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
}
from app.net_safety import BLOCKED_HOSTNAMES as _BLOCKED_HOSTNAMES  # noqa: F401 — re-export
from app.net_safety import UnsafeURLError, validate_public_http_url  # noqa: F401 — re-export
from app.net_safety import is_public_ip as _is_public_ip  # noqa: F401 — re-export
from app.net_safety import validate_public_http_url_sync as _validate_public_http_url_sync


def _is_pdf_content_type(content_type: str) -> bool:
    ct = (content_type or "").split(";", 1)[0].strip().lower()
    return ct in {"application/pdf", "application/x-pdf"}


def _check_content_type(content_type: str) -> None:
    ct = (content_type or "").split(";", 1)[0].strip().lower()
    if not ct:
        return
    if ct.startswith("text/") or ct in {
        "application/xhtml+xml",
        "application/xml",
        "application/json",
        "application/pdf",
        "application/x-pdf",
    }:
        return
    raise ValueError(f"Unsupported article Content-Type: {ct}")


def _enforce_text_byte_cap(text: str, max_bytes: int) -> str:
    encoded = text.encode("utf-8", errors="ignore")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore").rstrip()


def _pick_better_result(local_res: WebExtractResult, rich_res: WebExtractResult, reason: str) -> WebExtractResult:
    """Choose between direct HTML parse and AgentReach extraction."""
    if reason in {"antibot_or_challenge", "js_spa_shell", "github_structured", "forced_agent_reach"}:
        return rich_res
    # For thin direct pages, prefer AgentReach whenever it produced materially more content
    if len(rich_res.text) >= max(len(local_res.text), 120):
        return rich_res
    return local_res


async def extract_article_document(
    url: str,
    *,
    max_bytes: int = MAX_ARTICLE_BYTES,
    reader_mode: str | None = None,
) -> WebExtractResult:
    """Extract structured title, metadata, and clean text from a public web URL without APIs.

    Security invariants:
    - SSRF guard (``validate_public_http_url``) runs on initial URL and every redirect hop.
    - ``UnsafeURLError`` and size-limit ``ValueError`` are never swallowed or bypassed.
    - Direct PDF URLs are seamlessly delegated to ``extract_pdf_document``.
    - Blocked (403/429/5xx), Cloudflare/antibot, JS-SPA, GitHub structured, or thin HTML pages
      automatically escalate to ``AgentReach`` (Jina Reader -> Exa MCP -> ``curl_cffi``).
    """
    import tempfile
    from pathlib import Path

    current_url = await validate_public_http_url(url)
    mode = (reader_mode or get_web_reader_mode()).strip().lower()

    html = ""
    pdf_bytes: bytes | None = None
    direct_error: Exception | None = None

    try:
        async with httpx.AsyncClient(follow_redirects=False, timeout=30) as client:
            for _ in range(MAX_REDIRECTS + 1):
                async with client.stream("GET", current_url, headers=_DIRECT_HEADERS) as resp:
                    if resp.status_code in {301, 302, 303, 307, 308}:
                        location = resp.headers.get("location")
                        if not location:
                            resp.raise_for_status()
                        next_url = urljoin(str(resp.url), location)
                        current_url = await validate_public_http_url(next_url)
                        continue

                    resp.raise_for_status()
                    raw_ct = resp.headers.get("content-type", "")
                    _check_content_type(raw_ct)
                    is_pdf = _is_pdf_content_type(raw_ct)
                    effective_max = max(max_bytes, 50 * 1024 * 1024) if is_pdf else max_bytes
                    cl_hdr = resp.headers.get("content-length")
                    if cl_hdr:
                        try:
                            if int(cl_hdr) > effective_max:
                                raise ValueError(f"Article response exceeds {effective_max} bytes limit")
                        except ValueError as exc:
                            if "exceeds" in str(exc):
                                raise

                    buf = bytearray()
                    async for chunk in resp.aiter_bytes():
                        buf.extend(chunk)
                        if len(buf) > effective_max:
                            raise ValueError(f"Article response exceeds {effective_max} bytes limit")
                    raw_bytes = bytes(buf)
                    if is_pdf or raw_bytes[:1024].lstrip().startswith(b"%PDF-"):
                        pdf_bytes = raw_bytes
                    else:
                        encoding = resp.encoding or "utf-8"
                        html = raw_bytes.decode(encoding, errors="replace")
                    break
            else:
                raise ValueError(f"Too many redirects (>{MAX_REDIRECTS}) while fetching article")
    except (UnsafeURLError, ValueError):
        raise
    except (httpx.HTTPStatusError, httpx.RequestError) as exc:
        direct_error = exc
        log.info("article_direct_fetch_failed", url=current_url, error=str(exc)[:200])

    if pdf_bytes is not None:
        from app.pipelines.pdf import extract_pdf_document

        with tempfile.NamedTemporaryFile(prefix="chronicum_url_pdf_", suffix=".pdf", delete=False) as tf:
            tmp_pdf = tf.name
            tf.write(pdf_bytes)
        try:
            res = await extract_pdf_document(tmp_pdf)
            return WebExtractResult(
                title=res.title or current_url,
                text=res.text,
                url=current_url,
                backend="pdf",
            )
        finally:
            Path(tmp_pdf).unlink(missing_ok=True)

    # Direct fetch failed (e.g. 403 Cloudflare, 429, 5xx, TLS block) -> escalate to AgentReach
    if direct_error is not None:
        if mode != "direct":
            rich_res = await read_web_with_agent_reach(
                current_url,
                max_bytes=max_bytes,
                validate_redirect_url=_validate_public_http_url_sync,
            )
            if rich_res is not None:
                rich_res.text = _enforce_text_byte_cap(rich_res.text, max_bytes)
                log.info(
                    "article_extracted_via_agent_reach",
                    url=current_url,
                    backend=rich_res.backend,
                    reason="direct_http_error",
                    chars=len(rich_res.text),
                )
                return rich_res
        raise direct_error

    local_res = await asyncio.to_thread(extract_html_locally, html, current_url)

    should_escalate = False
    reason = "sufficient"
    if mode == "agent_reach":
        should_escalate, reason = True, "forced_agent_reach"
    elif mode == "auto":
        if is_github_structured_url(current_url):
            should_escalate, reason = True, "github_structured"
        else:
            should_escalate, reason = needs_rich_web_reader(html, local_res)

    if should_escalate:
        rich_res = await read_web_with_agent_reach(
            current_url,
            max_bytes=max_bytes,
            validate_redirect_url=_validate_public_http_url_sync,
        )
        if rich_res is not None:
            rich_res.text = _enforce_text_byte_cap(rich_res.text, max_bytes)
            chosen = _pick_better_result(local_res, rich_res, reason)
            log.info(
                "article_extracted",
                url=current_url,
                backend=chosen.backend,
                reason=reason,
                chars=len(chosen.text),
            )
            return chosen

        if is_antibot_or_challenge(local_res.text, title=local_res.title) or is_antibot_or_challenge(html[:6000]):
            raise RuntimeError(
                "Не удалось извлечь текст страницы: сайт защищён антиботом/Cloudflare "
                "и резервный парсер AgentReach не вернул контент."
            )

    local_res.text = _enforce_text_byte_cap(local_res.text, max_bytes)
    log.info(
        "article_extracted",
        url=current_url,
        backend=local_res.backend,
        reason=reason,
        chars=len(local_res.text),
    )
    return local_res


async def extract_article(url: str, *, max_bytes: int = MAX_ARTICLE_BYTES) -> tuple[str, str]:
    doc = await extract_article_document(url, max_bytes=max_bytes)
    if doc.backend == "pdf":
        return doc.title, doc.text
    return doc.title, doc.format_for_card()

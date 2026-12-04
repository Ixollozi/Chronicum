"""No-API web page extraction backed by AgentReach (Jina Reader + Exa + GitHub) with local fallbacks.

Integrates ``agent-reach`` (https://github.com/Panniantong/agent-reach) into Chronicum's
web-article pipeline strictly in read-only, headless mode (no GUI browser popups, no login
prompts, no paid API keys required).

Extraction layers (used after SSRF validation in ``article.py``):
1. Specialized read-only AgentReach channels when applicable (e.g. GitHub repos/issues/PRs).
2. AgentReach ``WebChannel`` ordered backend ladder:
   - Jina Reader (``https://r.jina.ai/<url>``) — renders JS/SPA pages into clean Markdown + metadata.
   - Exa Free Hosted MCP (``https://mcp.exa.ai/mcp``, ``web_fetch_exa``) — automatic fallback when Jina
     is blocked or rate-limited.
3. ``curl_cffi`` Chrome TLS-impersonation HTTP fetch + local HTML extraction when hosted readers fail.
"""

from __future__ import annotations

import asyncio
import html as html_lib
import json
import os
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

import httpx
from bs4 import BeautifulSoup
from readability import Document

from app.logging_setup import get_logger

log = get_logger(__name__)

DEFAULT_WEB_READER_TIMEOUT = 25.0
MIN_DIRECT_TEXT_CHARS = 380

_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

_GITHUB_TARGET_RE = re.compile(
    r"^https?://(?:www\.)?github\.com/([\w.-]+)/([\w.-]+?)(?:\.git)?"
    r"(?:/(?:issues|pull)/(\d+))?/?(?:[?#].*)?$",
    re.IGNORECASE,
)

_ANTIBOT_MARKERS = (
    "just a moment...",
    "attention required! | cloudflare",
    "performing security verification",
    "checking your browser before accessing",
    "verify you are human",
    "enable javascript and cookies to continue",
    "please enable js and disable any ad blocker",
    "cdn-cgi/challenge-platform",
    "ddos-guard",
    "access denied",
    "pardon our interruption",
    "requiring captcha",
    "you've been blocked by network security",
)

_SPA_SHELL_RE = re.compile(
    r'<div\s+id=["\'](?:root|app|__next|__nuxt)["\']\s*>\s*</div>',
    re.IGNORECASE,
)

_NOSCRIPT_JS_RE = re.compile(
    r"<noscript[^>]*>.*?(?:enable\s+javascript|javascript\s+(?:is\s+)?required|requires?\s+javascript|включите\s+javascript)",
    re.IGNORECASE | re.DOTALL,
)

_WALL_TITLE_RE = re.compile(
    r"^(?:log\s*in|sign\s*in|just a moment\.{0,3}|attention required!?|access denied|"
    r"security verification|verify you are human|403 forbidden|404 not found|robot or human\??)"
    r"(?:\s*[-|·:].*)?$",
    re.IGNORECASE,
)


@dataclass
class WebExtractResult:
    """Normalized extraction output for a public web URL."""

    title: str
    text: str
    url: str
    backend: str
    author: str | None = None
    published_at: str | None = None
    description: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def format_for_card(self) -> str:
        """Render clean metadata header + body text for Chronicum card analysis."""
        header_lines: list[str] = []
        if self.url:
            header_lines.append(f"Источник: {self.url}")
        if self.author:
            header_lines.append(f"Автор: {self.author}")
        if self.published_at:
            header_lines.append(f"Опубликовано: {self.published_at}")

        stars = self.metadata.get("stargazers_count")
        if stars is not None:
            meta_bits = [f"★ {stars}"]
            if self.metadata.get("language"):
                meta_bits.append(str(self.metadata["language"]))
            if self.metadata.get("license"):
                meta_bits.append(str(self.metadata["license"]))
            header_lines.append("GitHub: " + " · ".join(meta_bits))
        topics = self.metadata.get("topics")
        if isinstance(topics, list) and topics:
            header_lines.append("Темы: " + ", ".join(str(t) for t in topics[:12]))
        if self.description and self.description.strip() not in (self.text or "")[:600]:
            header_lines.append(f"Описание: {self.description.strip()}")

        body = (self.text or "").strip()
        if not header_lines:
            return body
        if not body:
            return "\n".join(header_lines)
        return "\n".join(header_lines) + "\n\n" + body


def is_antibot_or_challenge(text: str, *, title: str = "") -> bool:
    """Return True if extracted text or title looks like a bot challenge / block page."""
    if title and _WALL_TITLE_RE.match(title.strip()):
        return True
    sample = (text or "")[:4096].casefold()
    if not sample.strip():
        return False
    hits = sum(1 for m in _ANTIBOT_MARKERS if m in sample)
    if hits >= 2:
        return True
    if hits == 1 and len(text.strip()) < 900:
        return True
    return False


def is_usable_web_text(text: str, *, title: str = "", min_chars: int = 80) -> bool:
    """Reject empty shells, challenge walls, and title-only stubs."""
    cleaned = (text or "").strip()
    if len(cleaned) < min_chars:
        return False
    if title and cleaned.casefold() == title.strip().casefold():
        return False
    if is_antibot_or_challenge(cleaned, title=title):
        return False
    return True


def is_github_structured_url(url: str) -> bool:
    """True for GitHub repo root, issue, or PR URLs supported by AgentReach GitHubChannel."""
    return bool(_GITHUB_TARGET_RE.match((url or "").strip()))


def _clean_text(text: str) -> str:
    """Normalize whitespace and strip Jina warning preambles if present."""
    if not text:
        return ""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    # Drop Jina's top warning/metadata noise lines when leaking into body
    cleaned: list[str] = []
    for ln in lines:
        stripped = ln.strip()
        if not cleaned and stripped.startswith(("Warning:", "URL Source:")):
            continue
        cleaned.append(ln.rstrip())
    out = "\n".join(cleaned)
    out = re.sub(r"\n{3,}", "\n\n", out)
    return strip_service_markdown(out.strip())


def extract_html_locally(html: str, url: str) -> WebExtractResult:
    """Parse HTML locally with metadata (OG/meta/JSON-LD) + readability + semantic fallback."""
    soup_full = BeautifulSoup(html, "lxml")

    def _meta(*names: str) -> str | None:
        for name in names:
            tag = soup_full.find("meta", attrs={"property": name}) or soup_full.find(
                "meta", attrs={"name": name}
            )
            if tag and tag.get("content"):
                val = html_lib.unescape(str(tag["content"])).strip()
                if val:
                    return val
        return None

    og_title = _meta("og:title", "twitter:title")
    author = _meta("author", "article:author", "twitter:creator")
    published = _meta("article:published_time", "og:published_time", "date", "pubdate", "publish-date")
    description = _meta("og:description", "description", "twitter:description")

    # Best-effort JSON-LD extraction for title/author/published_at
    for script in soup_full.find_all("script", attrs={"type": "application/ld+json"}):
        raw_json = (script.string or script.get_text() or "").strip()
        if not raw_json or len(raw_json) > 200_000:
            continue
        try:
            payload = json.loads(raw_json)
        except Exception:
            continue
        nodes = payload if isinstance(payload, list) else [payload]
        for node in nodes:
            if not isinstance(node, dict):
                continue
            if not author:
                a = node.get("author")
                if isinstance(a, dict) and a.get("name"):
                    author = str(a["name"]).strip()
                elif isinstance(a, list) and a and isinstance(a[0], dict) and a[0].get("name"):
                    author = str(a[0]["name"]).strip()
                elif isinstance(a, str) and a.strip():
                    author = a.strip()
            if not published and isinstance(node.get("datePublished"), str):
                published = node["datePublished"].strip()
            if not description and isinstance(node.get("description"), str):
                description = node["description"].strip()

    doc_title = ""
    readability_text = ""
    try:
        doc = Document(html)
        doc_title = html_lib.unescape((doc.title() or "").strip())
        content_html = doc.summary()
        readability_text = BeautifulSoup(content_html, "lxml").get_text("\n", strip=True)
    except Exception:
        pass

    # If readability stripped too aggressively, try <article>/<main> text directly
    fallback_text = ""
    if len(readability_text) < MIN_DIRECT_TEXT_CHARS:
        container = soup_full.find("article") or soup_full.find("main") or soup_full.body
        if container is not None:
            container_copy = BeautifulSoup(str(container), "lxml")
            for noisy in container_copy(["script", "style", "noscript", "svg", "nav", "footer", "header"]):
                noisy.decompose()
            fallback_text = container_copy.get_text("\n", strip=True)

    best_text = readability_text if len(readability_text) >= len(fallback_text) * 0.65 else fallback_text
    best_text = _clean_text(best_text)

    page_title = ""
    if soup_full.title and soup_full.title.string:
        page_title = html_lib.unescape(soup_full.title.string.strip())
    title = og_title or (doc_title if doc_title and doc_title != "[no-title]" else "") or page_title or url

    return WebExtractResult(
        title=title,
        text=best_text,
        url=url,
        backend="direct_html",
        author=author,
        published_at=published,
        description=description,
    )


def needs_rich_web_reader(html: str, local_res: WebExtractResult) -> tuple[bool, str]:
    """Decide whether local HTML extraction looks incomplete and should upgrade via AgentReach."""
    text = (local_res.text or "").strip()
    if is_antibot_or_challenge(text, title=local_res.title) or is_antibot_or_challenge(html[:6000]):
        return True, "antibot_or_challenge"
    if len(text) < MIN_DIRECT_TEXT_CHARS:
        if _SPA_SHELL_RE.search(html) or _NOSCRIPT_JS_RE.search(html):
            return True, "js_spa_shell"
        return True, "thin_direct_text"
    if _SPA_SHELL_RE.search(html) and len(text) < 900:
        return True, "sparse_spa_page"
    return False, "sufficient"


def _agent_reach_item_to_result(item: dict[str, Any], *, url: str, backend: str) -> WebExtractResult:
    raw = item.get("raw") if isinstance(item.get("raw"), dict) else {}
    title = str(item.get("title") or "").strip() or url
    text = _clean_text(str(item.get("text") or ""))
    author = str(item.get("author") or "").strip() or None
    published_at = str(item.get("published_at") or "").strip() or None
    description = str(raw.get("description") or "").strip() or None
    return WebExtractResult(
        title=title,
        text=text,
        url=str(item.get("url") or url).strip() or url,
        backend=backend,
        author=author,
        published_at=published_at,
        description=description,
        metadata=raw,
    )


def _read_with_agent_reach_sync(url: str, *, timeout: float = DEFAULT_WEB_READER_TIMEOUT) -> WebExtractResult | None:
    """Invoke AgentReach read-only channels (GitHubChannel / WebChannel: Jina -> Exa)."""
    try:
        from agent_reach.channels.web import WebChannel
        from agent_reach.runtime.dispatch import run_action
    except ImportError:
        log.debug("agent_reach_not_installed")
        return None

    # 1. Structured read-only GitHub channel (repo README / issue / PR) — no browser, no API key required
    if is_github_structured_url(url):
        try:
            from agent_reach.channels.github import GitHubChannel

            gh_out = run_action(GitHubChannel(), "read", {"target": url}, timeout=min(timeout, 20.0))
            if gh_out.get("ok") and gh_out.get("items"):
                res = _agent_reach_item_to_result(
                    gh_out["items"][0],
                    url=url,
                    backend=f"agent_reach:github/{gh_out.get('backend') or 'api'}",
                )
                if is_usable_web_text(res.text, title=res.title, min_chars=40):
                    return res
        except Exception as exc:
            log.warning("agent_reach_github_failed", url=url, error=str(exc)[:200])

    # 2. Universal WebChannel (ordered backends: Jina Reader -> Exa free hosted MCP)
    try:
        out = run_action(WebChannel(), "read", {"target": url}, timeout=timeout)
        if out.get("ok") and out.get("items"):
            backend_name = out.get("backend") or "web"
            res = _agent_reach_item_to_result(
                out["items"][0],
                url=url,
                backend=f"agent_reach:web/{backend_name}",
            )
            if is_usable_web_text(res.text, title=res.title, min_chars=60):
                return res
            log.info(
                "agent_reach_web_unusable",
                url=url,
                backend=backend_name,
                chars=len(res.text),
            )
        else:
            err = out.get("error") or {}
            log.info(
                "agent_reach_web_failed",
                url=url,
                code=err.get("code"),
                message=str(err.get("message") or "")[:200],
            )
    except Exception as exc:
        log.warning("agent_reach_web_exception", url=url, error=str(exc)[:200])

    return None


async def _read_with_jina_http_fallback(url: str, *, timeout: float = DEFAULT_WEB_READER_TIMEOUT) -> WebExtractResult | None:
    """Direct Jina Reader HTTP fallback when ``agent_reach`` package is not installed."""
    jina_url = f"https://r.jina.ai/{url}"
    headers = {"User-Agent": _BROWSER_UA, "Accept": "text/plain"}
    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=timeout) as client:
            resp = await client.get(jina_url, headers=headers)
            resp.raise_for_status()
            body = resp.text
    except Exception as exc:
        log.info("jina_http_fallback_failed", url=url, error=str(exc)[:200])
        return None

    if is_antibot_or_challenge(body):
        return None

    title_m = re.search(r"^Title:\s*(.*)$", body, re.M)
    pub_m = re.search(r"^Published Time:\s*(.*)$", body, re.M)
    content = body.split("Markdown Content:", 1)[1] if "Markdown Content:" in body else body
    res = WebExtractResult(
        title=(title_m.group(1).strip() if title_m else "") or url,
        text=_clean_text(content),
        url=url,
        backend="jina_http",
        published_at=(pub_m.group(1).strip() if pub_m else None) or None,
    )
    if is_usable_web_text(res.text, title=res.title, min_chars=60):
        return res
    return None


def _fetch_with_curl_cffi_sync(
    url: str,
    *,
    timeout: float = 20.0,
    max_bytes: int = 5 * 1024 * 1024,
    validate_redirect_url: Any = None,
    max_redirects: int = 5,
    proxy: str | None = None,
) -> WebExtractResult | None:
    """Browser TLS-fingerprint fetch via curl_cffi for sites that reject Python httpx/Jina."""
    try:
        from curl_cffi import requests as cffi_requests
    except ImportError:
        return None

    from urllib.parse import urljoin

    from app.config import resolve_media_proxy_url
    from app.net_safety import UnsafeURLError, validate_public_http_url_sync

    proxy_url = resolve_media_proxy_url() if proxy is None else proxy.strip()
    if validate_redirect_url is None:
        validate_redirect_url = validate_public_http_url_sync
    current = url
    try:
        current = validate_redirect_url(url)
    except UnsafeURLError as exc:
        log.warning("curl_cffi_ssrf_blocked", error=str(exc)[:200])
        return None
    try:
        for _ in range(max_redirects + 1):
            resp = cffi_requests.get(
                current,
                impersonate="chrome",
                timeout=timeout,
                allow_redirects=False,
                headers={
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
                },
                **({"proxy": proxy_url} if proxy_url else {}),
            )
            if resp.status_code in {301, 302, 303, 307, 308}:
                loc = resp.headers.get("location")
                if not loc:
                    return None
                current = validate_redirect_url(urljoin(current, loc))
                continue

            if resp.status_code >= 400:
                return None
            raw = resp.content[: max_bytes + 1]
            if len(raw) > max_bytes:
                return None
            html = raw.decode(resp.encoding or "utf-8", errors="replace")
            res = extract_html_locally(html, current)
            res.backend = "curl_cffi"
            if is_usable_web_text(res.text, title=res.title, min_chars=80):
                return res
            return None
    except Exception as exc:
        log.info("curl_cffi_fallback_failed", url=current, error=str(exc)[:200])
    return None


async def read_web_with_agent_reach(
    url: str,
    *,
    timeout: float = DEFAULT_WEB_READER_TIMEOUT,
    allow_curl_cffi: bool = True,
    max_bytes: int = 5 * 1024 * 1024,
    validate_redirect_url: Any = None,
) -> WebExtractResult | None:
    """Extract clean article content for a validated public URL without any API key.

    Order:
    1. AgentReach (GitHubChannel for GitHub repos/issues/PRs; WebChannel Jina -> Exa).
    2. Direct Jina Reader HTTP fallback (only if ``agent_reach`` package is absent).
    3. ``curl_cffi`` Chrome-impersonated HTML fetch (if hosted readers failed).
    """
    ar_res = await asyncio.to_thread(_read_with_agent_reach_sync, url, timeout=timeout)
    if ar_res is not None:
        return ar_res

    # Only try direct Jina HTTP if agent_reach wasn't installed (avoid double-hitting Jina)
    try:
        import agent_reach  # noqa: F401
        agent_reach_installed = True
    except ImportError:
        agent_reach_installed = False

    if not agent_reach_installed:
        jina_res = await _read_with_jina_http_fallback(url, timeout=timeout)
        if jina_res is not None:
            return jina_res

    if allow_curl_cffi:
        cffi_res = await asyncio.to_thread(
            _fetch_with_curl_cffi_sync,
            url,
            timeout=min(timeout, 20.0),
            max_bytes=max_bytes,
            validate_redirect_url=validate_redirect_url,
        )
        if cffi_res is not None:
            return cffi_res

    return None


def get_web_reader_mode() -> str:
    """Return WEB_READER_MODE env setting: 'auto' (default), 'agent_reach', or 'direct'."""
    mode = (os.environ.get("WEB_READER_MODE") or "auto").strip().lower()
    if mode in {"auto", "agent_reach", "direct"}:
        return mode
    return "auto"


def is_same_public_host(url_a: str, url_b: str) -> bool:
    return (urlparse(url_a).hostname or "").lower() == (urlparse(url_b).hostname or "").lower()


# --------------------------------------------------------------------------------------
# Service-link filtering: page chrome (assets, login, menus, trackers) is not archive content
# and must never reach `verify_links` (one HTTP check per link).
# --------------------------------------------------------------------------------------

_ASSET_EXT_ALWAYS = frozenset(
    {"css", "js", "mjs", "map", "woff", "woff2", "ttf", "otf", "eot", "ico", "webmanifest", "cur"}
)
_IMAGE_EXT = frozenset({"png", "jpg", "jpeg", "gif", "webp", "avif", "svg", "bmp", "apng"})
_ASSET_HOST_PREFIXES = ("assets.", "static.", "cdn.", "img.", "images.", "avatars.", "camo.", "fonts.")
_ASSET_HOST_SUFFIXES = (
    "githubassets.com",
    "gstatic.com",
    "fonts.googleapis.com",
    "fontawesome.com",
    "cloudfront.net",
    "shields.io",
    "badgen.net",
    "img.shields.io",
)
_ASSET_GITHUB_USERCONTENT = (
    "avatars.githubusercontent.com",
    "camo.githubusercontent.com",
    "user-images.githubusercontent.com",
    "private-user-images.githubusercontent.com",
    "opengraph.githubassets.com",
    "repository-images.githubusercontent.com",
)
_TRACKER_HOST_SUFFIXES = (
    "google-analytics.com",
    "googletagmanager.com",
    "doubleclick.net",
    "googlesyndication.com",
    "facebook.net",
    "connect.facebook.net",
    "mc.yandex.ru",
    "mc.yandex.com",
    "metrika.yandex.ru",
    "hotjar.com",
    "segment.io",
    "bat.bing.com",
    "clarity.ms",
    "mixpanel.com",
    "amplitude.com",
    "collector.github.com",
    "api.github.com",
    "githubstatus.com",
    "resources.github.com",
    "partner.github.com",
    "education.github.com",
    "skills.github.com",
    "support.github.com",
    "help.github.com",
    "learn.github.com",
    "githubuniverse.com",
    "github.community",
)
_AUTH_FIRST_SEGMENTS = frozenset(
    {"login", "signin", "sign-in", "signup", "sign-up", "register", "logout", "sessions", "session", "oauth", "password_reset"}
)
_AUTH_QUERY_KEYS = frozenset({"return_to", "return_url", "returnurl", "redirect_uri", "redirect_url", "ref_cta"})
_GITHUB_RESERVED_ROOT = frozenset(
    {
        "login", "signup", "join", "sessions", "session", "logout", "password_reset", "features", "enterprise",
        "pricing", "solutions", "resources", "platform", "customer-stories", "readme", "about", "contact",
        "site", "security", "marketplace", "explore", "topics", "collections", "trending", "notifications",
        "settings", "codespaces", "copilot", "premium-support", "team", "why-github", "open-source", "new",
        "issues", "pulls", "search", "mobile", "stars", "watching", "account", "organizations", "users",
        "git-guides", "education", "about-us", "trust-center", "partners", "skills", "credentials", "en",
        "site-policy", "privacy-policies",
    }
)
_GITHUB_REPO_CHROME_TAIL = frozenset(
    {
        "stargazers", "watchers", "forks", "network", "network/members", "activity", "pulse", "graphs",
        "actions", "projects", "wiki", "security", "settings", "branches", "tags", "labels", "milestones",
        "issues", "pulls", "discussions", "commits", "releases", "contributors", "community", "codespaces",
        "fork", "compare", "issues/new", "issues/new/choose", "pulls/new", "search", "custom-properties",
    }
)
_SKIP_FRAGMENTS = frozenset({"start-of-content", "content", "main", "main-content", "skip-to-content", "skip"})
_MD_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)")
_MD_LINK_RE = re.compile(r"(?<!\!)\[([^\]]*)\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)")


def _host_matches(host: str, suffixes: tuple[str, ...]) -> bool:
    return any(host == s or host.endswith("." + s) for s in suffixes)


def is_service_url(url: str) -> bool:
    """True for page chrome: static assets, login/signup flows, site menus, trackers.

    Deliberately conservative for generic hosts (only unambiguous patterns); the stricter
    menu rules apply to github.com, whose pages are the main source of such noise.
    """
    raw = (url or "").strip()
    if not raw:
        return True
    try:
        p = urlparse(raw)
    except ValueError:
        return True
    scheme = (p.scheme or "").lower()
    if scheme in {"javascript", "data", "blob", "about"}:
        return True
    if scheme not in {"http", "https"}:
        return False
    host = (p.hostname or "").lower().removeprefix("www.")
    path = p.path or "/"
    path_l = path.lower()
    segs = [s for s in path_l.split("/") if s]
    last = segs[-1] if segs else ""
    ext = last.rsplit(".", 1)[-1] if "." in last else ""

    if ext in _ASSET_EXT_ALWAYS:
        return True
    is_asset_host = (
        host in _ASSET_GITHUB_USERCONTENT
        or host.startswith(_ASSET_HOST_PREFIXES)
        or _host_matches(host, _ASSET_HOST_SUFFIXES)
    )
    if host in _ASSET_GITHUB_USERCONTENT or host == "githubusercontent.com":
        return True
    if ext in _IMAGE_EXT and (is_asset_host or "assets" in segs or "static" in segs):
        return True
    if is_asset_host and host.endswith("githubassets.com"):
        return True
    if _host_matches(host, _TRACKER_HOST_SUFFIXES):
        return True

    query_keys = {k.split("=", 1)[0].lower() for k in (p.query or "").split("&") if k}
    if query_keys & _AUTH_QUERY_KEYS:
        return True
    if segs and segs[0] in _AUTH_FIRST_SEGMENTS:
        return True
    if segs and segs[0].startswith("_"):
        return True

    if (p.fragment or "").lower() in _SKIP_FRAGMENTS:
        return True

    if host == "docs.github.com" and (not segs or segs == ["en"] or segs[0] == "site-policy"):
        return True
    if host == "github.blog" and len(segs) <= 1:
        return True
    if host == "github.com":
        if not segs:
            return True
        if segs[0] in _GITHUB_RESERVED_ROOT:
            return True
        if len(segs) >= 3:
            tail = "/".join(segs[2:])
            if tail in _GITHUB_REPO_CHROME_TAIL:
                return True
    return False


def filter_service_links(links: list[Any] | None) -> list[Any]:
    """Drop service/chrome links before online verification; keeps article links untouched.

    Accepts the loose shapes used across the pipeline (``{"url": ...}``, ``{"href": ...}``, bare strings).
    """
    from app.services.resources import is_footer_noise_url, strip_url_tracking

    kept: list[Any] = []
    for item in links or []:
        if isinstance(item, dict):
            url = str(item.get("url") or item.get("href") or "")
        elif isinstance(item, str):
            url = item
        else:
            continue
        if not url.strip():
            continue
        clean = strip_url_tracking(url.strip())
        if is_service_url(clean) or is_footer_noise_url(clean):
            continue
        if clean != url.strip():
            if isinstance(item, dict):
                key = "url" if item.get("url") else "href"
                item = {**item, key: clean}
            else:
                item = clean
        kept.append(item)
    return kept


def strip_service_markdown(text: str) -> str:
    """Remove markdown images/links that point to service URLs, keeping readable anchor text."""
    if not text or "](" not in text:
        return text

    def _img(m: re.Match[str]) -> str:
        return (m.group(1) or "").strip() if is_service_url(m.group(2)) else m.group(0)

    def _link(m: re.Match[str]) -> str:
        return (m.group(1) or "") if is_service_url(m.group(2)) else m.group(0)

    out = _MD_IMAGE_RE.sub(_img, text)
    out = _MD_LINK_RE.sub(_link, out)
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out
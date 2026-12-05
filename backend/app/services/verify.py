"""Online verification of card links (GitHub API / HEAD) with cache.

Offline or timeout degrades to verified=unknown — never blocks processing.

When plain httpx is blocked (Cloudflare/WAF 403/401/429/464, bot wall titles),
escalate once via ``web_reader`` / AgentReach (Jina → Exa → curl_cffi) to recover
the real page title — the same ladder used by ``article.extract_article``.
"""

from __future__ import annotations

import re
import time
from html import unescape
from urllib.parse import urlparse

import httpx

from app.net_safety import UnsafeURLError, guarded_async_client_kwargs

_CACHE: dict[str, tuple[float, dict]] = {}
_TTL = 24 * 3600


_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title\s*>", re.IGNORECASE | re.DOTALL)
_MAX_HTML_BYTES = 64 * 1024
_MAX_TITLE_CHARS = 200
# Statuses where the origin is likely reachable via hosted readers / TLS impersonation.
_ESCALATE_HTTP_STATUSES = frozenset({401, 403, 407, 429, 464, 503, 520, 521, 522, 523, 524})
_WEB_READER_VERIFY_TIMEOUT = 12.0

# Soft-404: the server answers 200 but the page itself says "not found".
_SOFT_404_RE = re.compile(
    r"^\s*(?:oops!?\s*)?(?:error\s*)?404\b|"
    r"^\s*(?:oops!?\s*)?(?:page\s+)?not\s+found\b|"
    r"^\s*(?:ошибка\s*404|страница\s+не\s+найдена|404\s+страница)",
    re.IGNORECASE,
)
# Bot walls / interstitials: the title says nothing about the real page.
_BLOCKED_TITLE_RE = re.compile(
    r"just\s+a\s+moment|attention\s+required|access\s+denied|are\s+you\s+a\s+robot|"
    r"verify\s+you\s+are\s+human|captcha|log\s*in|sign\s*in|вход\b|forbidden",
    re.IGNORECASE,
)
_TITLE_TOKEN_RE = re.compile(r"[0-9a-zа-яё]{3,}")
_TITLE_NOISE = {
    "the", "and", "for", "with", "from", "github", "youtube", "http", "https", "www", "com",
    "page", "home", "official", "site", "website", "blog", "docs", "что", "как", "для", "это",
}


def extract_html_title(html: str) -> str | None:
    """First `<title>` of an HTML fragment: unescaped, whitespace-collapsed, length-capped."""
    m = _TITLE_RE.search(html or "")
    if not m:
        return None
    title = re.sub(r"\s+", " ", unescape(m.group(1))).strip()
    return title[:_MAX_TITLE_CHARS] or None


def classify_page_title(title: str | None) -> str:
    """`ok` | `soft_404` | `blocked` | `none` for a fetched page title."""
    if not title:
        return "none"
    if _BLOCKED_TITLE_RE.search(title):
        return "blocked"
    if _SOFT_404_RE.search(title):
        return "soft_404"
    return "ok"


def _title_tokens(s: str) -> set[str]:
    return {t for t in _TITLE_TOKEN_RE.findall((s or "").lower()) if t not in _TITLE_NOISE}


def title_match(expected: str | None, page_title: str | None, *, url: str = "") -> str:
    """Does the fetched `<title>` plausibly belong to the link the card claims?

    `yes` — shared meaningful token (or compact containment); `no` — both sides have
    meaningful tokens and nothing overlaps; `unknown` — nothing to compare (empty/generic
    label, label that is just the URL, blocked page). Never raises.
    """
    if not expected or not page_title:
        return "unknown"
    exp = expected.strip()
    if not exp or exp.lower().startswith(("http://", "https://")) or exp == url:
        return "unknown"
    if classify_page_title(page_title) == "blocked":
        return "unknown"
    exp_tokens, page_tokens = _title_tokens(exp), _title_tokens(page_title)
    if not exp_tokens or not page_tokens:
        return "unknown"
    if exp_tokens & page_tokens:
        return "yes"
    ce, cp = _compact(exp), _compact(page_title)
    if ce and cp and (ce in cp or cp in ce):
        return "yes"
    # Prefix overlap handles inflection / suffix noise (bragjs vs brag, cursor vs cursors).
    for a in exp_tokens:
        for b in page_tokens:
            if len(a) >= 4 and len(b) >= 4 and (a.startswith(b) or b.startswith(a)):
                return "yes"
    return "no"


async def _read_html_title(client: httpx.AsyncClient, url: str) -> tuple[int, str | None]:
    """GET with streaming; reads at most 64 KB of HTML. Returns (status, page title or None)."""
    async with client.stream("GET", url, headers={"User-Agent": "chronicum-verify", "Accept": "text/html,*/*;q=0.5"}) as r:
        status = r.status_code
        ctype = (r.headers.get("content-type") or "").lower()
        if status >= 400 or ("html" not in ctype and ctype):
            return status, None
        buf = bytearray()
        async for chunk in r.aiter_bytes():
            buf.extend(chunk)
            if len(buf) >= _MAX_HTML_BYTES or b"</title" in bytes(buf).lower():
                break
        html = bytes(buf[:_MAX_HTML_BYTES]).decode(r.encoding or "utf-8", errors="replace")
        return status, extract_html_title(html)


def _needs_web_reader_escalate(result: dict) -> bool:
    """True when plain httpx failed in a way AgentReach/curl_cffi often recovers."""
    status = result.get("http_status")
    title_status = result.get("title_status") or "none"
    page_title = result.get("page_title")
    if title_status == "blocked":
        return True
    if isinstance(status, int) and status in _ESCALATE_HTTP_STATUSES:
        return True
    # Transport / timeout / empty body with no usable title
    if result.get("verified") == "unknown" and not page_title:
        if status is None or (isinstance(status, int) and status >= 400):
            return True
    return False


async def _verify_via_web_reader(url: str, *, timeout: float = _WEB_READER_VERIFY_TIMEOUT) -> dict | None:
    """Recover page title via web_reader ladder; None when readers also fail."""
    try:
        from app.net_safety import validate_public_http_url_sync
        from app.pipelines.web_reader import read_web_with_agent_reach
    except Exception:
        return None

    try:
        res = await read_web_with_agent_reach(
            url,
            timeout=min(max(timeout, 4.0), _WEB_READER_VERIFY_TIMEOUT),
            max_bytes=512 * 1024,
            validate_redirect_url=validate_public_http_url_sync,
        )
    except Exception:
        return None
    if res is None:
        return None

    title = (res.title or "").strip()
    if not title or title.casefold() == url.casefold() or title.lower().startswith(("http://", "https://")):
        # Prefer a heading-like first line from body when title fell back to the URL.
        for line in (res.text or "").splitlines():
            candidate = line.strip().lstrip("#").strip()
            if 12 <= len(candidate) <= _MAX_TITLE_CHARS and not candidate.lower().startswith(("источник:", "автор:", "http")):
                title = candidate
                break
        else:
            return None

    title = title[:_MAX_TITLE_CHARS]
    title_status = classify_page_title(title)
    if title_status == "soft_404":
        verified = "no"
    elif title_status == "blocked":
        verified = "unknown"
    else:
        verified = "yes"
    return {
        "verified": verified,
        "http_status": 200 if verified == "yes" else None,
        "page_title": title,
        "title_status": title_status,
        "reader_backend": res.backend,
    }


async def _follow_redirect(url: str, *, timeout: float = 5.0) -> str | None:
    """Final URL after redirects (no body read); None when the hop fails."""
    try:
        async with httpx.AsyncClient(**guarded_async_client_kwargs(timeout=timeout, follow_redirects=True)) as client:
            async with client.stream("GET", url, headers={"User-Agent": "chronicum-verify"}) as r:
                return str(r.url)
    except Exception:
        return None


async def verify_url(url: str, *, timeout: float = 5.0, allow_web_reader: bool = True) -> dict:
    """Check a link and read its title.

    Result keys: `verified` (yes/no/unknown), `http_status`, `page_title` (GitHub repo
    API name/description or the page's `<title>`), `title_status` (ok/soft_404/blocked/none).
    A 200 page whose title says "404 / not found" is reported `verified="no"`.
    When plain HTTP is WAF-blocked, optionally escalates to ``web_reader`` / AgentReach.
    """
    from app.services.resources import REDIRECT_WRAPPER_HOSTS, strip_url_tracking

    now = time.time()
    hit = _CACHE.get(url)
    if hit and now - hit[0] < _TTL:
        return dict(hit[1])
    result: dict = {"verified": "unknown", "http_status": None, "page_title": None, "title_status": "none"}
    unsafe = False
    try:
        p = urlparse(url)
        host = (p.netloc or "").lower().removeprefix("www.")
        if host in REDIRECT_WRAPPER_HOSTS:
            # tglink.io/<id> and similar: the archive should keep the real target, not the tracker hop
            final = await _follow_redirect(url, timeout=timeout)
            final_host = (urlparse(final).netloc or "").lower().removeprefix("www.") if final else ""
            if final and final_host and final_host not in REDIRECT_WRAPPER_HOSTS:
                inner = await verify_url(
                    strip_url_tracking(final),
                    timeout=timeout,
                    allow_web_reader=allow_web_reader,
                )
                result = {**inner, "final_url": strip_url_tracking(final)}
                _CACHE[url] = (now, result)
                return dict(result)
        async with httpx.AsyncClient(**guarded_async_client_kwargs(timeout=timeout, follow_redirects=True)) as client:
            parts = [x for x in p.path.split("/") if x]
            if host == "github.com" and len(parts) >= 2:
                r = await client.get(
                    f"https://api.github.com/repos/{parts[0]}/{parts[1]}",
                    headers={"Accept": "application/vnd.github+json", "User-Agent": "chronicum-verify"},
                )
                if r.status_code in {403, 429}:
                    # API rate limit: the HTML repo page still answers 404 for truncated slugs
                    page_status, _ = await _read_html_title(client, f"https://github.com/{parts[0]}/{parts[1]}")
                    if page_status == 404:
                        r = httpx.Response(404)
                page_title = None
                if r.status_code == 200:
                    try:
                        data = r.json() or {}
                        full = str(data.get("full_name") or "").strip()
                        desc = str(data.get("description") or "").strip()
                        page_title = (f"{full}: {desc}" if full and desc else full or None)
                        page_title = page_title[:_MAX_TITLE_CHARS] if page_title else None
                    except Exception:
                        page_title = None
                result = {
                    "verified": "yes" if r.status_code == 200 else ("no" if r.status_code == 404 else "unknown"),
                    "http_status": r.status_code,
                    "page_title": page_title,
                    "title_status": classify_page_title(page_title),
                }
            else:
                status, page_title = await _read_html_title(client, url)
                title_status = classify_page_title(page_title)
                if status < 400:
                    verified = "no" if title_status == "soft_404" else "yes"
                else:
                    verified = "no" if status == 404 else "unknown"
                result = {
                    "verified": verified,
                    "http_status": status,
                    "page_title": page_title,
                    "title_status": title_status,
                }
    except UnsafeURLError:
        # Private / loopback / metadata targets are never fetched and are not valid public links.
        unsafe = True
        result = {"verified": "no", "http_status": None, "page_title": None, "title_status": "none"}
    except Exception:
        result = {"verified": "unknown", "http_status": None, "page_title": None, "title_status": "none"}

    if allow_web_reader and not unsafe and _needs_web_reader_escalate(result):
        rich = await _verify_via_web_reader(url, timeout=max(timeout, _WEB_READER_VERIFY_TIMEOUT))
        if rich is not None:
            result = rich

    _CACHE[url] = (now, result)
    return dict(result)


async def verify_links(links: list[dict], *, concurrency: int = 6) -> list[dict]:
    """Verify each link; adds `page_title`, `title_status` and `title_match` (vs the card's link title)."""
    import asyncio

    from app.services.resources import is_footer_noise_url, link_key, strip_url_tracking

    items: list[dict] = []
    for li in links or []:
        url = strip_url_tracking(str(li.get("url") or "").strip())
        if not url or is_footer_noise_url(url):
            continue
        items.append({**li, "url": url})
    if not items:
        return []
    sem = asyncio.Semaphore(max(1, concurrency))

    async def _one(li: dict) -> dict:
        async with sem:
            url = str(li.get("url") or "")
            res = dict(await verify_url(url))
            final_url = res.pop("final_url", None)
            if final_url:
                url = final_url
            card_title = str(li.get("title") or "").strip()
            page_title = res.get("page_title")
            tm = title_match(card_title, page_title, url=url)
            # Prefer a human title from the live page when the card left title blank.
            if (
                not card_title
                and isinstance(page_title, str)
                and page_title.strip()
                and (res.get("title_status") or "") == "ok"
            ):
                card_title = page_title.strip()[:_MAX_TITLE_CHARS]
            out = {**li, **res, "url": url, "title_match": tm}
            if card_title:
                out["title"] = card_title
            return out

    checked = list(await asyncio.gather(*(_one(li) for li in items)))
    seen: set[str] = set()
    out: list[dict] = []
    for li in checked:
        key = link_key(str(li.get("url") or "")) or str(li.get("url") or "")
        if key in seen:
            continue
        seen.add(key)
        out.append(li)
    return out


_REPO_CACHE: dict[str, tuple[float, dict | None]] = {}


def _compact(s: str) -> str:
    import re

    return re.sub(r"[^a-z0-9]+", "", (s or "").lower())


def pick_repo_match(product: str, items: list[dict]) -> dict | None:
    """Pick a GitHub search result that plausibly IS the named product.

    Exact / near-exact repo name only. Substring+stars (brag-awesome) is rejected —
    empty link beats a wrong popular repo.
    """
    target = _compact(product)
    if len(target) < 3:
        return None
    best: tuple[int, int, dict] | None = None
    for it in items or []:
        full = str(it.get("full_name") or "")
        if "/" not in full:
            continue
        owner, repo = full.split("/", 1)
        rc = _compact(repo)
        if not rc:
            continue
        # Product name == repo OWNER means we searched a vendor, not a product:
        # only a repo literally named after it counts (NVIDIA/nvidia-docker ✗).
        if _compact(owner) == target and rc != target:
            continue
        if rc == target:
            score = 3
        elif rc.startswith(target) and len(rc) <= len(target) + 2:
            # near-exact suffix noise only (bragjs), not brag-awesome
            score = 2
        elif target.startswith(rc) and len(rc) >= len(target) - 1 and len(rc) >= 4:
            score = 2
        else:
            continue
        stars = int(it.get("stargazers_count") or 0)
        cand = (score, stars, it)
        if best is None or cand[:2] > best[:2]:
            best = cand
    # Require exact (3) for short names; near-exact OK for longer products
    if best is None:
        return None
    if len(target) <= 5 and best[0] < 3:
        return None
    return best[2]


_GENERIC_TOOL_WORDS = {
    "github", "google", "youtube", "video", "audio", "code", "text",
    "logo", "design", "skill", "skills", "agent", "chat", "app", "web",
    "api", "bot", "ai",
}


def repo_candidate_names(tools: list, title: str = "", raw_text: str = "") -> list[str]:
    """Order product names for repo resolution: title/speech first, then tools.

    OCR chrome tools are already filtered before this runs; still prefer names
    that appear in the title or spoken evidence.
    """
    import re

    from app.services.grounding import extract_entities, spoken_blob

    title_l = (title or "").lower()
    spoken = spoken_blob(raw_text or "")
    seeds: list[str] = []
    # Title tokens / entities (e.g. «Навык Brag: …»)
    for ent in extract_entities(title or ""):
        seeds.append(ent)
    for m in re.finditer(r"\b([A-Z][A-Za-z0-9.+-]{2,})\b", title or ""):
        seeds.append(m.group(1))
    for ent in extract_entities(spoken[:4000]):
        seeds.append(ent)
    seeds.extend(tools or [])

    cands: list[tuple[int, int, str]] = []
    for t in seeds:
        name = (t or "").strip()
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9.+-]{3,}", name):
            continue
        if name.lower() in _GENERIC_TOOL_WORDS:
            continue
        rank = 0
        if name.lower() in title_l:
            rank -= 10
        if name.lower() in spoken:
            rank -= 6
        if re.search(r"[a-z][A-Z]", name):
            rank -= 5
        cands.append((rank, -len(name), name))
    cands.sort()
    seen: list[str] = []
    for _, _, name in cands:
        if name not in seen:
            seen.append(name)
    return seen[:5]


async def resolve_github_repo(product: str, *, timeout: float = 6.0) -> dict | None:
    """Live-resolve a named product to its GitHub repo (replaces local lists).

    Returns a verified link dict or None. Cached 24h; offline → None.
    Weak / substring matches are rejected (empty beats wrong popular repo).
    """
    key = _compact(product)
    now = time.time()
    hit = _REPO_CACHE.get(key)
    if hit and now - hit[0] < _TTL:
        return dict(hit[1]) if hit[1] else None
    result: dict | None = None
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            r = await client.get(
                "https://api.github.com/search/repositories",
                params={"q": f"{product} in:name", "per_page": 5},
                headers={"Accept": "application/vnd.github+json", "User-Agent": "chronicum-resolve"},
            )
            if r.status_code == 200:
                match = pick_repo_match(product, (r.json() or {}).get("items") or [])
                if match:
                    full = str(match.get("full_name"))
                    result = {
                        "url": f"https://github.com/{full}",
                        "title": full,
                        "source": "web-resolve",
                        "verified": "yes",
                        "http_status": 200,
                    }
    except Exception:
        result = None
    _REPO_CACHE[key] = (now, result)
    return dict(result) if result else None


async def resolve_repo_from_candidates(
    candidates: list[str],
    *,
    evidence_text: str = "",
    timeout: float = 6.0,
) -> dict | None:
    """Try up to 3 product names; prefer literal owner/repo slug in evidence."""
    import re

    blob = evidence_text or ""
    for slug in github_slug_candidates(blob):
        owner, _, repo = slug.partition("/")
        # Prefer slug when any candidate matches the repo name
        for name in candidates or []:
            if _compact(name) and _compact(name) == _compact(repo):
                url = f"https://github.com/{slug}"
                try:
                    res = await verify_url(url, timeout=timeout)
                    if res.get("verified") == "no":
                        break
                    return {
                        "url": url,
                        "title": slug,
                        "source": "evidence-slug",
                        "verified": res.get("verified") or "yes",
                        "http_status": res.get("http_status") or 200,
                    }
                except Exception:
                    return {
                        "url": url,
                        "title": slug,
                        "source": "evidence-slug",
                        "verified": "unknown",
                    }
        # Exact slug in evidence without candidate match still wins once
        if re.search(rf"\b{re.escape(slug)}\b", blob, re.I):
            url = f"https://github.com/{slug}"
            return {
                "url": url,
                "title": slug,
                "source": "evidence-slug",
                "verified": "yes",
                "http_status": 200,
            }

    for name in (candidates or [])[:3]:
        found = await resolve_github_repo(name, timeout=timeout)
        if found:
            return found
    return None


def github_slug_candidates(text: str) -> list[str]:
    """owner/repo candidates mentioned anywhere (speech/OCR), for API check."""
    import re

    found: list[str] = []
    for m in re.finditer(r"\b([A-Za-z0-9][A-Za-z0-9-]{1,38})/([A-Za-z0-9_.-]{2,100})\b", text or ""):
        slug = f"{m.group(1)}/{m.group(2)}"
        low = slug.lower()
        if low.startswith(("http/", "www/", "api/")) or slug in found:
            continue
        found.append(slug)
    return found[:8]

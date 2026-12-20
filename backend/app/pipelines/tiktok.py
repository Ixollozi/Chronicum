from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path

from app.config import resolve_media_proxy_url
from app.logging_setup import get_logger
from app.net_safety import guarded_sync_client_kwargs, validate_public_http_url_sync
from app.pipelines.browser_cookies import netscape_cookies_for_host
from app.pipelines.media_bundle import MediaBundle

log = get_logger(__name__)

_IMAGE_POST = re.compile(r'"imagePost"\s*:\s*\{')
_PHOTO_PATH = re.compile(r"/photo/(\d+)", re.I)
_ITEM_ID_RE = re.compile(r"/(?:video|photo)/(\d+)", re.I)
_TIKWM_API_URL = "https://www.tikwm.com/api/"
_CHROME_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)


def is_tiktok_photo_url(url: str) -> bool:
    return bool(_PHOTO_PATH.search(url or ""))


def ytdlp_tiktok_url(url: str) -> str:
    """yt-dlp TikTokIE only matches /video/; /photo/ posts share the same aweme id."""
    return _PHOTO_PATH.sub(r"/video/\1", url or "")


def parse_tiktok_image_urls(html: str) -> list[str]:
    """Slideshow CDN URLs from a TikTok page (yt-dlp has no photo extractor)."""
    text = html or ""
    urls: list[str] = []
    for blob in _json_blobs(text):
        urls.extend(_urls_from_image_post_tree(blob))
        if urls:
            break
    if not urls:
        match = _IMAGE_POST.search(text)
        if match:
            start = text.find("{", match.start())
            if start >= 0:
                try:
                    blob, _ = json.JSONDecoder().raw_decode(text[start:])
                    urls.extend(_urls_from_image_post_tree({"imagePost": blob}))
                except json.JSONDecodeError:
                    pass
    seen: set[str] = set()
    out: list[str] = []
    for url in urls:
        clean = str(url).replace("\\u002F", "/")
        if not clean.startswith("http") or clean in seen:
            continue
        seen.add(clean)
        out.append(clean)
    return out


def _json_blobs(html: str) -> list[object]:
    blobs: list[object] = []
    for marker in (
        "__UNIVERSAL_DATA_FOR_REHYDRATION__",
        "SIGI_STATE",
        "__NEXT_DATA__",
    ):
        blob = _script_json(html, marker)
        if blob is not None:
            blobs.append(blob)
    return blobs


def _script_json(html: str, script_id: str) -> object | None:
    token = f'id="{script_id}"'
    alt = f"id='{script_id}'"
    idx = html.find(token)
    if idx < 0:
        idx = html.find(alt)
    if idx < 0:
        return None
    start = html.find(">", idx)
    if start < 0:
        return None
    start += 1
    try:
        return json.JSONDecoder().raw_decode(html[start:].lstrip())[0]
    except json.JSONDecodeError:
        return None


def _urls_from_image_post_tree(obj) -> list[str]:
    found: list[str] = []

    def walk(node) -> None:
        if isinstance(node, dict):
            post = node.get("imagePost")
            if isinstance(post, dict):
                found.extend(_urls_from_image_post(post))
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(obj)
    return found


def _urls_from_image_post(post: dict) -> list[str]:
    urls: list[str] = []
    for img in post.get("images") or []:
        if not isinstance(img, dict):
            continue
        listing = []
        for key in ("imageURL", "displayImage", "ownerWatermarkImage", "thumbnail"):
            listing = ((img.get(key) or {}).get("urlList")) or []
            if listing:
                break
        if listing:
            urls.append(str(listing[-1]))
    return urls


def _effective_proxy(proxy: str | None) -> str:
    return resolve_media_proxy_url() if proxy is None else proxy.strip()


def fetch_tiktok_html(
    url: str,
    *,
    cookies_file: str = "",
    timeout: float = 20.0,
    proxy: str | None = None,
) -> str:
    """Browser-like GET; curl_cffi impersonation beats plain httpx against TikTok WAF."""
    headers = {"User-Agent": _CHROME_UA, "Referer": "https://www.tiktok.com/"}
    cookies = netscape_cookies_for_host(cookies_file, "tiktok.com") if cookies_file else {}
    proxy_url = _effective_proxy(proxy)
    validate_public_http_url_sync(url)
    try:
        from curl_cffi import requests as creq

        resp = creq.get(
            url,
            impersonate="chrome120",
            headers=headers,
            cookies=cookies or None,
            timeout=timeout,
            allow_redirects=True,
            **({"proxy": proxy_url} if proxy_url else {}),
        )
        resp.raise_for_status()
        return resp.text or ""
    except Exception:
        import httpx

        with httpx.Client(
            **guarded_sync_client_kwargs(
                follow_redirects=True,
                timeout=timeout,
                headers=headers,
                cookies=cookies,
                **({"proxy": proxy_url} if proxy_url else {}),
            )
        ) as client:
            resp = client.get(url)
            resp.raise_for_status()
            return resp.text or ""


_TIKWM_LOCK = threading.Lock()
_TIKWM_LAST_CALL = 0.0
_TIKWM_MIN_INTERVAL_SEC = 1.5


def _post_tikwm_once(
    url: str,
    *,
    timeout: float,
    headers: dict[str, str],
    proxy: str = "",
) -> dict:
    """Single POST to TikWM API; prefers curl_cffi (Chrome TLS), falls back to httpx."""
    try:
        from curl_cffi import requests as creq

        resp = creq.post(
            _TIKWM_API_URL,
            data={"url": url, "hd": "1"},
            impersonate="chrome120",
            headers=headers,
            timeout=timeout,
            allow_redirects=True,
            **({"proxy": proxy} if proxy else {}),
        )
        resp.raise_for_status()
        return resp.json()
    except Exception:
        import httpx

        with httpx.Client(
            **guarded_sync_client_kwargs(
                follow_redirects=True,
                timeout=httpx.Timeout(connect=15.0, read=timeout, write=15.0, pool=15.0),
                headers=headers,
                **({"proxy": proxy} if proxy else {}),
            )
        ) as client:
            resp = client.post(_TIKWM_API_URL, data={"url": url, "hd": "1"})
            resp.raise_for_status()
            return resp.json()


def fetch_tiktok_tikwm(
    url: str,
    *,
    timeout: float = 30.0,
    proxy: str | None = None,
    attempts: int = 3,
) -> dict:
    """Fetch TikTok photo/video metadata & direct CDN URLs via TikWM JSON API.

    Serialized with a module lock + 1.5s pacing because TikWM's free API enforces
    a strict 1 req/sec limit and stalls concurrent requests from the same IP.
    """
    global _TIKWM_LAST_CALL

    proxy_url = _effective_proxy(proxy)
    validate_public_http_url_sync(url)
    validate_public_http_url_sync(_TIKWM_API_URL)
    headers = {
        "User-Agent": _CHROME_UA,
        "Accept": "application/json, text/plain, */*",
    }
    last_err = "tikwm empty response"
    for attempt in range(attempts):
        with _TIKWM_LOCK:
            wait = _TIKWM_MIN_INTERVAL_SEC - (time.monotonic() - _TIKWM_LAST_CALL)
            if wait > 0:
                time.sleep(wait)
            _TIKWM_LAST_CALL = time.monotonic()
            try:
                payload = _post_tikwm_once(url, timeout=timeout, headers=headers, proxy=proxy_url)
            except Exception as exc:
                last_err = str(exc) or exc.__class__.__name__
                if attempt < attempts - 1:
                    time.sleep(1.5)
                    continue
                raise RuntimeError(f"tikwm request failed: {last_err}") from exc
            finally:
                _TIKWM_LAST_CALL = time.monotonic()

        if isinstance(payload, dict) and payload.get("code") == 0 and isinstance(payload.get("data"), dict):
            return payload["data"]
        msg = str((payload or {}).get("msg") or "unknown error")
        last_err = f"tikwm code={payload.get('code') if isinstance(payload, dict) else '?'}: {msg}"
        if attempt < attempts - 1 and ("limit" in msg.lower() or "busy" in msg.lower() or "try again" in msg.lower()):
            time.sleep(1.6)
            continue
        break
    raise RuntimeError(last_err)


_CONTENT_RANGE_RE = re.compile(r"bytes\s+(\d+)-\d+/(\d+|\*)", re.I)
# A healthy clip is 4-12 MB. On flaky links a fresh connection is usually far faster than
# waiting out a stalled one, so reconnect early and resume from the bytes already on disk.
_STREAM_CONNECT_TIMEOUT_SEC = 10.0
_STREAM_STALL_TIMEOUT_SEC = 12.0
_STREAM_MIN_SPEED_BPS = 16 * 1024
_STREAM_SPEED_WINDOW_SEC = 10.0
_STREAM_TOTAL_TIMEOUT_SEC = 240.0
_STREAM_MAX_IDLE_ATTEMPTS = 2
_STREAM_MIN_FILE_BYTES = 4096


class _SlowStreamError(RuntimeError):
    """Connection is alive but too slow to be worth keeping."""


class _IncompleteStreamError(RuntimeError):
    """Server closed the stream before the announced size arrived."""


def _stream_once(client, url: str, part: Path, state: dict, *, deadline: float) -> None:
    """One GET that appends to `part`; returns only when the file is complete.

    `state` keeps `total` and `etag` between attempts so a resumed download can never
    glue together two different files.
    """
    have = part.stat().st_size if part.exists() else 0
    # Byte offsets are only meaningful without transport compression.
    headers = {"Accept-Encoding": "identity"}
    if have:
        headers["Range"] = f"bytes={have}-"
        if state.get("etag"):
            headers["If-Range"] = state["etag"]
    with client.stream("GET", url, headers=headers) as resp:
        if resp.status_code == 416:
            part.unlink(missing_ok=True)
            state.clear()
            raise _IncompleteStreamError("сервер отклонил докачку, начинаю заново")
        resp.raise_for_status()

        total: int | None = None
        resumed = False
        if resp.status_code == 206:
            match = _CONTENT_RANGE_RE.match(resp.headers.get("content-range") or "")
            start = int(match.group(1)) if match else -1
            total = int(match.group(2)) if match and match.group(2) != "*" else None
            known = state.get("total")
            if start != have or (known and total and known != total):
                part.unlink(missing_ok=True)
                state.clear()
                raise _IncompleteStreamError("сервер вернул другой фрагмент, начинаю заново")
            total = total or known
            resumed = have > 0
        else:
            length = resp.headers.get("content-length") or ""
            total = int(length) if length.isdigit() else None
        state["total"] = total
        etag = resp.headers.get("etag") or ""
        # Weak validators are not allowed in If-Range.
        state["etag"] = etag if etag and not etag.startswith("W/") else ""

        size = have if resumed else 0
        window_start, window_size = time.monotonic(), size
        with part.open("ab" if resumed else "wb") as fh:
            for chunk in resp.iter_raw():
                fh.write(chunk)
                size += len(chunk)
                now = time.monotonic()
                if total and size >= total:
                    break
                if now >= deadline:
                    raise _SlowStreamError("истекло общее время скачивания")
                elapsed = now - window_start
                if elapsed >= _STREAM_SPEED_WINDOW_SEC:
                    speed = (size - window_size) / elapsed
                    if speed < _STREAM_MIN_SPEED_BPS:
                        raise _SlowStreamError(f"слишком медленно: {speed / 1024:.1f} КБ/с")
                    window_start, window_size = now, size
    if total and size != total:
        if size > total:
            part.unlink(missing_ok=True)
            state.clear()
        raise _IncompleteStreamError(f"получено {size} из {total} байт")


def _download_video_resumable(
    urls: list[str],
    dest: Path,
    *,
    headers: dict[str, str],
    proxy: str = "",
    total_timeout: float = _STREAM_TOTAL_TIMEOUT_SEC,
) -> None:
    """Download the first working URL into `dest`, resuming after stalls and drops.

    A URL is kept while it makes progress; each URL has its own partial file because
    play / hdplay / wmplay are different encodes.
    """
    import httpx

    deadline = time.monotonic() + total_timeout
    last_err: Exception | None = None
    parts: list[Path] = []
    try:
        for idx, url in enumerate(urls):
            validate_public_http_url_sync(url)
            part = dest.with_name(f"{dest.name}.{idx}.part")
            parts.append(part)
            state: dict = {}
            idle = 0
            attempt = 0
            while idle < _STREAM_MAX_IDLE_ATTEMPTS and time.monotonic() < deadline:
                attempt += 1
                before = part.stat().st_size if part.exists() else 0
                try:
                    # New client per attempt: a stalled pooled connection must not be reused.
                    with httpx.Client(
                        **guarded_sync_client_kwargs(
                            follow_redirects=True,
                            timeout=httpx.Timeout(
                                connect=_STREAM_CONNECT_TIMEOUT_SEC,
                                read=_STREAM_STALL_TIMEOUT_SEC,
                                write=_STREAM_CONNECT_TIMEOUT_SEC,
                                pool=_STREAM_CONNECT_TIMEOUT_SEC,
                            ),
                            headers=headers,
                            **({"proxy": proxy} if proxy else {}),
                        )
                    ) as client:
                        _stream_once(client, url, part, state, deadline=deadline)
                    size = part.stat().st_size
                    if size <= _STREAM_MIN_FILE_BYTES:
                        raise RuntimeError(f"файл слишком маленький: {size} байт")
                    part.replace(dest)
                    return
                except Exception as exc:
                    last_err = exc
                    after = part.stat().st_size if part.exists() else 0
                    log.warning(
                        "tiktok_tikwm_video_stream_failed",
                        url=url[:80],
                        attempt=attempt,
                        have_kb=after // 1024,
                        error=(str(exc) or exc.__class__.__name__)[:180],
                    )
                    if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code < 500:
                        break  # expired or forbidden link: retrying it cannot help
                    if after > before:
                        idle = 0
                    else:
                        idle += 1
                        time.sleep(0.5)
            if time.monotonic() >= deadline:
                break
    finally:
        for part in parts:
            try:
                part.unlink(missing_ok=True)
            except OSError:
                pass
    reason = (str(last_err) or last_err.__class__.__name__) if last_err else "нет рабочих ссылок"
    raise RuntimeError(f"TikTok video (tikwm): не удалось скачать видео ({reason})")


def _download_image_urls(
    urls: list[str],
    out_dir: Path,
    *,
    headers: dict[str, str],
    max_images: int = 20,
    per_image_timeout: float = 20.0,
    total_timeout: float = 90.0,
    proxy: str = "",
) -> list[str]:
    import httpx

    out_dir.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + max(15.0, float(total_timeout))
    paths: list[str] = []
    capped = [u for u in urls if isinstance(u, str) and u.startswith("http")][:max_images]

    with httpx.Client(
        **guarded_sync_client_kwargs(
            follow_redirects=True,
            timeout=httpx.Timeout(connect=10.0, read=per_image_timeout, write=10.0, pool=10.0),
            headers=headers,
            **({"proxy": proxy} if proxy else {}),
        )
    ) as client:
        for i, src in enumerate(capped, start=1):
            if time.monotonic() >= deadline:
                log.warning("tiktok_photo_total_timeout", downloaded=len(paths), total=len(capped))
                break
            dest = out_dir / f"tt_photo_{i:02d}.jpg"
            try:
                validate_public_http_url_sync(src)
                resp = client.get(src)
                resp.raise_for_status()
                dest.write_bytes(resp.content)
                if dest.stat().st_size > 400:
                    paths.append(str(dest))
                    continue
            except Exception as e:
                log.warning("tiktok_photo_httpx_retry", idx=i, error=str(e)[:160])
            # Fallback to curl_cffi for strict TikTok CDN nodes
            try:
                from curl_cffi import requests as creq

                validate_public_http_url_sync(src)
                cresp = creq.get(
                    src,
                    impersonate="chrome120",
                    headers=headers,
                    timeout=per_image_timeout,
                    **({"proxy": proxy} if proxy else {}),
                )
                cresp.raise_for_status()
                dest.write_bytes(cresp.content)
                if dest.stat().st_size > 400:
                    paths.append(str(dest))
            except Exception as e:
                log.warning("tiktok_photo_slide_failed", idx=i, error=str(e)[:160])
    return paths


def download_tiktok_tikwm(
    url: str,
    out_dir: Path,
    *,
    want_video: bool = True,
    max_images: int = 20,
    timeout: float = 30.0,
    total_timeout: float = 90.0,
    proxy: str | None = None,
    api_attempts: int = 3,
) -> MediaBundle:
    """Download TikTok photo carousel or muxed video+audio via TikWM API."""
    proxy_url = _effective_proxy(proxy)
    out_dir.mkdir(parents=True, exist_ok=True)
    data = fetch_tiktok_tikwm(url, timeout=timeout, proxy=proxy_url, attempts=api_attempts)

    raw_title = str(data.get("title") or "").strip()
    author = data.get("author") if isinstance(data.get("author"), dict) else {}
    author_name = str(author.get("nickname") or author.get("unique_id") or "").strip()
    title = (raw_title[:120] if raw_title else f"TikTok {author_name}".strip()) or "tiktok"
    caption = raw_title[:2000]
    if author_name and author_name.lower() not in caption.lower():
        caption = f"@{author_name}: {caption}".strip(": ") if caption else f"@{author_name}"
    duration = float(data.get("duration") or 0)

    images = data.get("images")
    if isinstance(images, list) and images:
        headers = {"User-Agent": _CHROME_UA, "Referer": "https://www.tiktok.com/"}
        paths = _download_image_urls(
            [str(u) for u in images if u],
            out_dir,
            headers=headers,
            max_images=max_images,
            per_image_timeout=timeout,
            total_timeout=total_timeout,
            proxy=proxy_url,
        )
        if not paths:
            raise RuntimeError("TikTok photo (tikwm): не удалось скачать слайды")
        log.info("tiktok_tikwm_photo_ok", slides=len(paths), title=title[:80])
        return MediaBundle(title=title, duration=0.0, image_paths=paths, caption=caption)

    if not want_video:
        raise RuntimeError("TikTok photo (tikwm): пост не содержит слайдов")

    # Prefer `play` first — TikWM `play` is reliably muxed H.264 + AAC; fallback to hdplay/wmplay
    video_urls = [
        str(data.get(k) or "").strip()
        for k in ("play", "hdplay", "wmplay")
        if str(data.get(k) or "").strip().startswith("http")
    ]
    if not video_urls:
        raise RuntimeError("TikTok video (tikwm): URL видео не найден")

    m_id = _ITEM_ID_RE.search(url or "")
    item_id = m_id.group(1) if m_id else str(data.get("id") or "video")
    dest = out_dir / f"tikwm_{item_id}.mp4"
    headers = {"User-Agent": _CHROME_UA, "Referer": "https://www.tikwm.com/"}
    _download_video_resumable(video_urls, dest, headers=headers, proxy=proxy_url)
    log.info(
        "tiktok_tikwm_video_ok",
        path=str(dest),
        size_kb=dest.stat().st_size // 1024,
        duration=duration,
    )
    return MediaBundle(
        title=title,
        duration=duration,
        video_paths=[str(dest)],
        caption=caption,
    )


def download_tiktok_images(
    url: str,
    out_dir: Path,
    *,
    cookies_file: str = "",
    timeout: float = 20.0,
    proxy: str | None = None,
) -> MediaBundle:
    """Download TikTok photo-post/carousel slides via TikWM first, then HTML fallback."""
    proxy_url = _effective_proxy(proxy)
    out_dir.mkdir(parents=True, exist_ok=True)
    tikwm_err: Exception | None = None
    try:
        return download_tiktok_tikwm(url, out_dir, want_video=False, timeout=timeout, proxy=proxy_url)
    except Exception as e:
        tikwm_err = e
        log.warning("tiktok_photo_tikwm_fallback_html", url=url[:120], error=str(e)[:200])

    html = fetch_tiktok_html(url, cookies_file=cookies_file, timeout=timeout, proxy=proxy_url)
    urls = parse_tiktok_image_urls(html)
    if not urls:
        raise RuntimeError(f"TikTok photo: imagePost не найден (tikwm: {tikwm_err})")
    title = "tiktok photo"
    og = re.search(
        r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)["\']',
        html,
        re.I,
    )
    if og:
        title = og.group(1)[:120]
    caption = ""
    og_desc = re.search(
        r'<meta[^>]+(?:property=["\']og:description["\']|name=["\']description["\'])[^>]+content=["\']([^"\']+)["\']',
        html,
        re.I,
    )
    if og_desc:
        caption = og_desc.group(1)[:2000]
    headers = {"User-Agent": _CHROME_UA, "Referer": "https://www.tiktok.com/"}
    paths = _download_image_urls(
        urls,
        out_dir,
        headers=headers,
        per_image_timeout=timeout,
        total_timeout=90.0,
        proxy=proxy_url,
    )
    if not paths:
        raise RuntimeError("TikTok photo: файлы пустые")
    return MediaBundle(title=title, image_paths=paths, caption=caption)

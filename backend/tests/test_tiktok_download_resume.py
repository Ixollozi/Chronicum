"""TikTok download: TikWM first, resume after drops, give up on stalled links quickly."""
from __future__ import annotations

import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app.pipelines import tiktok as tt
from app.pipelines import youtube as yt
from app.pipelines.media_bundle import MediaBundle

BODY = bytes(i * 7 % 251 for i in range(300_000))
URL = "https://www.tiktok.com/@demo/video/123"


class _Server:
    def __init__(self, handler):
        self.requests: list[tuple[str, str | None]] = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                outer.requests.append((self.path, self.headers.get("Range")))
                try:
                    handler(self, len(outer.requests))
                except OSError:
                    pass
                self.close_connection = True

            def log_message(self, *_a):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.httpd.server_port}"


@pytest.fixture
def serve(monkeypatch):
    servers = []
    monkeypatch.setattr(tt, "validate_public_http_url_sync", lambda _u: None)
    monkeypatch.setattr(tt, "guarded_sync_client_kwargs", lambda **kw: {**kw, "trust_env": False})

    def start(handler):
        s = _Server(handler)
        servers.append(s)
        return s

    yield start
    for s in servers:
        s.httpd.shutdown()
        s.httpd.server_close()


def _send(h, *, cut: int | None = None, body: bytes = BODY, ranges: bool = True, etag: str = '"v1"'):
    m = re.match(r"bytes=(\d+)-", h.headers.get("Range") or "") if ranges else None
    start = int(m.group(1)) if m else 0
    data = body[start:]
    h.send_response(206 if m else 200)
    if m:
        h.send_header("Content-Range", f"bytes {start}-{len(body) - 1}/{len(body)}")
    h.send_header("Content-Length", str(len(data)))
    h.send_header("ETag", etag)
    h.end_headers()
    h.wfile.write(data if cut is None else data[:cut])
    h.wfile.flush()


def _get(urls, dest, **kw):
    tt._download_video_resumable(urls, dest, headers={}, **kw)


def test_dropped_download_resumes_from_saved_bytes(serve, tmp_path):
    s = serve(lambda h, n: _send(h, cut=100_000 if n < 3 else None))
    dest = tmp_path / "v.mp4"
    _get([s.base + "/play"], dest)
    assert dest.read_bytes() == BODY
    assert [r for _p, r in s.requests] == [None, "bytes=100000-", "bytes=200000-"]
    assert list(tmp_path.iterdir()) == [dest]


def test_server_without_range_restarts_cleanly(serve, tmp_path):
    s = serve(lambda h, n: _send(h, cut=100_000 if n == 1 else None, ranges=False))
    dest = tmp_path / "v.mp4"
    _get([s.base + "/play"], dest)
    assert dest.read_bytes() == BODY


def test_changed_file_is_never_glued(serve, tmp_path):
    other = BODY[::-1] + b"x" * 500

    def handler(h, n):
        _send(h, cut=100_000) if n == 1 else _send(h, body=other, etag='"v2"')

    s = serve(handler)
    dest = tmp_path / "v.mp4"
    _get([s.base + "/play"], dest)
    assert dest.read_bytes() == other


def test_stalled_link_is_dropped_and_resumed(serve, tmp_path, monkeypatch):
    monkeypatch.setattr(tt, "_STREAM_STALL_TIMEOUT_SEC", 0.5)

    def handler(h, n):
        if n == 1:
            _send(h, cut=100_000)
            time.sleep(3)
        else:
            _send(h)

    s = serve(handler)
    dest = tmp_path / "v.mp4"
    started = time.monotonic()
    _get([s.base + "/play"], dest)
    assert time.monotonic() - started < 2.5
    assert dest.read_bytes() == BODY


def test_trickling_link_is_reconnected(serve, tmp_path, monkeypatch):
    monkeypatch.setattr(tt, "_STREAM_SPEED_WINDOW_SEC", 0.4)

    def handler(h, n):
        if n > 1:
            return _send(h)
        _send(h, cut=50_000)
        for i in range(50_000, 50_030):
            h.wfile.write(BODY[i : i + 1])
            h.wfile.flush()
            time.sleep(0.1)

    s = serve(handler)
    dest = tmp_path / "v.mp4"
    started = time.monotonic()
    _get([s.base + "/play"], dest)
    assert time.monotonic() - started < 2.5
    assert dest.read_bytes() == BODY


def test_dead_link_moves_to_next_url_without_mixing(serve, tmp_path):
    other = BODY[::-1]

    def handler(h, _n):
        if h.path == "/play":
            h.send_error(403)
        else:
            _send(h, body=other)

    s = serve(handler)
    dest = tmp_path / "v.mp4"
    _get([s.base + "/play", s.base + "/hd"], dest)
    assert dest.read_bytes() == other
    assert [p for p, _r in s.requests] == ["/play", "/hd"]


def test_all_links_dead_raises_and_leaves_no_files(serve, tmp_path):
    s = serve(lambda h, _n: h.send_error(404))
    with pytest.raises(RuntimeError, match="не удалось скачать видео"):
        _get([s.base + "/a", s.base + "/b"], tmp_path / "v.mp4")
    assert list(tmp_path.iterdir()) == []


def test_total_timeout_is_respected(serve, tmp_path, monkeypatch):
    monkeypatch.setattr(tt, "_STREAM_STALL_TIMEOUT_SEC", 0.3)

    def handler(h, _n):
        _send(h, cut=1000)
        time.sleep(1)

    s = serve(handler)
    started = time.monotonic()
    with pytest.raises(RuntimeError):
        _get([s.base + "/a", s.base + "/b"], tmp_path / "v.mp4", total_timeout=1.0)
    assert time.monotonic() - started < 3


def _patch_bundle(monkeypatch, tmp_path, *, tikwm, ytdlp, audio=lambda _p: True):
    monkeypatch.setattr(yt, "ensure_storage", lambda: tmp_path)
    monkeypatch.setattr(yt, "_sync_probe_has_audio", audio)
    monkeypatch.setattr(tt, "download_tiktok_tikwm", tikwm)
    monkeypatch.setattr(yt, "_ytdlp_bundle", ytdlp)


def _fail(msg):
    def f(*_a, **_kw):
        raise RuntimeError(msg)

    return f


async def test_tiktok_video_prefers_tikwm(tmp_path, monkeypatch):
    ready = MediaBundle(title="T", duration=5.0, video_paths=["tw.mp4"])
    _patch_bundle(monkeypatch, tmp_path, tikwm=lambda *_a, **_k: ready, ytdlp=_fail("must not run"))
    assert await yt.download_media_bundle(URL, label="tiktok") is ready


async def test_tiktok_falls_back_to_ytdlp(tmp_path, monkeypatch):
    ready = MediaBundle(title="Y", duration=5.0, video_paths=["yt.mp4"])
    _patch_bundle(monkeypatch, tmp_path, tikwm=_fail("down"), ytdlp=lambda *_a, **_k: ready)
    assert await yt.download_media_bundle(URL, label="tiktok") is ready


async def test_silent_tiktok_survives_ytdlp_failure(tmp_path, monkeypatch):
    silent = MediaBundle(title="S", duration=5.0, video_paths=["tw.mp4"])
    _patch_bundle(
        monkeypatch, tmp_path, tikwm=lambda *_a, **_k: silent, ytdlp=_fail("blocked"), audio=lambda _p: False
    )
    assert await yt.download_media_bundle(URL, label="tiktok") is silent


async def test_both_failures_are_reported(tmp_path, monkeypatch):
    _patch_bundle(monkeypatch, tmp_path, tikwm=_fail("tikwm-err"), ytdlp=_fail("ytdlp-err"))
    with pytest.raises(RuntimeError, match="ytdlp-err.*tikwm-err"):
        await yt.download_media_bundle(URL, label="tiktok")


def test_ytdlp_partial_file_is_not_reported_as_success(tmp_path, monkeypatch):
    (tmp_path / "123_001.mp4.part").write_bytes(b"x" * 1000)
    monkeypatch.setattr(yt, "_ytdlp_run", lambda *_a, **_k: (str(tmp_path / "123_001.mp4"), {"id": "123"}))
    with pytest.raises(RuntimeError, match="не докачал"):
        yt._ytdlp_bundle(URL, tmp_path)

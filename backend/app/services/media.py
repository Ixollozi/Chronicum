from __future__ import annotations

import asyncio
import re
import shutil
import subprocess
import sys
import tempfile
from functools import lru_cache
from pathlib import Path

from app.logging_setup import get_logger

log = get_logger(__name__)


def win_no_window_kwargs() -> dict[str, int]:
    """Suppress console window flashes for child processes (ffmpeg/ffprobe) on Windows."""
    if sys.platform == "win32":
        flag = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if flag:
            return {"creationflags": flag}
    return {}


@lru_cache
def ffmpeg_exe() -> str:
    """System ffmpeg, or bundled binary from imageio-ffmpeg."""
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg

        path = imageio_ffmpeg.get_ffmpeg_exe()
        if path and Path(path).exists():
            log.info("using_bundled_ffmpeg", path=path)
            return path
    except Exception as e:
        log.warning("bundled_ffmpeg_unavailable", error=str(e)[:200])
    return "ffmpeg"


@lru_cache
def ffprobe_exe() -> str:
    found = shutil.which("ffprobe")
    if found:
        return found
    # imageio-ffmpeg ships ffmpeg only; probe via ffmpeg -i as fallback returns 0 duration
    return "ffprobe"


async def run_cmd(args: list[str], timeout: int = 600) -> subprocess.CompletedProcess[str]:
    def _run() -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                args,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
                **win_no_window_kwargs(),
            )
        except FileNotFoundError as e:
            tool = args[0] if args else "cmd"
            return subprocess.CompletedProcess(args, 127, "", f"{tool} not found: {e}")

    return await asyncio.to_thread(_run)


async def probe_duration_seconds(path: str) -> float:
    result = await run_cmd(
        [
            ffprobe_exe(),
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            path,
        ]
    )
    if result.returncode == 0:
        try:
            return float(result.stdout.strip())
        except ValueError:
            pass
    # ffmpeg -i fallback (handles audio-only files when ffprobe is unavailable)
    ff_res = await run_cmd([ffmpeg_exe(), "-i", path], timeout=60)
    m = re.search(r"Duration:\s*(\d{2,}):(\d{2}):(\d{2}(?:\.\d+)?)", ff_res.stderr or "")
    if m:
        try:
            return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
        except ValueError:
            pass
    # OpenCV fallback
    try:

        def _cv_dur() -> float:
            import cv2

            cap = cv2.VideoCapture(path)
            fps = float(cap.get(cv2.CAP_PROP_FPS) or 0)
            frames = float(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
            cap.release()
            if fps > 0 and frames > 0:
                return frames / fps
            return 0.0

        return await asyncio.to_thread(_cv_dur)
    except Exception as e:
        log.warning("ffprobe_failed", stderr=(result.stderr or "")[:500], cv=str(e)[:120])
        return 0.0


class NoAudioStreamError(RuntimeError):
    """Raised when a media container has no audio stream to extract or transcribe."""


_FFMPEG_BANNER_LINE_RE = re.compile(
    r"^(?:"
    r"ffmpeg version\b|"
    r"built with\b|"
    r"configuration:|"
    r"lib(?:avutil|avcodec|avformat|avdevice|avfilter|swscale|swresample|postproc)\s+\d|"
    r"Copyright\s+\(c\)|"
    r"Input #\d+|"
    r"Output #\d+|"
    r"Stream mapping:|"
    r"Press \[q\]|"
    r"Metadata:|"
    r"Duration:|"
    r"Stream #\d+|"
    r"Side data:|"
    r"handler_name\s*:|"
    r"vendor_id\s*:|"
    r"major_brand\s*:|"
    r"minor_version\s*:|"
    r"compatible_brands\s*:|"
    r"encoder\s*:|"
    r"creation_time\s*:|"
    r"comment\s*:|"
    r"title\s*:|"
    r"artist\s*:|"
    r"description\s*:|"
    r"frame=\s*\d+|"
    r"size=\s*\d+"
    r")",
    re.I,
)

_NO_AUDIO_STDERR_MARKERS = (
    "does not contain any stream",
    "matches no streams",
    "stream specifier ':a' in",
    "stream map '0:a",
    "no audio stream",
    "audio stream not found",
)


def _is_no_audio_stderr(stderr: str) -> bool:
    low = (stderr or "").lower()
    return any(m in low for m in _NO_AUDIO_STDERR_MARKERS)


def clean_ffmpeg_error(stderr: str, max_chars: int = 500) -> str:
    """Strip ffmpeg build/version banners and return the actionable error lines."""
    raw = (stderr or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not raw:
        return "unknown ffmpeg error"
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    useful = [ln for ln in lines if not _FFMPEG_BANNER_LINE_RE.match(ln)]
    if not useful:
        useful = lines[-4:]
    # Prefer trailing error lines where ffmpeg prints the root failure
    tail = useful[-6:]
    joined = " | ".join(tail)
    if len(joined) > max_chars:
        joined = joined[-max_chars:]
    return joined


async def has_audio_stream(path: str) -> bool | None:
    """Return True if media has an audio stream, False if definitely none, None if unreadable."""
    p = Path(path)
    if not p.exists():
        return None
    res = await run_cmd(
        [
            ffprobe_exe(),
            "-v",
            "error",
            "-select_streams",
            "a",
            "-show_entries",
            "stream=index",
            "-of",
            "csv=p=0",
            path,
        ],
        timeout=30,
    )
    if res.returncode == 0:
        return bool((res.stdout or "").strip())
    ff_res = await run_cmd([ffmpeg_exe(), "-nostdin", "-hide_banner", "-i", path], timeout=30)
    stderr = ff_res.stderr or ""
    if "Input #0" not in stderr and "Duration:" not in stderr:
        return None
    return bool(re.search(r"Stream #\d+:\d+(?:\[[^\]]+\])?(?:\([^)]+\))?:\s*Audio:", stderr))


async def has_video_stream(path: str) -> bool | None:
    """Return True if media has a non-cover video stream, False if audio-only, None if unreadable."""
    p = Path(path)
    if not p.exists():
        return None
    ff_res = await run_cmd([ffmpeg_exe(), "-nostdin", "-hide_banner", "-i", path], timeout=30)
    stderr = ff_res.stderr or ""
    if "Input #0" not in stderr and "Duration:" not in stderr:
        return None
    for line in stderr.splitlines():
        if re.search(r"Stream #\d+:\d+(?:\[[^\]]+\])?(?:\([^)]+\))?:\s*Video:", line):
            if "attached pic" in line.lower():
                continue
            return True
    return False


async def extract_audio(video_path: str, out_path: str | None = None) -> str:
    out = out_path or str(Path(video_path).with_suffix(".mp3"))
    ff = ffmpeg_exe()
    base_cmd = [
        ff,
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        video_path,
        "-map",
        "0:a:0",
        "-vn",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-acodec",
        "libmp3lame",
        "-q:a",
        "4",
        out,
    ]
    result = await run_cmd(base_cmd)
    if result.returncode != 0:
        raw_err = result.stderr or ""
        if "not found" in raw_err.lower() or result.returncode == 127:
            raise RuntimeError(
                "ffmpeg не найден. Установи: winget install Gyan.FFmpeg "
                "или pip install imageio-ffmpeg."
            )
        if _is_no_audio_stderr(raw_err):
            raise NoAudioStreamError("В медиафайле нет аудиодорожки")
        # Resilient fallback for malformed timestamps/packets
        retry_cmd = [
            ff,
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-fflags",
            "+genpts+igndts",
            "-err_detect",
            "ignore_err",
            "-i",
            video_path,
            "-map",
            "0:a:0",
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-acodec",
            "libmp3lame",
            "-q:a",
            "4",
            out,
        ]
        retry_res = await run_cmd(retry_cmd)
        if retry_res.returncode != 0:
            retry_err = retry_res.stderr or raw_err
            if _is_no_audio_stderr(retry_err):
                raise NoAudioStreamError("В медиафайле нет аудиодорожки")
            raise RuntimeError(f"ffmpeg audio extract failed: {clean_ffmpeg_error(retry_err)}")
    return out


async def extract_audio_segment(video_path: str, start: float, duration: float, out_path: str) -> str:
    ff = ffmpeg_exe()
    result = await run_cmd(
        [
            ff,
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-ss",
            str(start),
            "-t",
            str(duration),
            "-i",
            video_path,
            "-map",
            "0:a:0",
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-acodec",
            "libmp3lame",
            "-q:a",
            "4",
            out_path,
        ]
    )
    if result.returncode != 0:
        raw_err = result.stderr or ""
        if _is_no_audio_stderr(raw_err):
            raise NoAudioStreamError("В медиафайле нет аудиодорожки")
        raise RuntimeError(f"ffmpeg segment failed: {clean_ffmpeg_error(raw_err)}")
    return out_path


async def split_audio_chunks(
    audio_path: str,
    out_dir: str,
    *,
    chunk_seconds: int = 600,
    bitrate: str = "64k",
) -> list[str]:
    """Split/transcode audio into 16kHz mono MP3 chunks sized for Whisper API limits."""
    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    seg_time = max(5, int(chunk_seconds))
    pattern = str(out_path / "chunk_%04d.mp3")
    ff = ffmpeg_exe()

    def _collect_chunks() -> list[str]:
        return sorted(str(p) for p in out_path.glob("chunk_*.mp3") if p.stat().st_size > 0)

    def _clear_chunks() -> None:
        for old in out_path.glob("chunk_*.mp3"):
            try:
                old.unlink()
            except OSError:
                pass

    result = await run_cmd(
        [
            ff,
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            audio_path,
            "-map",
            "0:a:0",
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-acodec",
            "libmp3lame",
            "-b:a",
            bitrate,
            "-f",
            "segment",
            "-segment_time",
            str(seg_time),
            "-reset_timestamps",
            "1",
            pattern,
        ],
        timeout=900,
    )
    if result.returncode == 0:
        chunks = _collect_chunks()
        if chunks:
            return chunks

    raw_err = result.stderr or ""
    if "not found" in raw_err.lower() or result.returncode == 127:
        raise RuntimeError(
            "ffmpeg не найден — невозможно нарезать длинное аудио для Whisper. "
            "Установи: winget install Gyan.FFmpeg или pip install imageio-ffmpeg."
        )
    if _is_no_audio_stderr(raw_err):
        raise NoAudioStreamError("В медиафайле нет аудиодорожки")

    # Confirm whether the container has an audio stream before attempting 2-step transcode
    has_audio = await has_audio_stream(audio_path)
    if has_audio is False:
        raise NoAudioStreamError("В медиафайле нет аудиодорожки")

    # Fallback: normalize non-standard streams/timestamps to clean 16kHz mono PCM WAV, then segment
    log.warning(
        "split_audio_chunks_wav_fallback",
        path=audio_path,
        error=clean_ffmpeg_error(raw_err, 240),
    )
    _clear_chunks()
    norm_wav = out_path / "_normalized_audio.wav"
    try:
        norm_res = await run_cmd(
            [
                ff,
                "-nostdin",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-fflags",
                "+genpts+igndts",
                "-err_detect",
                "ignore_err",
                "-i",
                audio_path,
                "-map",
                "0:a:0",
                "-vn",
                "-ac",
                "1",
                "-ar",
                "16000",
                "-c:a",
                "pcm_s16le",
                str(norm_wav),
            ],
            timeout=900,
        )
        if norm_res.returncode != 0 or not norm_wav.exists() or norm_wav.stat().st_size == 0:
            norm_err = norm_res.stderr or raw_err
            if _is_no_audio_stderr(norm_err):
                raise NoAudioStreamError("В медиафайле нет аудиодорожки")
            raise RuntimeError(f"ffmpeg audio chunk split failed: {clean_ffmpeg_error(norm_err)}")

        seg_res = await run_cmd(
            [
                ff,
                "-nostdin",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-i",
                str(norm_wav),
                "-acodec",
                "libmp3lame",
                "-b:a",
                bitrate,
                "-f",
                "segment",
                "-segment_time",
                str(seg_time),
                "-reset_timestamps",
                "1",
                pattern,
            ],
            timeout=900,
        )
        if seg_res.returncode != 0:
            raise RuntimeError(
                f"ffmpeg audio chunk split failed: {clean_ffmpeg_error(seg_res.stderr or raw_err)}"
            )
    finally:
        try:
            norm_wav.unlink(missing_ok=True)
        except OSError:
            pass

    chunks = _collect_chunks()
    if not chunks:
        raise RuntimeError("ffmpeg не создал ни одного аудио-чанка")
    return chunks


def _frame_file_ok(path: str) -> bool:
    """True when the file is a readable, non-blank frame."""
    p = Path(path)
    if not p.exists() or p.stat().st_size < 1500:
        return False
    try:
        import cv2
        import numpy as np

        img = cv2.imread(path)
        if img is None:
            return False
        # Reject near-black / near-white empty frames
        mean = float(np.mean(img))
        std = float(np.std(img))
        if mean < 8 and std < 6:
            return False
        if mean > 248 and std < 6:
            return False
        return True
    except Exception:
        return p.stat().st_size > 4000


# One pass decodes the whole file, so on longer videos per-frame seeking is faster
# (measured: 118 s 2.0 vs 2.2 s, 322 s 6.8 vs 4.5 s, 722 s 20.9 vs 5.9 s).
BATCH_FRAMES_MAX_DURATION = 180.0


async def extract_frames_at(video_path: str, targets: list[tuple[float, str]]) -> set[str]:
    """Grab many frames in one ffmpeg pass: for each time, the first frame at or after it.

    That is the same frame ``extract_frame_at`` gets by seeking. Returns the paths that
    were written and look usable; the caller falls back to ``extract_frame_at`` for the rest.
    """
    if not targets:
        return set()
    ordered = sorted(targets)
    times = [max(0.0, t) for t, _ in ordered]
    # A frame is picked when it is the first one to reach a requested time. Half a
    # millisecond of slack keeps a frame that sits exactly on it (59.2 stored as 59.19999).
    marks = [f"{t - 0.0005:.4f}" for t in times]
    expr = "+".join(f"gte(t,{m})*(isnan(prev_t)+lt(prev_t,{m}))" for m in marks)
    with tempfile.TemporaryDirectory(prefix="chronicum_frames_") as tmp:
        # ffmpeg before 5.1 (Ubuntu 22.04) knows this option only as -vsync.
        for passthrough in (("-fps_mode", "passthrough"), ("-vsync", "passthrough")):
            result = await run_cmd(
                [
                    ffmpeg_exe(), "-y", "-hide_banner", "-i", video_path,
                    "-map", "0:v:0", "-vf", f"select='{expr}',showinfo",
                    *passthrough, "-q:v", "2", str(Path(tmp) / "%05d.jpg"),
                ],
                timeout=300,
            )
            if result.returncode == 0 or "fps_mode" not in (result.stderr or ""):
                break
        if result.returncode != 0:
            log.warning("batch_frames_failed", error=clean_ffmpeg_error(result.stderr or ""))
            return set()
        pts = [float(m.group(1)) for m in _PTS_TIME_RE.finditer(result.stderr or "")]
        files = sorted(Path(tmp).glob("*.jpg"))
        if len(files) != len(pts):
            log.warning("batch_frames_mismatch", files=len(files), timestamps=len(pts))
            return set()

        def _collect() -> set[str]:
            done: set[str] = set()
            k = 0
            for t, (_, out_path) in zip(times, ordered):
                # 1 ms slack: showinfo and the expression round differently.
                while k < len(pts) and pts[k] < t - 0.001:
                    k += 1
                if k >= len(pts):
                    break
                if _frame_file_ok(str(files[k])):
                    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(files[k], out_path)
                    done.add(out_path)
            return done

        return await asyncio.to_thread(_collect)


async def extract_frame_at(video_path: str, t_sec: float, out_path: str) -> bool:
    """Grab one frame via bundled/system ffmpeg, else OpenCV. Retries nearby timestamps."""
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    base = max(0.0, float(t_sec))
    candidates: list[float] = []
    for delta in (0.0, 0.2, -0.35, 0.55, -0.8, 1.2):
        t = max(0.0, base + delta)
        if not any(abs(t - x) < 0.05 for x in candidates):
            candidates.append(t)

    ff = ffmpeg_exe()

    async def _ffmpeg(t: float) -> bool:
        # Fast seek first, then accurate
        for args in (
            [ff, "-y", "-ss", str(t), "-i", video_path, "-frames:v", "1", "-q:v", "2", out_path],
            [ff, "-y", "-i", video_path, "-ss", str(t), "-frames:v", "1", "-q:v", "2", out_path],
        ):
            result = await run_cmd(args, timeout=180)
            if result.returncode == 0 and await asyncio.to_thread(_frame_file_ok, out_path):
                return True
            try:
                Path(out_path).unlink(missing_ok=True)
            except Exception:
                pass
        return False

    def _cv(t: float) -> bool:
        import cv2

        cap = cv2.VideoCapture(video_path)
        if not cap.isOpened():
            return False
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 25) or 25.0
        nframes = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        # Clamp to last readable frame
        max_t = max(0.0, (nframes - 2) / fps) if nframes > 2 else t
        t_use = min(t, max_t) if max_t > 0 else t

        cap.set(cv2.CAP_PROP_POS_MSEC, t_use * 1000.0)
        ok, frame = cap.read()
        if not ok or frame is None:
            idx = max(0, int(t_use * fps))
            if nframes > 0:
                idx = min(idx, nframes - 1)
            cap.set(cv2.CAP_PROP_POS_FRAMES, idx)
            ok, frame = cap.read()
        # Walk forward a few frames if still blank/fail
        if (not ok or frame is None) and nframes > 0:
            for step in range(1, 8):
                cap.set(cv2.CAP_PROP_POS_FRAMES, min(nframes - 1, int(t_use * fps) + step))
                ok, frame = cap.read()
                if ok and frame is not None:
                    break
        cap.release()
        if not ok or frame is None:
            return False
        ok_w = bool(cv2.imwrite(out_path, frame, [int(cv2.IMWRITE_JPEG_QUALITY), 90]))
        return ok_w and _frame_file_ok(out_path)

    for t in candidates:
        try:
            if await _ffmpeg(t):
                return True
        except Exception as e:
            log.warning("ffmpeg_frame_error", t=t, error=str(e)[:200])
        try:
            ok = await asyncio.to_thread(_cv, t)
            if ok:
                log.info("frame_via_opencv", path=out_path, t=t)
                return True
        except Exception as e:
            log.warning("opencv_frame_error", t=t, error=str(e)[:200])

    log.warning("frame_extract_failed", path=video_path, t=t_sec)
    return False


def score_frame_file(path: str, *, ocr_text: str | None = None) -> float:
    """Higher = more useful screenshot (detail + on-screen text)."""
    try:
        import cv2
        import numpy as np

        img = cv2.imread(path)
        if img is None:
            return 0.0
        h, w = img.shape[:2]
        if h < 40 or w < 40:
            return 0.0
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        sharp = float(cv2.Laplacian(gray, cv2.CV_64F).var())
        mean = float(np.mean(gray))
        std = float(np.std(gray))
        if std < 12:
            return sharp * 0.01
        if mean < 12 or mean > 245:
            return 1.0

        text_bonus = 0.0
        try:
            raw_ocr = ocr_text
            if raw_ocr is None:
                from app.services.local_ocr import ocr_image_file

                raw_ocr = ocr_image_file(path)
            cleaned = re.sub(r"\s+", " ", (raw_ocr or "").strip())
            words = re.findall(r"[A-Za-zА-Яа-яЁё0-9]{2,}", cleaned)
            text_bonus = min(180.0, len(cleaned) * 0.8 + len(words) * 6.0)
        except Exception:
            edges = cv2.Canny(gray, 80, 160)
            text_bonus = float(np.mean(edges)) * 1.5

        return sharp * 0.05 + text_bonus + min(40.0, std)
    except Exception:
        try:
            return float(Path(path).stat().st_size) / 5000.0
        except Exception:
            return 0.0


_PTS_TIME_RE = re.compile(r"pts_time:([0-9]+(?:\.[0-9]+)?)")


async def detect_scene_timestamps(
    video_path: str,
    *,
    threshold: float = 0.28,
    max_scenes: int = 36,
    min_gap: float = 1.5,
    duration: float = 0.0,
) -> list[float]:
    """
    Detect visual scene/slide transitions via ffmpeg's `select='gt(scene,T)',showinfo`.
    Returns sorted timestamps in seconds, downsampled across the timeline if needed.
    """
    if not Path(video_path).exists():
        return []
    thr = max(0.05, min(0.95, float(threshold)))
    ff = ffmpeg_exe()
    vf = f"select='gt(scene,{thr:.2f})',showinfo"
    result = await run_cmd(
        [ff, "-hide_banner", "-i", video_path, "-vf", vf, "-an", "-f", "null", "-"],
        timeout=300,
    )
    if result.returncode != 0 and not result.stderr:
        return []

    raw_ts: list[float] = []
    for m in _PTS_TIME_RE.finditer(result.stderr or ""):
        try:
            t = float(m.group(1))
        except ValueError:
            continue
        if t <= 0.1:
            continue
        if duration > 0 and t >= max(0.0, duration - 0.2):
            continue
        if not raw_ts or (t - raw_ts[-1]) >= min_gap:
            raw_ts.append(round(t, 2))

    if len(raw_ts) <= max_scenes or max_scenes <= 0:
        return raw_ts

    # Uniformly downsample across full timeline so late UI transitions are kept
    step = (len(raw_ts) - 1) / float(max(1, max_scenes - 1))
    picked: list[float] = []
    for idx in range(max_scenes):
        t = raw_ts[min(len(raw_ts) - 1, int(round(idx * step)))]
        if not picked or t > picked[-1]:
            picked.append(t)
    return picked


async def extract_best_frame_near(
    video_path: str,
    t_sec: float,
    out_path: str,
    *,
    duration: float = 0.0,
    offsets: list[float] | None = None,
) -> tuple[bool, float]:
    """Try several nearby timestamps; keep the most informative frame. Returns (ok, chosen_t)."""
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    base = max(0.0, float(t_sec))
    if offsets is None:
        offsets = [0.6, 1.2, 0.0, 2.0, 2.8, -0.3, 3.8]
    max_t = max(0.0, duration - 0.35) if duration and duration > 0 else None

    best_score = -1.0
    best_t = base

    with tempfile.TemporaryDirectory(prefix="chronicum_frame_") as tmp:
        for off in offsets:
            t = base + off
            if t < 0:
                continue
            if max_t is not None:
                t = min(t, max_t)
            candidate = str(Path(tmp) / f"c_{abs(off):.2f}_{'p' if off >= 0 else 'm'}.jpg")
            ok = await extract_frame_at(video_path, t, candidate)
            if not ok:
                continue
            score = await asyncio.to_thread(score_frame_file, candidate)
            if score > best_score:
                best_score = score
                best_t = t
                Path(out_path).write_bytes(Path(candidate).read_bytes())

        if best_score < 0:
            t0 = base if max_t is None else min(base, max_t)
            ok = await extract_frame_at(video_path, t0, out_path)
            return ok, t0

    return Path(out_path).exists() and Path(out_path).stat().st_size > 0, best_t


async def extract_keyframes(
    video_path: str,
    out_dir: str,
    every_seconds: int = 15,
    max_frames: int = 40,
    duration_limit: float | None = None,
) -> list[str]:
    Path(out_dir).mkdir(parents=True, exist_ok=True)
    pattern = str(Path(out_dir) / "frame_%04d.jpg")
    ff = ffmpeg_exe()
    cmd = [ff, "-y"]
    if duration_limit and duration_limit > 0:
        cmd.extend(["-t", str(duration_limit)])
    cmd.extend(
        [
            "-i",
            video_path,
            "-vf",
            f"fps=1/{every_seconds}",
            "-frames:v",
            str(max_frames),
            pattern,
        ]
    )
    result = await run_cmd(cmd)
    paths = sorted(str(p) for p in Path(out_dir).glob("frame_*.jpg"))
    if paths:
        return paths

    log.warning("keyframes_ffmpeg_failed", stderr=(result.stderr or "")[:500])
    # OpenCV uniform sampling
    def _cv_keys() -> list[str]:
        import cv2

        cap = cv2.VideoCapture(video_path)
        if not cap.isOpened():
            return []
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 25)
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        if duration_limit and duration_limit > 0 and fps > 0:
            total = min(total, int(fps * duration_limit)) if total > 0 else int(fps * duration_limit)
        step = max(1, int(fps * every_seconds))
        out: list[str] = []
        i = 0
        frame_i = 0
        while frame_i < total and len(out) < max_frames:
            cap.set(cv2.CAP_PROP_POS_FRAMES, frame_i)
            ok, frame = cap.read()
            if ok and frame is not None:
                fp = str(Path(out_dir) / f"frame_{i:04d}.jpg")
                if cv2.imwrite(fp, frame):
                    out.append(fp)
                    i += 1
            frame_i += step
        cap.release()
        return out

    try:
        return await asyncio.to_thread(_cv_keys)
    except Exception as e:
        log.warning("keyframes_opencv_failed", error=str(e)[:300])
        return []

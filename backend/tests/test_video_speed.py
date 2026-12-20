"""One-pass frame extraction and parallel screen/speech reading."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import pipelines as pipelines_mod
from app.config import get_settings
from app.services import media


@pytest.mark.asyncio
async def test_one_pass_frames_match_seeked_frames(tmp_path: Path):
    import cv2
    import numpy as np

    video = tmp_path / "clip.mp4"
    subprocess.run(
        [media.ffmpeg_exe(), "-y", "-f", "lavfi", "-i", "testsrc=s=320x240:r=10:d=6",
         "-pix_fmt", "yuv420p", str(video)],
        check=True, capture_output=True,
    )
    times = [0.0, 0.4, 2.33, 3.5, 5.71, 50.0]
    targets = [(t, str(tmp_path / f"batch_{i}.jpg")) for i, t in enumerate(times)]

    ready = await media.extract_frames_at(str(video), targets)

    # The time past the end is left to the per-frame fallback
    assert ready == {p for _, p in targets[:-1]}
    for i, (t, path) in enumerate(targets[:-1]):
        single = str(tmp_path / f"single_{i}.jpg")
        assert await media.extract_frame_at(str(video), t, single)
        assert np.array_equal(cv2.imread(path), cv2.imread(single)), t


@pytest.mark.asyncio
async def test_one_pass_frames_bad_file_returns_nothing(tmp_path: Path):
    video = tmp_path / "bad.mp4"
    video.write_bytes(b"not a video")
    assert await media.extract_frames_at(str(video), [(1.0, str(tmp_path / "a.jpg"))]) == set()


def _patch_pipeline(monkeypatch, *, transcribe, atlas):
    async def fake_audio(vp):
        return vp

    async def fake_client(settings, session=None):
        return object()

    monkeypatch.setattr(pipelines_mod, "_extract_audio_safe", fake_audio)
    monkeypatch.setattr(pipelines_mod, "_whisper_client", fake_client)
    monkeypatch.setattr(pipelines_mod, "_transcribe_social_audio", transcribe)
    monkeypatch.setattr(pipelines_mod, "build_screen_atlas", atlas)


async def _run(tmp_path: Path):
    return await pipelines_mod._extract_video_pipeline(
        video_paths=[str(tmp_path / "v.mp4")], title="t", duration=10.0,
        source_type="instagram", stage="full", settings=get_settings(),
        atlas_dir=str(tmp_path / "atlas"), session=None,
    )


@pytest.mark.asyncio
async def test_screen_and_speech_run_at_the_same_time(tmp_path: Path, monkeypatch):
    atlas_started, speech_started = asyncio.Event(), asyncio.Event()

    async def transcribe(*a, **k):
        speech_started.set()
        await asyncio.wait_for(atlas_started.wait(), 5)
        return SimpleNamespace(audio_seconds=10.0), "речь", False

    async def atlas(*a, **k):
        atlas_started.set()
        await asyncio.wait_for(speech_started.wait(), 5)
        return []

    _patch_pipeline(monkeypatch, transcribe=transcribe, atlas=atlas)
    text, *_ = await _run(tmp_path)
    assert text == "речь"


@pytest.mark.asyncio
async def test_failed_speech_stops_screen_reading(tmp_path: Path, monkeypatch):
    cancelled = False

    async def transcribe(*a, **k):
        await asyncio.sleep(0)
        raise RuntimeError("groq down")

    async def atlas(*a, **k):
        nonlocal cancelled
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled = True
            raise

    _patch_pipeline(monkeypatch, transcribe=transcribe, atlas=atlas)
    with pytest.raises(RuntimeError, match="groq down"):
        await _run(tmp_path)
    assert cancelled

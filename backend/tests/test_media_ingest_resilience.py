from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app import pipelines as pipelines_mod
from app.pipelines import tiktok as tiktok_mod
from app.pipelines import youtube as yt_mod
from app.pipelines.media_bundle import MediaBundle
from app.services import media as media_mod
from app.services import screen_atlas as atlas_mod


def test_clean_ffmpeg_error_strips_banner():
    raw = (
        "ffmpeg version 7.1-essentials_build-www.gyan.dev Copyright (c) 2000-2024 the FFmpeg developers\n"
        "  built with gcc 14.2.0\n"
        "  configuration: --enable-gpl --enable-libmp3lame\n"
        "  libavutil      59. 39.100 / 59. 39.100\n"
        "Input #0, mov,mp4, from 'clip.mp4':\n"
        "  Duration: 00:12:02.10, start: 0.000000\n"
        "  Stream #0:0[0x1]: Video: hevc (hvc1)\n"
        "Stream map '0:a:0' matches no streams.\n"
        "Error opening output file chunk_%04d.mp3.\n"
    )
    cleaned = media_mod.clean_ffmpeg_error(raw)
    assert "ffmpeg version" not in cleaned
    assert "configuration:" not in cleaned
    assert "matches no streams" in cleaned
    assert "Error opening output file" in cleaned


async def test_split_audio_chunks_wav_fallback_on_direct_failure(tmp_path, monkeypatch):
    src = tmp_path / "weird.mp4"
    src.write_bytes(b"fake-media")
    out_dir = tmp_path / "chunks"
    calls: list[list[str]] = []

    async def _fake_run_cmd(args, timeout=600):
        calls.append(list(args))
        # Call 1: direct MP3 segment fails due to broken timestamps/codec
        if len(calls) == 1:
            return SimpleNamespace(
                returncode=1,
                stdout="",
                stderr="ffmpeg version 7.1\nInvalid data found when processing input\n",
            )
        # Call 2: PCM WAV normalization succeeds
        if "pcm_s16le" in args:
            Path(args[-1]).write_bytes(b"RIFF" + b"\x00" * 512)
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        # Call 3: WAV -> MP3 segment succeeds
        (out_dir / "chunk_0000.mp3").write_bytes(b"ID3" + b"\x00" * 256)
        (out_dir / "chunk_0001.mp3").write_bytes(b"ID3" + b"\x00" * 256)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(media_mod, "run_cmd", _fake_run_cmd)
    monkeypatch.setattr(media_mod, "has_audio_stream", AsyncMock(return_value=True))

    chunks = await media_mod.split_audio_chunks(str(src), str(out_dir), chunk_seconds=300)
    assert len(chunks) == 2
    assert len(calls) == 3
    assert "-hide_banner" in calls[0]
    assert "pcm_s16le" in calls[1]
    assert not (out_dir / "_normalized_audio.wav").exists()


async def test_split_audio_chunks_no_audio_raises_typed_error(tmp_path, monkeypatch):
    src = tmp_path / "silent.mp4"
    src.write_bytes(b"fake-video-only")
    out_dir = tmp_path / "chunks"

    async def _fake_run_cmd(args, timeout=600):
        return SimpleNamespace(
            returncode=1,
            stdout="",
            stderr="ffmpeg version 7.1\nStream map '0:a:0' matches no streams.\n",
        )

    monkeypatch.setattr(media_mod, "run_cmd", _fake_run_cmd)

    with pytest.raises(media_mod.NoAudioStreamError):
        await media_mod.split_audio_chunks(str(src), str(out_dir), chunk_seconds=300)


async def test_split_audio_chunks_error_has_no_banner(tmp_path, monkeypatch):
    src = tmp_path / "corrupt.mp4"
    src.write_bytes(b"corrupt")
    out_dir = tmp_path / "chunks"

    async def _fake_run_cmd(args, timeout=600):
        return SimpleNamespace(
            returncode=1,
            stdout="",
            stderr=(
                "ffmpeg version 7.1-essentials Copyright (c) 2000-2024\n"
                "  configuration: --enable-gpl\n"
                "Invalid data found when processing input\n"
            ),
        )

    monkeypatch.setattr(media_mod, "run_cmd", _fake_run_cmd)
    monkeypatch.setattr(media_mod, "has_audio_stream", AsyncMock(return_value=True))

    with pytest.raises(RuntimeError) as exc_info:
        await media_mod.split_audio_chunks(str(src), str(out_dir), chunk_seconds=300)
    msg = str(exc_info.value)
    assert "ffmpeg version" not in msg
    assert "Invalid data found" in msg


async def test_silent_video_skips_whisper_and_uses_visual_fallback(tmp_path, monkeypatch):
    video = tmp_path / "silent_demo.mp4"
    video.write_bytes(b"video-only-bytes")
    kf1 = tmp_path / "kf_001.jpg"
    kf1.write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 100)

    bundle = MediaBundle(
        title="UI Walkthrough",
        duration=45.0,
        video_paths=[str(video)],
        caption="Silent screen recording of Cursor workflow",
    )
    monkeypatch.setattr(pipelines_mod, "download_media_bundle", AsyncMock(return_value=bundle))

    transcribe_mock = AsyncMock(side_effect=AssertionError("Whisper must not run for silent video"))
    monkeypatch.setattr(
        pipelines_mod,
        "_whisper_client",
        AsyncMock(return_value=SimpleNamespace(transcribe=transcribe_mock)),
    )
    monkeypatch.setattr(
        pipelines_mod,
        "extract_audio",
        AsyncMock(side_effect=media_mod.NoAudioStreamError("no audio")),
    )
    monkeypatch.setattr(pipelines_mod, "build_screen_atlas", AsyncMock(return_value=[]))
    monkeypatch.setattr(pipelines_mod, "extract_keyframes", AsyncMock(return_value=[str(kf1)]))
    monkeypatch.setattr(pipelines_mod, "ocr_frames", AsyncMock(return_value="Cursor Agent Rules"))
    monkeypatch.setattr(
        "app.ai.vision.describe_image",
        AsyncMock(return_value="IDE window showing custom agent rules panel"),
    )

    text, title, dur, audio_sec, media_path = await pipelines_mod.extract_text_for_material(
        source_type="tiktok",
        source_url="https://www.tiktok.com/@demo/video/1234567890",
        file_path=None,
        note_text=None,
        stage="full",
        settings=SimpleNamespace(video_preview_threshold_min=10, video_preview_fraction=0.15),
    )

    assert title == "UI Walkthrough"
    assert dur == 45.0
    assert audio_sec == 0.0
    assert media_path == str(video)
    assert "Silent screen recording of Cursor workflow" in text
    assert "Cursor Agent Rules" in text
    assert "[Visual analysis]" in text
    assert "IDE window showing custom agent rules panel" in text
    assert transcribe_mock.await_count == 0


async def test_whisper_400_no_audio_stream_falls_back_cleanly(tmp_path, monkeypatch):
    video = tmp_path / "muted.mp4"
    video.write_bytes(b"video-bytes")
    kf1 = tmp_path / "kf_001.jpg"
    kf1.write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 100)

    bundle = MediaBundle(
        title="Muted Reel",
        duration=30.0,
        video_paths=[str(video)],
        caption="Useful Docker command cheat sheet",
    )
    monkeypatch.setattr(pipelines_mod, "download_media_bundle", AsyncMock(return_value=bundle))

    err_400 = RuntimeError(
        "Error code: 400 - {'error': {'message': 'no audio track found in file', 'code': 'no_audio_stream'}}"
    )
    monkeypatch.setattr(
        pipelines_mod,
        "_whisper_client",
        AsyncMock(return_value=SimpleNamespace(transcribe=AsyncMock(side_effect=err_400))),
    )
    monkeypatch.setattr(pipelines_mod, "extract_audio", AsyncMock(return_value=str(video)))
    monkeypatch.setattr(pipelines_mod, "build_screen_atlas", AsyncMock(return_value=[]))
    monkeypatch.setattr(pipelines_mod, "extract_keyframes", AsyncMock(return_value=[str(kf1)]))
    monkeypatch.setattr(pipelines_mod, "ocr_frames", AsyncMock(return_value="docker compose up -d"))
    monkeypatch.setattr("app.ai.vision.describe_image", AsyncMock(return_value=""))

    text, title, dur, audio_sec, _ = await pipelines_mod.extract_text_for_material(
        source_type="tiktok",
        source_url="https://www.tiktok.com/@demo/video/9876543210",
        file_path=None,
        note_text=None,
        stage="full",
        settings=SimpleNamespace(video_preview_threshold_min=10, video_preview_fraction=0.15),
    )

    assert title == "Muted Reel"
    assert audio_sec == 0.0
    assert "Useful Docker command cheat sheet" in text
    assert "docker compose up -d" in text


async def test_tiktok_photo_carousel_uses_tikwm_and_skips_ytdlp(tmp_path, monkeypatch):
    slide1 = tmp_path / "tt_photo_01.jpg"
    slide2 = tmp_path / "tt_photo_02.jpg"
    slide1.write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 600)
    slide2.write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 600)

    monkeypatch.setattr(yt_mod, "ensure_storage", lambda: tmp_path)
    monkeypatch.setattr(
        yt_mod,
        "_ytdlp_bundle",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("yt-dlp must not run for /photo/ when TikWM succeeds")),
    )
    monkeypatch.setattr(
        tiktok_mod,
        "download_tiktok_images",
        lambda url, out_dir, cookies_file="": MediaBundle(
            title="Top GitHub repos",
            duration=0.0,
            image_paths=[str(slide1), str(slide2)],
            caption="Самые популярные репозитории на GitHub",
        ),
    )

    bundle = await yt_mod.download_media_bundle(
        "https://www.tiktok.com/@github_radar/photo/7618152284073086229",
        label="tiktok",
    )

    assert not bundle.has_video
    assert len(bundle.image_paths) == 2
    assert bundle.title == "Top GitHub repos"
    assert "GitHub" in bundle.caption


async def test_tiktok_video_missing_audio_upgrades_via_tikwm(tmp_path, monkeypatch):
    yt_video = tmp_path / "yt_video_only.mp4"
    yt_video.write_bytes(b"hevc-no-audio")
    tw_video = tmp_path / "tikwm_muxed.mp4"
    tw_video.write_bytes(b"h264-plus-aac")

    monkeypatch.setattr(yt_mod, "ensure_storage", lambda: tmp_path)
    monkeypatch.setattr(
        yt_mod,
        "_ytdlp_bundle",
        lambda *_a, **_kw: MediaBundle(
            title="Clip",
            duration=120.0,
            video_paths=[str(yt_video)],
            caption="Original caption",
        ),
    )
    monkeypatch.setattr(
        yt_mod,
        "_sync_probe_has_audio",
        lambda p: p == str(tw_video),
    )
    calls = []

    def fake_tikwm(url, out_dir, want_video=True, **_kw):
        calls.append(url)
        if len(calls) == 1:
            raise RuntimeError("tikwm temporarily down")
        return MediaBundle(title="TikWM Clip", duration=120.0, video_paths=[str(tw_video)], caption="")

    monkeypatch.setattr(tiktok_mod, "download_tiktok_tikwm", fake_tikwm)

    bundle = await yt_mod.download_media_bundle(
        "https://www.tiktok.com/@sapargalikz/video/7704862806654323976",
        label="tiktok",
    )

    assert bundle.video_paths == [str(tw_video)]
    assert bundle.caption == "Original caption"


def test_ytdlp_opts_detects_bundled_ffmpeg_location(tmp_path, monkeypatch):
    fake_ffmpeg = tmp_path / "ffmpeg-win-v7.1.exe"
    fake_ffmpeg.write_bytes(b"MZ")

    monkeypatch.setattr("shutil.which", lambda _name: None)
    monkeypatch.setattr(media_mod, "ffmpeg_exe", lambda: str(fake_ffmpeg))

    opts = yt_mod._ytdlp_opts(tmp_path)
    assert opts["ffmpeg_location"] == str(fake_ffmpeg)
    assert opts["format"] == "bv*+ba/b[acodec!=none]/b"


async def test_screen_atlas_skips_audio_only_file(tmp_path, monkeypatch):
    audio_only = tmp_path / "photo_music.mp3"
    audio_only.write_bytes(b"ID3" + b"\x00" * 100)

    extract_spy = AsyncMock(side_effect=AssertionError("extract_frame_at must not run on .mp3"))
    monkeypatch.setattr(atlas_mod, "extract_frame_at", extract_spy)

    frames = await atlas_mod.build_screen_atlas(str(audio_only), str(tmp_path / "atlas"), duration=30.0)
    assert frames == []
    assert extract_spy.await_count == 0

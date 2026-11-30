"""Deterministic real media fixture generator for Phase 5 L2 (zero Mock, zero GPU/ComfyUI)."""

from __future__ import annotations

import json
import math
import sys
from fractions import Fraction
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw

_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

from l2_common import (
    FFMPEG_EXE,
    FIXTURES_DIR,
    run_subprocess_logged,
    sha256_file,
    write_pcm16_wav,
)


def encode_synthetic_mp4_via_ffmpeg(
    out_path: Path,
    *,
    width: int,
    height: int,
    fps_expr: str,
    num_frames: int,
    base_rgb: tuple[int, int, int] = (35, 80, 140),
    accent_rgb: tuple[int, int, int] = (230, 160, 45),
    shot_tag: int = 1,
) -> Path:
    """Create deterministic colored geometric non-black frames and encode via local ffmpeg.exe libx264."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    raw_dir = out_path.parent / f"_raw_{out_path.stem}"
    raw_dir.mkdir(parents=True, exist_ok=True)
    try:
        top_limit = int(height * 0.50)
        for idx in range(num_frames):
            img = Image.new("RGB", (width, height), (25, 35, 65))
            draw = ImageDraw.Draw(img)
            # Top half: vibrant non-black colored backdrop + moving marker per frame and shot_tag
            r = (base_rgb[0] + shot_tag * 17 + idx * 2) % 200 + 30
            g = (base_rgb[1] + shot_tag * 29 + idx * 3) % 180 + 40
            b = (base_rgb[2] + shot_tag * 11) % 180 + 40
            draw.rectangle([0, 0, width, top_limit], fill=(r, g, b))
            box_w = max(24, width // 10)
            box_h = max(20, height // 8)
            x0 = int((width - box_w) * ((idx + shot_tag * 3) % max(1, num_frames)) / max(1, num_frames))
            y0 = int(height * 0.14)
            draw.rectangle([x0, y0, x0 + box_w, y0 + box_h], fill=accent_rgb, outline=(255, 255, 255), width=2)
            # Bottom half intentionally kept uniform calm dark slate (25, 35, 65) so burned white subtitles stand out cleanly.
            img.save(raw_dir / f"f_{idx:04d}.png", format="PNG")

        cmd = [
            str(FFMPEG_EXE),
            "-y",
            "-v",
            "error",
            "-framerate",
            fps_expr,
            "-i",
            str(raw_dir / "f_%04d.png"),
            "-c:v",
            "libx264",
            "-crf",
            "18",
            "-preset",
            "fast",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            str(out_path),
        ]
        res = run_subprocess_logged(cmd, timeout=120)
        if res["returncode"] != 0:
            raise RuntimeError(f"ffmpeg synthetic encode failed for {out_path}: {res['stderr']}")
    finally:
        for p in raw_dir.glob("*"):
            p.unlink(missing_ok=True)
        raw_dir.rmdir()
    return out_path


def make_sine_wave(duration_s: float, freq_hz: float = 440.0, amp: float = 0.35, sample_rate: int = 44100) -> np.ndarray:
    n = int(round(duration_s * sample_rate))
    t = np.arange(n, dtype=np.float64) / sample_rate
    # Smooth 15ms fade in/out to avoid click artifacts while keeping signal steady across core window
    fade = min(int(0.015 * sample_rate), max(1, n // 10))
    env = np.ones(n, dtype=np.float64)
    if fade > 0 and n > 2 * fade:
        env[:fade] = np.linspace(0.0, 1.0, fade)
        env[-fade:] = np.linspace(1.0, 0.0, fade)
    sig = amp * (0.75 * np.sin(2.0 * math.pi * freq_hz * t) + 0.25 * np.sin(2.0 * math.pi * (freq_hz * 1.5) * t)) * env
    return sig.astype(np.float32)


def generate_all_fixtures(force: bool = False) -> dict[str, Any]:
    FIXTURES_DIR.mkdir(parents=True, exist_ok=True)
    vids_dir = FIXTURES_DIR / "videos"
    auds_dir = FIXTURES_DIR / "audios"
    vids_dir.mkdir(exist_ok=True)
    auds_dir.mkdir(exist_ok=True)

    specs_video = [
        ("vid_832x480_16fps_16f.mp4", 832, 480, "16", 16, (40, 110, 175), 1),
        ("vid_832x480_16fps_33f.mp4", 832, 480, "16", 33, (40, 110, 175), 2),
        ("vid_832x480_16fps_33f_b.mp4", 832, 480, "16", 33, (140, 75, 50), 3),
        ("vid_832x480_16fps_25f.mp4", 832, 480, "16", 25, (60, 130, 90), 4),
        ("vid_832x480_16fps_41f.mp4", 832, 480, "16", 41, (115, 70, 165), 5),
        ("vid_832x480_16fps_65f.mp4", 832, 480, "16", 65, (50, 120, 140), 6),
        ("vid_832x480_16fps_81f.mp4", 832, 480, "16", 81, (85, 95, 160), 7),
        ("vid_832x480_ntsc_24_120f.mp4", 832, 480, "24000/1001", 120, (35, 130, 120), 8),
        ("vid_832x480_ntsc_30_300f.mp4", 832, 480, "30000/1001", 300, (125, 90, 45), 9),
        ("vid_320x240_16fps_17f.mp4", 320, 240, "16", 17, (50, 100, 180), 10),
        ("vid_320x240_16fps_49f_a.mp4", 320, 240, "16", 49, (50, 110, 170), 11),
        ("vid_320x240_16fps_49f_b.mp4", 320, 240, "16", 49, (155, 85, 55), 12),
    ]
    for fname, w, h, fps_s, nf, rgb, tag in specs_video:
        target = vids_dir / fname
        if force or not target.is_file():
            encode_synthetic_mp4_via_ffmpeg(target, width=w, height=h, fps_expr=fps_s, num_frames=nf, base_rgb=rgb, shot_tag=tag)

    # Audio fixtures
    wav_specs = [
        ("wav_mono_1450ms.wav", make_sine_wave(1.45, 440.0, 0.35), 44100, 1),
        ("wav_mono_1000ms.wav", make_sine_wave(1.00, 523.25, 0.35), 44100, 1),
        ("wav_mono_1800ms.wav", make_sine_wave(1.80, 659.25, 0.35), 44100, 1),
        ("wav_mono_2800ms.wav", make_sine_wave(2.80, 392.0, 0.35), 44100, 1),
        ("wav_mono_10500ms.wav", make_sine_wave(10.50, 330.0, 0.35), 44100, 1),
        ("wav_bad_short_50ms.wav", make_sine_wave(0.05, 440.0, 0.35), 44100, 1),
        ("wav_silent_zeros.wav", np.zeros(int(1.40 * 44100), dtype=np.float32), 44100, 1),
        ("wav_weak_rms001.wav", make_sine_wave(1.40, 440.0, 0.001 / 0.559, 44100), 44100, 1),
    ]
    for fname, samples, sr, ch in wav_specs:
        target = auds_dir / fname
        if force or not target.is_file():
            write_pcm16_wav(target, samples, sample_rate=sr, channels=ch)

    # Stereo WAV
    stereo_wav = auds_dir / "wav_bad_stereo.wav"
    if force or not stereo_wav.is_file():
        mono = make_sine_wave(1.0, 440.0, 0.35)
        stereo = np.column_stack([mono, mono]).reshape(-1)
        write_pcm16_wav(stereo_wav, stereo, sample_rate=44100, channels=2)

    # 0-byte and corrupt WAVs
    zero_wav = auds_dir / "wav_bad_0bytes.wav"
    if force or not zero_wav.is_file():
        zero_wav.write_bytes(b"")

    corrupt_wav = auds_dir / "wav_bad_corrupt.wav"
    if force or not corrupt_wav.is_file():
        corrupt_wav.write_bytes(b"NOT_A_RIFF_WAVE_CORRUPT_HEADER_DATA_" * 4)

    # Audio-only MP4 (no video stream) via ffmpeg
    audio_only_mp4 = vids_dir / "vid_no_video_audio_only.mp4"
    if force or not audio_only_mp4.is_file():
        res = run_subprocess_logged(
            [
                str(FFMPEG_EXE),
                "-y",
                "-v",
                "error",
                "-i",
                str(auds_dir / "wav_mono_1000ms.wav"),
                "-c:a",
                "aac",
                "-b:a",
                "128k",
                str(audio_only_mp4),
            ]
        )
        if res["returncode"] != 0:
            raise RuntimeError(f"audio_only_mp4 gen failed: {res['stderr']}")

    # Corrupt MP4 (truncated/garbage header)
    corrupt_mp4 = vids_dir / "vid_corrupt_header.mp4"
    if force or not corrupt_mp4.is_file():
        corrupt_mp4.write_bytes(b"\x00\x00\x00\x18ftypBAD0_CORRUPTED_STREAM_BYTES" * 8)

    # Record deterministic fixture inventory + SHA256
    inventory: dict[str, Any] = {"videos": {}, "audios": {}, "total_bytes": 0}
    for sub in ("videos", "audios"):
        for f in sorted((FIXTURES_DIR / sub).glob("*")):
            if f.is_file():
                sz = f.stat().st_size
                inventory[sub][f.name] = {"path": str(f), "bytes": sz, "sha256": sha256_file(f)}
                inventory["total_bytes"] += sz
    (FIXTURES_DIR / "fixtures_manifest.json").write_text(
        json.dumps(inventory, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return inventory


if __name__ == "__main__":
    inv = generate_all_fixtures()
    print(f"Generated L2 fixtures: videos={len(inv['videos'])}, audios={len(inv['audios'])}, total_bytes={inv['total_bytes']}")

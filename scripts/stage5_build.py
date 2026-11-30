#!/usr/bin/env python3
"""Stage 5: offline voiceover, SRT and burned-in subtitle mux (开发者调试专用).

仅开发者调试使用；正式流程请使用 `video_factory.py` 与 `enhance_final.py`。
Uses only the Python environment bundled with the local ComfyUI portable
installation (Pillow, numpy) plus FFmpeg/FFprobe and Windows SAPI.
No PyAV dependency, no network, no third-party install, no overwrite of existing files.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import uuid
import wave
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path

import numpy as np
from PIL import Image, ImageFont

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import video_factory as vf


def now_iso() -> str:
    return vf.now_iso()


def sha256_file(path: Path) -> str:
    return vf.sha256_file(path)


def log_event(log_path: Path, event: str, **fields) -> None:
    vf.log_event(log_path, event, **fields)


def read_wav_mono16(path: Path) -> tuple[np.ndarray, int]:
    return vf.read_wav_mono16(path)


def probe_video(path: Path) -> dict:
    return vf.probe_video(path)


def format_srt_time(seconds: float) -> str:
    return vf.format_srt_time(seconds)


def split_narration(text: str) -> list[str]:
    return vf.split_narration(text)


def build_cues(text: str, audio_duration: float) -> list[dict]:
    return vf.build_cues(text, audio_duration)


def write_srt(cues: list[dict], path: Path) -> None:
    vf.write_srt(cues, path)


def choose_font(font_path: Path, size: int) -> ImageFont.FreeTypeFont:
    return vf.choose_font(font_path, size)


def draw_subtitle(image: Image.Image, text: str, font_path: Path, base_size: int) -> Image.Image:
    return vf.draw_subtitle(image, text, font_path, base_size)


def run_tts(tts_script: Path, narration_path: Path, wav_path: Path, voice: str, rate: int) -> str:
    command = [
        "powershell.exe",
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(tts_script),
        "-TextFile",
        str(narration_path),
        "-OutputWav",
        str(wav_path),
        "-Voice",
        voice,
        "-Rate",
        str(rate),
    ]
    result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
    if result.returncode != 0:
        raise RuntimeError(f"TTS failed ({result.returncode}): {result.stderr.strip() or result.stdout.strip()}")
    if not wav_path.is_file() or wav_path.stat().st_size == 0:
        raise RuntimeError("TTS reported success but WAV was not created")
    return (result.stdout or "").strip()


def main() -> int:
    vf.configure_utf8_stdio()
    parser = argparse.ArgumentParser(
        description="Stage 5 single-shot builder [仅开发者调试使用，正式流程请使用 enhance_final.py / video_factory.py]"
    )
    parser.add_argument("--source", required=True)
    parser.add_argument("--narration", required=True)
    parser.add_argument("--out-dir", required=True)
    parser.add_argument("--temp-dir", required=True)
    parser.add_argument("--voice", default=vf.DEFAULT_VOICE)
    parser.add_argument("--rate", type=int, default=2)
    parser.add_argument("--font", default=str(vf.DEFAULT_FONT))
    args = parser.parse_args()

    source = Path(args.source)
    narration_path = Path(args.narration)
    out_dir = Path(args.out_dir)
    temp_dir = Path(args.temp_dir)
    font_path = Path(args.font)
    tts_script = Path(__file__).with_name("stage5_synthesize.ps1")

    for path in (source, narration_path, tts_script):
        if not path.is_file():
            raise FileNotFoundError(path)
    for directory in (out_dir, temp_dir):
        if not directory.is_dir():
            raise FileNotFoundError(directory)

    srt_path = out_dir / "final.srt"
    mp4_path = out_dir / "final_with_voice_subs.mp4"
    result_path = out_dir / "build_result.json"
    wav_path = temp_dir / "voice.wav"
    preview_path = temp_dir / "preview_cue1.png"
    log_path = temp_dir / "build_log.jsonl"

    for path in (srt_path, mp4_path, result_path, wav_path, preview_path, log_path):
        if path.exists():
            raise FileExistsError(f"Refusing to overwrite: {path}")

    ffmpeg = vf.find_ffmpeg()
    vf.find_ffprobe()
    log_event(log_path, "start", source=str(source), narration=str(narration_path), output=str(mp4_path))

    narration = narration_path.read_text(encoding="utf-8").strip()
    if not narration:
        raise ValueError("Narration is empty")

    log_event(log_path, "tts_start", voice=args.voice, rate=args.rate)
    tts_stdout = run_tts(tts_script, narration_path, wav_path, args.voice, args.rate)
    log_event(log_path, "tts_done", wav=str(wav_path), bytes=wav_path.stat().st_size, stdout=tts_stdout)

    audio, sample_rate = read_wav_mono16(wav_path)
    audio_duration = len(audio) / sample_rate if sample_rate else 0.0
    if audio_duration <= 0.1:
        raise ValueError("TTS audio is too short")
    in_audio_64 = audio.astype(np.float64)
    in_rms = float(math.sqrt(float(np.mean(in_audio_64 * in_audio_64)))) if in_audio_64.size else 0.0
    in_peak = float(np.max(np.abs(in_audio_64))) if in_audio_64.size else 0.0
    if in_rms < 0.005 or in_peak < 0.05:
        raise ValueError(f"Input TTS audio looks silent (rms={in_rms}, peak={in_peak})")

    video_info = probe_video(source)
    fps: Fraction = video_info["fps"]
    fps_float = float(fps)
    width, height = video_info["width"], video_info["height"]
    final_duration = max(video_info["duration"], audio_duration + 0.5)
    target_frames = max(1, int(math.ceil(final_duration * fps_float - 1e-9)))
    final_duration = target_frames / fps_float

    cues = build_cues(narration, audio_duration)
    vf.validate_cues(cues, audio_duration, "stage5")
    log_event(
        log_path,
        "timing",
        video_duration=round(video_info["duration"], 6),
        audio_duration=round(audio_duration, 6),
        final_duration=round(final_duration, 6),
        target_frames=target_frames,
        fps=str(fps),
        cues=cues,
    )

    preview_index = max(0, min(target_frames - 1, int(((cues[0]["start"] + cues[0]["end"]) / 2) * fps_float)))
    font_size = max(22, int(height * 0.07))
    target_samples = int(round(final_duration * sample_rate))
    if len(audio) < target_samples:
        audio = np.pad(audio, (0, target_samples - len(audio)))
    else:
        audio = audio[:target_samples]

    stamp = f"{os.getpid()}_{uuid.uuid4().hex[:8]}"
    stage_dir = out_dir / f".staging_stage5_{stamp}"
    stage_dir.mkdir(parents=True, exist_ok=False)
    padded_wav = temp_dir / f"voice_padded_{stamp}.wav"
    stage_srt = stage_dir / "final.srt"
    stage_mp4 = stage_dir / "final_with_voice_subs.mp4"
    stage_result = stage_dir / "build_result.json"
    fps_arg = f"{fps.numerator}/{fps.denominator}" if isinstance(fps, Fraction) and fps.denominator != 1 else str(int(fps) if isinstance(fps, Fraction) else fps)

    dec_proc: subprocess.Popen | None = None
    enc_proc: subprocess.Popen | None = None
    try:
        write_srt(cues, stage_srt)
        pcm16 = np.clip(np.round(audio * 32768.0), -32768, 32767).astype("<i2")
        with wave.open(str(padded_wav), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sample_rate)
            wf.writeframes(pcm16.tobytes())

        dec_proc = subprocess.Popen(
            [str(ffmpeg), "-v", "error", "-i", str(source), "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        enc_proc = subprocess.Popen(
            [
                str(ffmpeg),
                "-y",
                "-v",
                "error",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "rgb24",
                "-s",
                f"{width}x{height}",
                "-r",
                fps_arg,
                "-i",
                "pipe:0",
                "-i",
                str(padded_wav),
                "-frames:v",
                str(target_frames),
                "-c:v",
                "libx264",
                "-crf",
                "18",
                "-preset",
                "medium",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-ac",
                "1",
                "-movflags",
                "+faststart",
                str(stage_mp4),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        assert dec_proc.stdout is not None and enc_proc.stdin is not None
        frame_bytes = width * height * 3
        overlay_cache: dict[str, Image.Image] = {}
        last_image: Image.Image | None = None
        source_eof = False
        try:
            for index in range(target_frames):
                if not source_eof:
                    raw_frame = vf._read_exact(dec_proc.stdout, frame_bytes)
                    if len(raw_frame) == frame_bytes:
                        image = Image.frombytes("RGB", (width, height), raw_frame)
                        last_image = image
                    else:
                        source_eof = True
                        if last_image is None:
                            raise RuntimeError("Source video has no decodable frames")
                        image = last_image.copy()
                else:
                    assert last_image is not None
                    image = last_image.copy()

                timestamp = index / fps_float
                active = next((cue for cue in cues if cue["start"] <= timestamp <= cue["end"]), None)
                if active is not None:
                    sub_text = active["text"]
                    overlay = overlay_cache.get(sub_text)
                    if overlay is None:
                        overlay = vf.render_subtitle_overlay((width, height), sub_text, font_path, font_size)
                        overlay_cache[sub_text] = overlay
                    image = Image.alpha_composite(image.convert("RGBA"), overlay).convert("RGB")

                if index == preview_index:
                    image.save(preview_path, format="PNG")
                enc_proc.stdin.write(image.tobytes())
            enc_proc.stdin.close()
        finally:
            if dec_proc.stdout is not None:
                dec_proc.stdout.close()

        dec_stderr, enc_stderr = vf._drain_pipes_and_wait((dec_proc, 60), (enc_proc, 180))
        dec_rc = dec_proc.returncode
        enc_rc = enc_proc.returncode
        if dec_rc != 0:
            raise RuntimeError(f"FFmpeg decode failed ({dec_rc}): {dec_stderr.strip()}")
        if enc_rc != 0:
            raise RuntimeError(f"FFmpeg encode failed ({enc_rc}): {enc_stderr.strip()}")

        a_stats = vf.audio_stats(stage_mp4)
        if a_stats["rms"] < 0.005 or a_stats["peak"] < 0.05:
            raise ValueError(f"Output audio looks silent (rms={a_stats['rms']}, peak={a_stats['peak']})")
        meta = vf._run_ffprobe_json(
            ["-show_entries", "stream=codec_type,codec_name,sample_rate", "-show_entries", "format=duration", str(stage_mp4)]
        )
        v_codec = ""
        a_codec = ""
        for st in meta.get("streams") or []:
            if st.get("codec_type") == "video" and not v_codec:
                v_codec = str(st.get("codec_name") or "")
            elif st.get("codec_type") == "audio" and not a_codec:
                a_codec = str(st.get("codec_name") or "")
        output_duration = float((meta.get("format") or {}).get("duration") or a_stats["duration"] or 0.0)

        result = {
            "status": "ok",
            "created_at": now_iso(),
            "source": str(source),
            "source_video_duration": video_info["duration"],
            "narration": narration,
            "voice": args.voice,
            "speech_rate": args.rate,
            "tts_wav": str(wav_path),
            "tts_wav_bytes": wav_path.stat().st_size,
            "audio_duration": audio_duration,
            "final_duration": output_duration,
            "fps": str(fps),
            "width": width,
            "height": height,
            "video_codec": v_codec,
            "audio_codec": a_codec,
            "audio_sample_rate": a_stats["sample_rate"],
            "audio_rms": a_stats["rms"],
            "audio_peak": a_stats["peak"],
            "audio_samples": a_stats["samples"],
            "srt": str(srt_path),
            "mp4": str(mp4_path),
            "mp4_bytes": stage_mp4.stat().st_size,
            "mp4_sha256": sha256_file(stage_mp4),
            "preview": str(preview_path),
            "cues": cues,
        }
        vf.write_json(stage_result, result)
        for p in (srt_path, mp4_path, result_path):
            if p.exists():
                raise FileExistsError(f"Refusing to overwrite: {p}")
        os.replace(stage_srt, srt_path)
        os.replace(stage_mp4, mp4_path)
        os.replace(stage_result, result_path)
        shutil.rmtree(stage_dir, ignore_errors=True)
        log_event(log_path, "done", result=result)
        print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
        return 0
    except BaseException:
        vf.terminate_and_kill_process(dec_proc, term_timeout=2.0, kill_timeout=2.0)
        vf.terminate_and_kill_process(enc_proc, term_timeout=2.0, kill_timeout=2.0)
        shutil.rmtree(stage_dir, ignore_errors=True)
        raise
    finally:
        for p in (dec_proc, enc_proc):
            if p is not None:
                vf.close_handles_independently(getattr(p, "stdin", None), getattr(p, "stdout", None), getattr(p, "stderr", None))
        try:
            padded_wav.unlink(missing_ok=True)
        except OSError:
            pass


if __name__ == "__main__":
    try:
        with vf._sigbreak_to_keyboard_interrupt():
            raise SystemExit(main())
    except KeyboardInterrupt:
        print("ERROR: Interrupted by user", file=sys.stderr)
        raise SystemExit(130)
    except Exception as exc:
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        raise

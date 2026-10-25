#!/usr/bin/env python3
"""Stage 5: offline voiceover, SRT and burned-in subtitle mux.

Uses only the Python environment bundled with the local ComfyUI portable
installation (PyAV, Pillow, numpy) plus Windows SAPI for speech synthesis.
No network, no third-party install, no overwrite of existing files.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import wave
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path

import av
import numpy as np
from PIL import Image, ImageDraw, ImageFont


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(8 * 1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def log_event(log_path: Path, event: str, **fields) -> None:
    record = {"time": now_iso(), "event": event, **fields}
    with log_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
    print(json.dumps(record, ensure_ascii=False), flush=True)


def read_wav_mono16(path: Path) -> tuple[np.ndarray, int]:
    with wave.open(str(path), "rb") as wf:
        channels = wf.getnchannels()
        sample_width = wf.getsampwidth()
        sample_rate = wf.getframerate()
        frames = wf.getnframes()
        raw = wf.readframes(frames)
    if channels != 1 or sample_width != 2:
        raise ValueError(f"Expected mono 16-bit WAV, got channels={channels}, width={sample_width}")
    audio = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    return audio, sample_rate


def probe_video(path: Path) -> dict:
    with av.open(str(path)) as container:
        stream = container.streams.video[0]
        fps = stream.average_rate or stream.guessed_rate
        if fps is None:
            raise ValueError("Cannot determine source frame rate")
        if container.duration is not None:
            duration = float(container.duration / av.time_base)
        elif stream.duration is not None:
            duration = float(stream.duration * stream.time_base)
        else:
            duration = 0.0
        return {
            "width": stream.width,
            "height": stream.height,
            "fps": fps,
            "duration": duration,
            "codec": stream.codec_context.name,
        }


def format_srt_time(seconds: float) -> str:
    milliseconds = int(round(max(0.0, seconds) * 1000))
    hours, remainder = divmod(milliseconds, 3600_000)
    minutes, remainder = divmod(remainder, 60_000)
    secs, millis = divmod(remainder, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


def split_narration(text: str) -> list[str]:
    parts = [p.strip() for p in re.split(r"[，。！？；、\s]+", text) if p.strip()]
    return parts or [text.strip()]


def build_cues(text: str, audio_duration: float) -> list[dict]:
    segments = split_narration(text)
    total_chars = sum(max(1, len(s)) for s in segments)
    start = 0.08
    end_limit = max(start + 0.2, audio_duration - 0.08)
    span = end_limit - start
    cues: list[dict] = []
    cursor = start
    for index, segment in enumerate(segments):
        share = span * max(1, len(segment)) / total_chars
        cue_end = cursor + share
        if index == len(segments) - 1:
            cue_end = end_limit
        cues.append({"start": cursor, "end": max(cursor + 0.05, cue_end), "text": segment})
        cursor = cue_end
    return cues


def write_srt(cues: list[dict], path: Path) -> None:
    lines: list[str] = []
    for index, cue in enumerate(cues, start=1):
        lines.append(str(index))
        lines.append(f"{format_srt_time(cue['start'])} --> {format_srt_time(cue['end'])}")
        lines.append(cue["text"])
        lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")


def choose_font(font_path: Path, size: int) -> ImageFont.FreeTypeFont:
    candidates = [font_path, Path(r"C:\Windows\Fonts\msyh.ttc"), Path(r"C:\Windows\Fonts\simhei.ttf")]
    for candidate in candidates:
        if candidate.is_file():
            try:
                return ImageFont.truetype(str(candidate), size, index=0)
            except OSError:
                continue
    raise FileNotFoundError("No usable Chinese TrueType font found")


def draw_subtitle(image: Image.Image, text: str, font_path: Path, base_size: int) -> Image.Image:
    width, height = image.size
    rgba = image.convert("RGBA")
    overlay = Image.new("RGBA", rgba.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    size = base_size
    font = choose_font(font_path, size)
    while True:
        bbox = draw.textbbox((0, 0), text, font=font, stroke_width=1)
        text_width = bbox[2] - bbox[0]
        if text_width <= width * 0.88 or size <= 16:
            break
        size -= 2
        font = choose_font(font_path, size)
    text_width = bbox[2] - bbox[0]
    text_height = bbox[3] - bbox[1]
    x = (width - text_width) // 2 - bbox[0]
    y = int(height * 0.84) - text_height // 2 - bbox[1]
    pad_x, pad_y = 14, 8
    draw.rounded_rectangle(
        [x + bbox[0] - pad_x, y + bbox[1] - pad_y, x + bbox[2] + pad_x, y + bbox[3] + pad_y],
        radius=8,
        fill=(0, 0, 0, 155),
    )
    draw.text(
        (x, y),
        text,
        font=font,
        fill=(255, 255, 255, 255),
        stroke_width=1,
        stroke_fill=(0, 0, 0, 255),
    )
    return Image.alpha_composite(rgba, overlay).convert("RGB")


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
    result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if result.returncode != 0:
        raise RuntimeError(f"TTS failed ({result.returncode}): {result.stderr.strip() or result.stdout.strip()}")
    if not wav_path.is_file():
        raise RuntimeError("TTS reported success but WAV was not created")
    return (result.stdout or "").strip()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", required=True)
    parser.add_argument("--narration", required=True)
    parser.add_argument("--out-dir", required=True)
    parser.add_argument("--temp-dir", required=True)
    parser.add_argument("--voice", default="Microsoft Huihui Desktop")
    parser.add_argument("--rate", type=int, default=2)
    parser.add_argument("--font", default=r"C:\Windows\Fonts\msyhbd.ttc")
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

    log_event(log_path, "start", source=str(source), narration=str(narration_path), output=str(mp4_path))

    narration = narration_path.read_text(encoding="utf-8").strip()
    if not narration:
        raise ValueError("Narration is empty")

    log_event(log_path, "tts_start", voice=args.voice, rate=args.rate)
    tts_stdout = run_tts(tts_script, narration_path, wav_path, args.voice, args.rate)
    log_event(log_path, "tts_done", wav=str(wav_path), bytes=wav_path.stat().st_size, stdout=tts_stdout)

    audio, sample_rate = read_wav_mono16(wav_path)
    audio_duration = len(audio) / sample_rate
    if audio_duration <= 0.1:
        raise ValueError("TTS audio is too short")

    video_info = probe_video(source)
    fps: Fraction = video_info["fps"]
    fps_float = float(fps)
    width, height = video_info["width"], video_info["height"]
    final_duration = max(video_info["duration"], audio_duration + 0.5)
    target_frames = max(1, int(math.ceil(final_duration * fps_float - 1e-9)))
    final_duration = target_frames / fps_float

    cues = build_cues(narration, audio_duration)
    write_srt(cues, srt_path)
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

    container = av.open(str(mp4_path), mode="w", format="mp4")
    try:
        video_out = container.add_stream("libx264", rate=fps)
        video_out.width = width
        video_out.height = height
        video_out.pix_fmt = "yuv420p"
        video_out.options = {"crf": "18", "preset": "medium"}

        audio_out = container.add_stream("aac", rate=sample_rate)
        audio_out.layout = "mono"
        audio_out.bit_rate = 192_000

        source_container = av.open(str(source))
        try:
            frame_iterator = source_container.decode(video=0)
            last_image: Image.Image | None = None
            for index in range(target_frames):
                try:
                    frame = next(frame_iterator)
                    image = frame.to_image().convert("RGB")
                    last_image = image
                except StopIteration:
                    if last_image is None:
                        raise RuntimeError("Source video has no decodable frames")
                    image = last_image.copy()

                timestamp = index / fps_float
                active = next((cue for cue in cues if cue["start"] <= timestamp <= cue["end"]), None)
                if active is not None:
                    image = draw_subtitle(image, active["text"], font_path, font_size)

                if index == preview_index:
                    image.save(preview_path, format="PNG")

                out_frame = av.VideoFrame.from_image(image)
                out_frame.pts = index
                out_frame.time_base = Fraction(1, 1) / fps
                for packet in video_out.encode(out_frame):
                    container.mux(packet)
        finally:
            source_container.close()

        for packet in video_out.encode():
            container.mux(packet)

        target_samples = int(round(final_duration * sample_rate))
        if len(audio) < target_samples:
            audio = np.pad(audio, (0, target_samples - len(audio)))
        else:
            audio = audio[:target_samples]

        for start in range(0, len(audio), 1024):
            chunk = audio[start : start + 1024]
            if len(chunk) < 1024:
                chunk = np.pad(chunk, (0, 1024 - len(chunk)))
            audio_frame = av.AudioFrame.from_ndarray(
                chunk.reshape(1, -1).astype(np.float32),
                format="fltp",
                layout="mono",
            )
            audio_frame.sample_rate = sample_rate
            audio_frame.pts = start
            audio_frame.time_base = Fraction(1, sample_rate)
            for packet in audio_out.encode(audio_frame):
                container.mux(packet)
        for packet in audio_out.encode():
            container.mux(packet)
    finally:
        container.close()

    with av.open(str(mp4_path)) as output:
        video_stream = output.streams.video[0]
        audio_stream = output.streams.audio[0]
        output_duration = float(output.duration / av.time_base) if output.duration is not None else 0.0
        audio_rms = 0.0
        audio_peak = 0.0
        audio_samples = 0
        audio_sum_squares = 0.0
        for audio_frame in output.decode(audio=0):
            samples = audio_frame.to_ndarray().astype(np.float64)
            if samples.size:
                audio_samples += samples.size
                audio_sum_squares += float(np.sum(samples * samples))
                audio_peak = max(audio_peak, float(np.max(np.abs(samples))))
        if audio_samples:
            audio_rms = float(np.sqrt(audio_sum_squares / audio_samples))
        if audio_rms < 0.005 or audio_peak < 0.05:
            raise ValueError(f"Output audio looks silent (rms={audio_rms}, peak={audio_peak})")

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
        "video_codec": video_stream.codec_context.name,
        "audio_codec": audio_stream.codec_context.name,
        "audio_sample_rate": audio_stream.sample_rate,
        "audio_rms": audio_rms,
        "audio_peak": audio_peak,
        "audio_samples": audio_samples,
        "srt": str(srt_path),
        "mp4": str(mp4_path),
        "mp4_bytes": mp4_path.stat().st_size,
        "mp4_sha256": sha256_file(mp4_path),
        "preview": str(preview_path),
        "cues": cues,
    }
    result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    log_event(log_path, "done", result=result)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        raise

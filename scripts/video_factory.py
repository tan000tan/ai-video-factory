#!/usr/bin/env python3
"""Local AI video factory: project -> ComfyUI shots -> voice/SRT -> final MP4.

Designed for the portable ComfyUI environment on this machine. It uses only
already-installed packages (PyAV, Pillow, numpy) plus Windows SAPI and a local
FFmpeg binary. No cloud API is called.

Safety rules:
- every run gets a new output directory; existing files are never overwritten;
- ComfyUI is started offline on a free localhost port and stopped afterwards;
- models and custom nodes are not downloaded or installed by this script;
- failures leave partial artifacts in place for inspection.

Subcommands:
  validate  --project PATH
  doctor    [--project PATH]
  run       --project PATH --out-dir PATH --temp-dir PATH
  resume    --project PATH --out-dir PATH --temp-dir NEW_PATH

`resume` reuses verified raw clips already present in an existing output
directory, generates only missing clips, recomposes all shots into a new
`shots_resume_*` directory, and writes the final files if they are absent.
It never overwrites an existing final, manifest, or raw clip.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.request
import wave
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path
from typing import Any

import av
import numpy as np
from PIL import Image, ImageDraw, ImageFont

ROOT = Path(r"D:\AI视频工厂")
PORTABLE = ROOT / "tools" / "ComfyUI_windows_portable"
EMBEDDED_PYTHON = PORTABLE / "python_embeded" / "python.exe"
COMFY_MAIN = PORTABLE / "ComfyUI" / "main.py"
SAPI_SCRIPT = ROOT / "scripts" / "stage5_synthesize.ps1"
DEFAULT_FONT = Path(r"C:\Windows\Fonts\msyhbd.ttc")
TOOLS_DIR = ROOT / "tools"
MODEL_DIRS = {
    "diffusion_models": ("wan2.1_t2v_1.3B_fp16.safetensors",),
    "text_encoders": ("umt5_xxl_fp8_e4m3fn_scaled.safetensors",),
    "vae": ("wan_2.1_vae.safetensors",),
}


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(8 * 1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def write_json(path: Path, obj: Any) -> None:
    if path.exists():
        raise FileExistsError(f"Refusing to overwrite: {path}")
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def log_event(log_path: Path, event: str, **fields: Any) -> None:
    record = {"time": now_iso(), "event": event, **fields}
    with log_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
    print(json.dumps(record, ensure_ascii=False), flush=True)


# ---------------------------------------------------------------------------
# Project validation


def _fail(message: str) -> None:
    raise ValueError(message)


def normalize_project(raw: dict, project_path: Path) -> dict:
    if not isinstance(raw, dict):
        _fail("project root must be an object")
    project_id = str(raw.get("project_id", "")).strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", project_id):
        _fail("project_id must match [A-Za-z0-9_-]{1,64}")
    title = str(raw.get("title", "")).strip()
    if not title:
        _fail("title is required")
    resolution = raw.get("resolution", [640, 368])
    if (
        not isinstance(resolution, list)
        or len(resolution) != 2
        or not all(isinstance(v, int) and v > 0 for v in resolution)
    ):
        _fail("resolution must be [width, height] positive integers")
    width, height = resolution
    if width % 16 or height % 16:
        _fail("resolution width/height must be multiples of 16 for EmptyHunyuanLatentVideo")
    fps = raw.get("fps", 16)
    if not isinstance(fps, int) or not 1 <= fps <= 60:
        _fail("fps must be an integer 1..60")
    voice = str(raw.get("voice", "Microsoft Huihui Desktop"))
    speech_rate = raw.get("speech_rate", 2)
    if not isinstance(speech_rate, int) or not -10 <= speech_rate <= 10:
        _fail("speech_rate must be an integer -10..10")
    font = str(raw.get("subtitle_font", DEFAULT_FONT))
    shots = raw.get("shots")
    if not isinstance(shots, list) or not shots:
        _fail("shots must be a non-empty array")
    normalized = []
    seen = set()
    for i, shot in enumerate(shots):
        if not isinstance(shot, dict):
            _fail(f"shots[{i}] must be an object")
        sid = str(shot.get("id", "")).strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", sid):
            _fail(f"shots[{i}].id must match [A-Za-z0-9_-]{{1,64}}")
        if sid in seen:
            _fail(f"duplicate shot id: {sid}")
        seen.add(sid)
        prompt = str(shot.get("prompt", "")).strip()
        if not prompt:
            _fail(f"shot {sid}: prompt is required")
        negative = str(shot.get("negative_prompt", "blurry, low quality, distorted, extra limbs, flickering, watermark, text")).strip()
        narration = str(shot.get("narration", "")).strip()
        subtitle = str(shot.get("subtitle", narration)).strip()
        if not narration:
            _fail(f"shot {sid}: narration is required")
        if not subtitle:
            _fail(f"shot {sid}: subtitle is required")
        num_frames = shot.get("num_frames", 33)
        if not isinstance(num_frames, int) or num_frames < 9 or num_frames > 161 or num_frames % 4 != 1:
            _fail(f"shot {sid}: num_frames must be 4n+1 in 9..161")
        steps = shot.get("steps", 20)
        if not isinstance(steps, int) or not 1 <= steps <= 60:
            _fail(f"shot {sid}: steps must be 1..60")
        cfg = shot.get("cfg", 6.0)
        if not isinstance(cfg, (int, float)) or not 0 <= float(cfg) <= 30:
            _fail(f"shot {sid}: cfg must be 0..30")
        seed = shot.get("seed", 12345 + i)
        if not isinstance(seed, int) or not 0 <= seed <= 2**32 - 1:
            _fail(f"shot {sid}: seed must be a uint32")
        sampler = str(shot.get("sampler", "uni_pc"))
        scheduler = str(shot.get("scheduler", "simple"))
        shift = shot.get("shift", 8.0)
        if not isinstance(shift, (int, float)) or not 0 < float(shift) <= 20:
            _fail(f"shot {sid}: shift must be >0 and <=20")
        tail = shot.get("tail_padding", 0.3)
        if not isinstance(tail, (int, float)) or not 0 <= float(tail) <= 3:
            _fail(f"shot {sid}: tail_padding must be 0..3 seconds")
        normalized.append(
            {
                "id": sid,
                "prompt": prompt,
                "negative_prompt": negative,
                "narration": narration,
                "subtitle": subtitle,
                "num_frames": num_frames,
                "steps": steps,
                "cfg": float(cfg),
                "seed": seed,
                "sampler": sampler,
                "scheduler": scheduler,
                "shift": float(shift),
                "tail_padding": float(tail),
            }
        )
    return {
        "schema_version": 1,
        "project_id": project_id,
        "title": title,
        "source_project": str(project_path),
        "resolution": [width, height],
        "fps": fps,
        "voice": voice,
        "speech_rate": speech_rate,
        "subtitle_font": font,
        "shots": normalized,
    }


def load_project(path: Path) -> dict:
    if not path.is_file():
        raise FileNotFoundError(path)
    raw = json.loads(path.read_text(encoding="utf-8"))
    return normalize_project(raw, path)


# ---------------------------------------------------------------------------
# Media helpers


def read_wav_mono16(path: Path) -> tuple[np.ndarray, int]:
    with wave.open(str(path), "rb") as wf:
        channels = wf.getnchannels()
        sample_width = wf.getsampwidth()
        sample_rate = wf.getframerate()
        frames = wf.getnframes()
        raw = wf.readframes(frames)
    if channels != 1 or sample_width != 2:
        raise ValueError(f"Expected mono 16-bit WAV, got channels={channels}, width={sample_width}")
    return np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0, sample_rate


def probe_video(path: Path) -> dict:
    with av.open(str(path)) as container:
        if not container.streams.video:
            raise ValueError(f"No video stream: {path}")
        stream = container.streams.video[0]
        fps = stream.average_rate or stream.guessed_rate
        if fps is None:
            raise ValueError(f"Cannot determine frame rate: {path}")
        if stream.duration is not None:
            duration = float(stream.duration * stream.time_base)
        elif container.duration is not None:
            duration = float(container.duration / av.time_base)
        else:
            duration = 0.0
        return {
            "width": stream.width,
            "height": stream.height,
            "fps": fps,
            "duration": duration,
            "codec": stream.codec_context.name,
            "time_base": str(stream.time_base),
            "stream_frames": stream.frames,
        }


def count_video_frames(path: Path) -> int:
    with av.open(str(path)) as container:
        return sum(1 for _ in container.decode(video=0))


def audio_stats(path: Path) -> dict:
    with av.open(str(path)) as container:
        if not container.streams.audio:
            raise ValueError(f"No audio stream: {path}")
        stream = container.streams.audio[0]
        samples = 0
        sum_squares = 0.0
        peak = 0.0
        for frame in container.decode(audio=0):
            arr = frame.to_ndarray().astype(np.float64)
            if arr.size:
                samples += arr.size
                sum_squares += float(np.sum(arr * arr))
                peak = max(peak, float(np.max(np.abs(arr))))
        return {
            "samples": samples,
            "sample_rate": stream.sample_rate,
            "duration": samples / stream.sample_rate if stream.sample_rate else 0.0,
            "rms": math.sqrt(sum_squares / samples) if samples else 0.0,
            "peak": peak,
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


def next_valid_frame_count(raw_frames: int) -> int:
    """Smallest 4n+1 value >= raw_frames and >= 9."""
    frames = max(9, int(raw_frames))
    while frames % 4 != 1:
        frames += 1
    return frames


def effective_frames_for_audio(audio_duration: float, tail_padding: float, fps: int) -> dict:
    """Compute the smallest legal clip length that covers voice plus padding.

    The frame count is the model-facing value; it must be 4n+1 in 9..161.
    A too-long narration is rejected before any GPU work. The caller must reuse
    the same WAV for composition instead of running TTS a second time.
    """
    if not math.isfinite(audio_duration) or audio_duration <= 0.1:
        raise ValueError(f"TTS audio duration is invalid: {audio_duration!r}")
    if not math.isfinite(float(tail_padding)) or float(tail_padding) < 0:
        raise ValueError(f"tail_padding is invalid: {tail_padding!r}")
    fps_float = float(fps)
    if fps_float <= 0:
        raise ValueError(f"fps is invalid: {fps!r}")
    required_duration = float(audio_duration) + float(tail_padding)
    raw_frames = max(9, int(math.ceil(required_duration * fps_float - 1e-9)))
    frames = next_valid_frame_count(raw_frames)
    if frames > 161:
        raise ValueError(
            f"narration needs {frames} frames at {fps} fps, above the 161-frame limit; "
            "split this narration into shorter shots instead of truncating it"
        )
    return {
        "audio_duration": float(audio_duration),
        "tail_padding": float(tail_padding),
        "required_duration": required_duration,
        "target_duration": frames / fps_float,
        "raw_frames": raw_frames,
        "effective_num_frames": frames,
    }


def validate_cues(cues: list[dict], audio_duration: float, shot_id: str) -> None:
    if not cues:
        raise ValueError(f"no subtitle cues for {shot_id}")
    previous_end = -1.0
    for index, cue in enumerate(cues):
        start = float(cue["start"])
        end = float(cue["end"])
        text = str(cue["text"])
        if not text.strip():
            raise ValueError(f"empty subtitle cue {index + 1} for {shot_id}")
        if start < 0 or end <= start:
            raise ValueError(f"invalid subtitle timing for {shot_id}: {cue}")
        if start + 1e-6 < previous_end:
            raise ValueError(f"subtitle cues overlap for {shot_id}: {cue}")
        if end > audio_duration + 1e-3:
            raise ValueError(
                f"subtitle cue {index + 1} for {shot_id} ends at {end:.6f}s, "
                f"after audio {audio_duration:.6f}s"
            )
        previous_end = end


def write_srt(cues: list[dict], path: Path) -> None:
    if path.exists():
        raise FileExistsError(f"Refusing to overwrite: {path}")
    lines: list[str] = []
    for index, cue in enumerate(cues, start=1):
        lines.extend(
            [
                str(index),
                f"{format_srt_time(cue['start'])} --> {format_srt_time(cue['end'])}",
                cue["text"],
                "",
            ]
        )
    path.write_text("\n".join(lines), encoding="utf-8")


def choose_font(font_path: Path, size: int) -> ImageFont.FreeTypeFont:
    for candidate in (font_path, Path(r"C:\Windows\Fonts\msyh.ttc"), Path(r"C:\Windows\Fonts\simhei.ttf")):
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
    bbox = draw.textbbox((0, 0), text, font=font, stroke_width=1)
    while True:
        bbox = draw.textbbox((0, 0), text, font=font, stroke_width=1)
        if bbox[2] - bbox[0] <= width * 0.88 or size <= 16:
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


# ---------------------------------------------------------------------------
# ComfyUI server and API


def http_json(url: str, data: dict | None = None, timeout: int = 30) -> Any:
    body = None
    headers = {}
    if data is not None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def server_health(port: int, timeout: float = 2.0) -> dict | None:
    try:
        return http_json(f"http://127.0.0.1:{port}/system_stats", timeout=timeout)
    except Exception:
        return None


def port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.5)
        return sock.connect_ex(("127.0.0.1", port)) != 0


def find_port() -> int:
    for port in range(8188, 8210):
        if port_free(port):
            return port
    raise RuntimeError("No free localhost port in 8188..8209")


def start_comfy(port: int, clips_dir: Path, temp_dir: Path) -> tuple[subprocess.Popen, Any, Any]:
    if not EMBEDDED_PYTHON.is_file() or not COMFY_MAIN.is_file():
        raise FileNotFoundError("ComfyUI portable python/main.py not found")
    stdout_path = temp_dir / "comfyui.stdout.log"
    stderr_path = temp_dir / "comfyui.stderr.log"
    for p in (stdout_path, stderr_path):
        if p.exists():
            raise FileExistsError(f"Refusing to overwrite: {p}")
    stdout = stdout_path.open("w", encoding="utf-8")
    stderr = stderr_path.open("w", encoding="utf-8")
    cmd = [
        str(EMBEDDED_PYTHON),
        "-s",
        str(COMFY_MAIN),
        "--windows-standalone-build",
        "--disable-auto-launch",
        "--offline",
        "--listen",
        "127.0.0.1",
        "--port",
        str(port),
        "--output-directory",
        str(clips_dir),
    ]
    creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    proc = subprocess.Popen(
        cmd,
        cwd=str(PORTABLE),
        stdout=stdout,
        stderr=stderr,
        creationflags=creationflags,
    )
    deadline = time.time() + 180
    while time.time() < deadline:
        if proc.poll() is not None:
            stderr.flush()
            tail = stderr_path.read_text(encoding="utf-8", errors="replace")[-4000:]
            raise RuntimeError(f"ComfyUI exited early ({proc.returncode}):\n{tail}")
        health = server_health(port)
        if health is not None:
            return proc, stdout, stderr
        time.sleep(2)
    proc.terminate()
    raise TimeoutError("ComfyUI did not become ready within 180 seconds")


def stop_comfy(proc: subprocess.Popen | None, stdout: Any, stderr: Any) -> None:
    if proc is not None and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)
    for handle in (stdout, stderr):
        try:
            handle.close()
        except Exception:
            pass


def check_models(port: int) -> dict:
    result = {}
    for folder, expected in MODEL_DIRS.items():
        url = f"http://127.0.0.1:{port}/models/{folder}"
        try:
            names = http_json(url)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                result[folder] = {"checked": False, "reason": "endpoint 404"}
                continue
            raise
        if not isinstance(names, list):
            raise RuntimeError(f"Unexpected /models/{folder} response: {type(names).__name__}")
        missing = [name for name in expected if name not in names]
        if missing:
            raise FileNotFoundError(f"Missing models in {folder}: {missing}; available={names}")
        result[folder] = {"checked": True, "available": names}
    return result


def shot_cache_key(project: dict, shot: dict) -> str:
    """Fingerprint all parameters that change the generated clip.

    The key is embedded in new ComfyUI filenames so a cached clip cannot be
    reused when the prompt or any sampling parameter changes. Legacy clips
    without a key remain readable for backward compatibility.
    """
    payload = {
        "prompt": shot["prompt"],
        "negative_prompt": shot["negative_prompt"],
        "resolution": project["resolution"],
        "fps": project["fps"],
        "seed": shot["seed"],
        "num_frames": shot["num_frames"],
        "steps": shot["steps"],
        "cfg": shot["cfg"],
        "sampler": shot["sampler"],
        "scheduler": shot["scheduler"],
        "shift": shot["shift"],
        "models": {name: list(names) for name, names in MODEL_DIRS.items()},
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def build_workflow(project: dict, shot: dict) -> dict:
    width, height = project["resolution"]
    prefix = f"shot_{shot['id']}_{shot['seed']}_{shot['num_frames']}f_{shot_cache_key(project, shot)}"
    return {
        "37": {"class_type": "UNETLoader", "inputs": {"unet_name": MODEL_DIRS["diffusion_models"][0], "weight_dtype": "default"}},
        "38": {"class_type": "CLIPLoader", "inputs": {"clip_name": MODEL_DIRS["text_encoders"][0], "type": "wan", "device": "default"}},
        "39": {"class_type": "VAELoader", "inputs": {"vae_name": MODEL_DIRS["vae"][0]}},
        "40": {"class_type": "EmptyHunyuanLatentVideo", "inputs": {"width": width, "height": height, "length": shot["num_frames"], "batch_size": 1}},
        "6": {"class_type": "CLIPTextEncode", "inputs": {"text": shot["prompt"], "clip": ["38", 0]}},
        "7": {"class_type": "CLIPTextEncode", "inputs": {"text": shot["negative_prompt"], "clip": ["38", 0]}},
        "48": {"class_type": "ModelSamplingSD3", "inputs": {"model": ["37", 0], "shift": shot["shift"]}},
        "3": {
            "class_type": "KSampler",
            "inputs": {
                "model": ["48", 0],
                "positive": ["6", 0],
                "negative": ["7", 0],
                "latent_image": ["40", 0],
                "seed": shot["seed"],
                "steps": shot["steps"],
                "cfg": shot["cfg"],
                "sampler_name": shot["sampler"],
                "scheduler": shot["scheduler"],
                "denoise": 1.0,
            },
        },
        "8": {"class_type": "VAEDecode", "inputs": {"samples": ["3", 0], "vae": ["39", 0]}},
        "49": {"class_type": "CreateVideo", "inputs": {"images": ["8", 0], "fps": float(project["fps"])}},
        "50": {"class_type": "SaveVideo", "inputs": {"video": ["49", 0], "filename_prefix": prefix, "format": "auto", "codec": "auto"}},
    }


def generate_clip(port: int, project: dict, shot: dict, clips_dir: Path, temp_dir: Path, timeout: int) -> dict:
    shot_temp = temp_dir / f"shot_{shot['id']}"
    shot_temp.mkdir(parents=True, exist_ok=False)
    workflow = build_workflow(project, shot)
    request_path = shot_temp / "request.json"
    write_json(request_path, workflow)
    response = http_json(
        f"http://127.0.0.1:{port}/prompt",
        {"prompt": workflow, "client_id": f"factory_{project['project_id']}_{shot['id']}"},
        timeout=60,
    )
    if response.get("node_errors"):
        raise RuntimeError(f"ComfyUI node errors: {response['node_errors']}")
    prompt_id = response.get("prompt_id")
    if not prompt_id:
        raise RuntimeError(f"No prompt_id in response: {response}")
    write_json(shot_temp / "submit_response.json", response)
    log_event(temp_dir / "run_log.jsonl", "clip_submitted", shot=shot["id"], prompt_id=prompt_id)
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            history = http_json(f"http://127.0.0.1:{port}/history/{prompt_id}", timeout=30)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                time.sleep(2)
                continue
            raise
        if prompt_id in history:
            entry = history[prompt_id]
            status = entry.get("status", {})
            if status.get("status_str") == "error":
                raise RuntimeError(f"ComfyUI generation failed: {json.dumps(status, ensure_ascii=False)}")
            if status.get("completed"):
                write_json(shot_temp / "history.json", entry)
                outputs = entry.get("outputs", {})
                for node_output in outputs.values():
                    for item in node_output.get("images", []) or node_output.get("videos", []):
                        filename = item.get("filename")
                        subfolder = item.get("subfolder", "")
                        if not filename:
                            continue
                        candidate = (clips_dir / subfolder / filename).resolve()
                        try:
                            candidate.relative_to(clips_dir.resolve())
                        except ValueError as exc:
                            raise RuntimeError(f"ComfyUI returned path outside clips dir: {candidate}") from exc
                        for _ in range(20):
                            if candidate.is_file() and candidate.stat().st_size > 0:
                                info = probe_video(candidate)
                                frames = count_video_frames(candidate)
                                if frames != shot["num_frames"]:
                                    raise RuntimeError(
                                        f"generated clip frame mismatch for {shot['id']}: "
                                        f"{frames} != {shot['num_frames']}"
                                    )
                                log_event(temp_dir / "run_log.jsonl", "clip_done", shot=shot["id"], path=str(candidate), frames=frames, **{k: str(v) for k, v in info.items()})
                                return {
                                    "shot_id": shot["id"],
                                    "path": str(candidate),
                                    "bytes": candidate.stat().st_size,
                                    "sha256": sha256_file(candidate),
                                    "probe": {k: str(v) for k, v in info.items()},
                                    "frames": frames,
                                    "requested_num_frames": int(shot.get("requested_num_frames", shot["num_frames"])),
                                    "effective_num_frames": int(shot["num_frames"]),
                                    "cache_key": shot_cache_key(project, shot),
                                    "prompt_id": prompt_id,
                                }
                            time.sleep(0.5)
                        raise RuntimeError(f"Output listed but missing: {candidate}")
                raise RuntimeError(f"No video output found in history: {json.dumps(outputs, ensure_ascii=False)[:1000]}")
        time.sleep(2)
    raise TimeoutError(f"ComfyUI generation exceeded {timeout} seconds for {shot['id']}")


# ---------------------------------------------------------------------------
# TTS and shot composition


def run_tts(narration_path: Path, wav_path: Path, voice: str, rate: int) -> str:
    if wav_path.exists():
        raise FileExistsError(f"Refusing to overwrite: {wav_path}")
    cmd = [
        "powershell.exe",
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(SAPI_SCRIPT),
        "-TextFile",
        str(narration_path),
        "-OutputWav",
        str(wav_path),
        "-Voice",
        voice,
        "-Rate",
        str(rate),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if result.returncode != 0:
        raise RuntimeError(f"TTS failed ({result.returncode}): {result.stderr.strip() or result.stdout.strip()}")
    if not wav_path.is_file() or wav_path.stat().st_size == 0:
        raise RuntimeError("TTS reported success but WAV was not created")
    return (result.stdout or "").strip()


def prepare_shot_audio(shot: dict, project: dict, audio_root: Path) -> dict:
    """Synthesize one shot's WAV once and compute its legal frame count."""
    shot_dir = audio_root / f"shot_{shot['id']}"
    shot_dir.mkdir(parents=True, exist_ok=False)
    narration_path = shot_dir / "narration.txt"
    wav_path = shot_dir / "voice.wav"
    narration_path.write_text(shot["narration"] + "\n", encoding="utf-8")
    tts_stdout = run_tts(narration_path, wav_path, project["voice"], project["speech_rate"])
    audio, sample_rate = read_wav_mono16(wav_path)
    audio_duration = len(audio) / sample_rate if sample_rate else 0.0
    plan = effective_frames_for_audio(audio_duration, shot["tail_padding"], project["fps"])
    return {
        "shot_id": shot["id"],
        "narration": str(narration_path),
        "wav": str(wav_path),
        "wav_bytes": wav_path.stat().st_size,
        "sample_rate": sample_rate,
        "tts_stdout": tts_stdout,
        "requested_num_frames": shot["num_frames"],
        **plan,
    }


def prepare_project_audio(project: dict, temp_dir: Path, log_path: Path) -> dict[str, dict]:
    """Run TTS for every shot before ComfyUI starts; each WAV is used once."""
    audio_root = temp_dir / "audio"
    audio_root.mkdir(parents=True, exist_ok=False)
    prepared: dict[str, dict] = {}
    for shot in project["shots"]:
        entry = prepare_shot_audio(shot, project, audio_root)
        prepared[shot["id"]] = entry
        log_event(
            log_path,
            "audio_prepared",
            shot=shot["id"],
            requested_num_frames=entry["requested_num_frames"],
            effective_num_frames=entry["effective_num_frames"],
            audio_duration=entry["audio_duration"],
            tail_padding=entry["tail_padding"],
            target_duration=entry["target_duration"],
            target_frames=entry["effective_num_frames"],
            source="new_tts",
            wav=entry["wav"],
        )
    return prepared


def runtime_shots(project: dict, prepared: dict[str, dict]) -> list[dict]:
    """Return shot copies with requested and effective frame counts kept apart."""
    shots: list[dict] = []
    for shot in project["shots"]:
        audio = prepared[shot["id"]]
        runtime = dict(shot)
        runtime["requested_num_frames"] = shot["num_frames"]
        runtime["num_frames"] = audio["effective_num_frames"]
        runtime["effective_num_frames"] = audio["effective_num_frames"]
        runtime["audio_duration"] = audio["audio_duration"]
        runtime["target_duration"] = audio["target_duration"]
        runtime["wav"] = audio["wav"]
        shots.append(runtime)
    return shots


def compose_shot(source: Path, shot: dict, project: dict, out_dir: Path, temp_dir: Path, prepared_audio: dict) -> dict:
    shot_dir = out_dir / f"shot_{shot['id']}"
    shot_temp = temp_dir / f"shot_{shot['id']}"
    shot_dir.mkdir(parents=True, exist_ok=False)
    shot_temp.mkdir(parents=True, exist_ok=True)
    wav_path = Path(prepared_audio["wav"])
    audio_duration = float(prepared_audio["audio_duration"])
    audio, sample_rate = read_wav_mono16(wav_path)
    if audio_duration <= 0.1:
        raise ValueError(f"TTS audio too short for {shot['id']}: {audio_duration}")
    video_info = probe_video(source)
    fps_float = float(project["fps"])
    if abs(float(video_info["fps"]) - fps_float) > 0.01:
        raise ValueError(f"Source fps mismatch for {shot['id']}: {video_info['fps']} != {fps_float}")
    fps = Fraction(project["fps"], 1)
    width, height = video_info["width"], video_info["height"]
    target_frames = int(shot["num_frames"])
    expected_frames = int(prepared_audio["effective_num_frames"])
    if target_frames != expected_frames:
        raise ValueError(
            f"effective frame count mismatch for {shot['id']}: {target_frames} != {expected_frames}"
        )
    target_duration = target_frames / fps_float
    final_duration = target_duration
    if audio_duration > final_duration + 1e-6:
        raise ValueError(
            f"audio {audio_duration:.6f}s is longer than the {final_duration:.6f}s video for {shot['id']}"
        )
    source_frames = count_video_frames(source)
    if source_frames < target_frames:
        raise RuntimeError(
            f"source frames {source_frames} < required {target_frames} for {shot['id']}; "
            "refusing to duplicate the last frame"
        )
    cues = build_cues(shot["subtitle"], audio_duration)
    validate_cues(cues, audio_duration, shot["id"])
    srt_path = shot_dir / "shot.srt"
    write_srt(cues, srt_path)
    mp4_path = shot_dir / "shot_with_voice_subs.mp4"
    preview_path = shot_temp / "preview.png"
    for p in (mp4_path, preview_path):
        if p.exists():
            raise FileExistsError(f"Refusing to overwrite: {p}")
    preview_index = max(0, min(target_frames - 1, int(((cues[0]["start"] + cues[0]["end"]) / 2) * fps_float)))
    font_size = max(22, int(height * 0.07))
    subtitle_font = Path(project["subtitle_font"])
    log_event(
        temp_dir / "run_log.jsonl",
        "compose_start",
        shot=shot["id"],
        source=str(source),
        audio_duration=audio_duration,
        source_frames=source_frames,
        target_frames=target_frames,
    )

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
            for index in range(target_frames):
                try:
                    frame = next(frame_iterator)
                except StopIteration as exc:
                    raise RuntimeError(
                        f"source frames {source_frames} < required {target_frames} for {shot['id']}; "
                        "refusing to duplicate the last frame"
                    ) from exc
                image = frame.to_image().convert("RGB")
                timestamp = index / fps_float
                active = next((cue for cue in cues if cue["start"] <= timestamp <= cue["end"]), None)
                if active is not None:
                    image = draw_subtitle(image, active["text"], subtitle_font, font_size)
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
        if len(audio) > target_samples:
            raise ValueError(
                f"refusing to truncate audio for {shot['id']}: "
                f"{len(audio)} samples > {target_samples} target samples"
            )
        if len(audio) < target_samples:
            audio = np.pad(audio, (0, target_samples - len(audio)))
        for start in range(0, len(audio), 1024):
            chunk = audio[start : start + 1024]
            if len(chunk) < 1024:
                chunk = np.pad(chunk, (0, 1024 - len(chunk)))
            audio_frame = av.AudioFrame.from_ndarray(chunk.reshape(1, -1).astype(np.float32), format="fltp", layout="mono")
            audio_frame.sample_rate = sample_rate
            audio_frame.pts = start
            audio_frame.time_base = Fraction(1, sample_rate)
            for packet in audio_out.encode(audio_frame):
                container.mux(packet)
        for packet in audio_out.encode():
            container.mux(packet)
    finally:
        container.close()

    a_stats = audio_stats(mp4_path)
    frames = count_video_frames(mp4_path)
    if a_stats["rms"] < 0.005 or a_stats["peak"] < 0.05:
        raise ValueError(f"Output audio looks silent for {shot['id']}: {a_stats}")
    if frames != target_frames:
        raise ValueError(f"Frame count mismatch for {shot['id']}: {frames} != {target_frames}")
    result = {
        "shot_id": shot["id"],
        "source": str(source),
        "source_duration": video_info["duration"],
        "mp4": str(mp4_path),
        "mp4_bytes": mp4_path.stat().st_size,
        "mp4_sha256": sha256_file(mp4_path),
        "srt": str(srt_path),
        "wav": str(wav_path),
        "wav_bytes": wav_path.stat().st_size,
        "requested_num_frames": int(prepared_audio["requested_num_frames"]),
        "effective_num_frames": int(prepared_audio["effective_num_frames"]),
        "audio_duration": audio_duration,
        "tail_padding": float(shot["tail_padding"]),
        "fps": int(project["fps"]),
        "target_duration": target_duration,
        "target_frames": target_frames,
        "source_frames": source_frames,
        "output_duration": final_duration,
        "container_duration": a_stats["duration"],
        "output_frames": frames,
        "audio_samples": a_stats["samples"],
        "audio_rms": a_stats["rms"],
        "audio_peak": a_stats["peak"],
        "wav_reused": True,
        "freeze_policy": "reject_source_shortage",
        "cues": cues,
        "preview": str(preview_path),
        "tts_stdout": prepared_audio.get("tts_stdout", ""),
    }
    write_json(shot_dir / "result.json", result)
    log_event(temp_dir / "run_log.jsonl", "compose_done", shot=shot["id"], **{k: v for k, v in result.items() if k not in ("cues", "tts_stdout")})
    return result


# ---------------------------------------------------------------------------
# Final concatenation


def find_ffmpeg() -> Path:
    candidates = sorted((TOOLS_DIR / "ffmpeg").glob("**/ffmpeg.exe")) if (TOOLS_DIR / "ffmpeg").is_dir() else []
    if candidates:
        return candidates[0]
    raise FileNotFoundError("ffmpeg.exe not found under tools/ffmpeg; install it locally first")


def validate_final_timeline(path: Path, expected_frames: int, expected_duration: float, fps: int) -> dict:
    """Decode the final file and enforce a continuous CFR timeline plus audio sanity.

    This gate intentionally rejects a file that merely exists: frame count,
    first PTS, every frame interval, duration and audio presence are checked.
    Black/duplicate-frame counts are reported as warnings, not hard failures.
    """
    if expected_frames <= 0 or fps <= 0:
        raise ValueError("expected_frames and fps must be positive")
    frame_pts: list[float] = []
    black_frames = 0
    duplicate_runs = 0
    current_dup_run = 0
    previous_digest: str | None = None
    with av.open(str(path)) as container:
        if not container.streams.video:
            raise ValueError(f"No video stream in final: {path}")
        vstream = container.streams.video[0]
        stream_duration = float(vstream.duration * vstream.time_base) if vstream.duration is not None else None
        for frame in container.decode(video=0):
            if frame.pts is None:
                raise ValueError("Final video contains a frame without PTS")
            frame_pts.append(float(frame.pts * frame.time_base))
            arr = frame.to_ndarray(format="rgb24")
            if float(arr.mean()) < 8.0 and float(arr.std()) < 3.0:
                black_frames += 1
            digest = hashlib.sha256(arr[::8, ::8].tobytes()).hexdigest()
            if digest == previous_digest:
                current_dup_run += 1
                duplicate_runs = max(duplicate_runs, current_dup_run)
            else:
                current_dup_run = 0
                previous_digest = digest
    frame_pts.sort()
    frames = len(frame_pts)
    if frames != expected_frames:
        raise ValueError(f"Final frame count mismatch: {frames} != {expected_frames}")
    if not frame_pts or abs(frame_pts[0]) > 0.001:
        raise ValueError(f"Final first video PTS is not zero: {frame_pts[:1]}")
    frame_deltas = [round(frame_pts[i] - frame_pts[i - 1], 9) for i in range(1, len(frame_pts))]
    expected_delta = 1.0 / fps
    bad_deltas = [d for d in frame_deltas if abs(d - expected_delta) > 0.003]
    if bad_deltas:
        raise ValueError(f"Final has {len(bad_deltas)} non-CFR frame intervals; first={bad_deltas[0]}")
    video_duration = stream_duration if stream_duration is not None else frames / fps
    if abs(video_duration - expected_duration) > 0.05:
        raise ValueError(f"Final video duration mismatch: {video_duration:.6f} != {expected_duration:.6f}")
    audio = audio_stats(path)
    if audio["rms"] < 0.005 or audio["peak"] < 0.05:
        raise ValueError(f"Final audio looks silent: {audio}")
    av_diff = audio["duration"] - video_duration
    if av_diff < -0.10:
        raise ValueError(f"Final audio is shorter than video by {-av_diff:.6f}s")
    if av_diff > 0.50:
        raise ValueError(f"Final audio is longer than video by {av_diff:.6f}s")
    return {
        "policy": "cfr_filter_concat_reencode",
        "frames": frames,
        "expected_frames": expected_frames,
        "fps": fps,
        "first_pts": frame_pts[0],
        "last_pts": frame_pts[-1],
        "max_frame_delta": max(frame_deltas) if frame_deltas else 0.0,
        "min_frame_delta": min(frame_deltas) if frame_deltas else 0.0,
        "bad_frame_intervals": len(bad_deltas),
        "video_duration": video_duration,
        "expected_duration": expected_duration,
        "audio_duration": audio["duration"],
        "audio_video_diff": av_diff,
        "audio_rms": audio["rms"],
        "audio_peak": audio["peak"],
        "black_frames": black_frames,
        "max_consecutive_duplicate_frames": duplicate_runs,
        "full_decode": True,
    }


def ffmpeg_concat(shots: list[dict], out_dir: Path, temp_dir: Path, ffmpeg: Path) -> dict:
    final_path = out_dir / "final.mp4"
    if final_path.exists():
        raise FileExistsError(f"Refusing to overwrite: {final_path}")
    if not shots:
        raise ValueError("No composed shots to concatenate")
    fps = int(shots[0]["fps"])
    frames = []
    durations = []
    for shot in shots:
        n = int(shot.get("output_frames") or shot.get("target_frames") or 0)
        if n <= 0:
            raise ValueError(f"Missing output frame count for shot {shot.get('shot_id') or shot.get('id')}")
        frames.append(n)
        durations.append(float(shot["output_duration"]))
    expected_frames = sum(frames)
    expected_duration = sum(durations)
    graph: list[str] = []
    for i, n in enumerate(frames):
        graph.append(f"[{i}:v]trim=end_frame={n},setpts=N/({fps}*TB)[v{i}]")
        graph.append(f"[{i}:a]aresample=44100,asetpts=PTS-STARTPTS[a{i}]")
    graph.append("".join(f"[v{i}]" for i in range(len(shots))) + f"concat=n={len(shots)}:v=1:a=0[v]")
    graph.append("".join(f"[a{i}]" for i in range(len(shots))) + f"concat=n={len(shots)}:v=0:a=1[a]")
    cmd = [str(ffmpeg), "-hide_banner", "-loglevel", "error", "-n"]
    for shot in shots:
        cmd.extend(["-i", str(Path(shot["mp4"]).resolve())])
    cmd.extend([
        "-filter_complex", ";".join(graph), "-map", "[v]", "-map", "[a]",
        "-r", str(fps), "-fps_mode", "cfr",
        "-c:v", "libx264", "-crf", "18", "-preset", "medium", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart",
        "-max_muxing_queue_size", "1024", str(final_path),
    ])
    result = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if result.returncode != 0:
        raise RuntimeError(f"FFmpeg CFR concat failed ({result.returncode}): {result.stderr.strip()}")
    if not final_path.is_file():
        raise RuntimeError("FFmpeg CFR concat reported success but final.mp4 is missing")
    info = probe_video(final_path)
    checks = validate_final_timeline(final_path, expected_frames, expected_duration, fps)
    return {
        "path": str(final_path), "bytes": final_path.stat().st_size, "sha256": sha256_file(final_path),
        "duration": info["duration"], "expected_duration": expected_duration,
        "expected_frames": expected_frames, "media_checks": checks,
        "probe": {k: str(v) for k, v in info.items()},
    }


def validate_final_srt(path: Path, shots: list[dict], media_duration: float) -> dict:
    """Parse the sidecar SRT and compare it with the cues used to compose shots."""
    expected: list[tuple[float, float, str]] = []
    offset = 0.0
    for shot in shots:
        for cue in shot["cues"]:
            expected.append((offset + float(cue["start"]), offset + float(cue["end"]), str(cue["text"])))
        offset += float(shot["output_duration"])
    content = path.read_text(encoding="utf-8")
    blocks = [b for b in re.split(r"\n\s*\n", content.strip()) if b.strip()]
    if len(blocks) != len(expected):
        raise ValueError(f"SRT cue count mismatch: {len(blocks)} != {len(expected)}")
    previous_end = -1.0
    for index, block in enumerate(blocks, 1):
        lines = block.splitlines()
        if len(lines) < 3:
            raise ValueError(f"SRT block {index} is incomplete")
        if lines[0].strip() != str(index):
            raise ValueError(f"SRT block {index} index mismatch: {lines[0]!r}")
        match = re.fullmatch(r"(\d{2}):(\d{2}):(\d{2}),(\d{3}) --> (\d{2}):(\d{2}):(\d{2}),(\d{3})", lines[1].strip())
        if not match:
            raise ValueError(f"SRT block {index} has invalid timestamps: {lines[1]!r}")
        nums = [int(x) for x in match.groups()]
        start = nums[0] * 3600 + nums[1] * 60 + nums[2] + nums[3] / 1000.0
        end = nums[4] * 3600 + nums[5] * 60 + nums[6] + nums[7] / 1000.0
        text = "\n".join(lines[2:])
        if start < 0 or end <= start:
            raise ValueError(f"SRT block {index} has invalid range: {start}..{end}")
        if start < previous_end - 0.001:
            raise ValueError(f"SRT block {index} overlaps or is out of order")
        if end > media_duration + 0.05:
            raise ValueError(f"SRT block {index} ends beyond video: {end} > {media_duration}")
        exp_start, exp_end, exp_text = expected[index - 1]
        if text != exp_text:
            raise ValueError(f"SRT block {index} text mismatch: {text!r} != {exp_text!r}")
        if abs(start - exp_start) > 0.0015 or abs(end - exp_end) > 0.0015:
            raise ValueError(f"SRT block {index} timestamp mismatch: {start}..{end} != {exp_start}..{exp_end}")
        previous_end = end
    return {"cues": len(expected), "last_end": previous_end, "media_duration": media_duration}


def write_final_srt(shots: list[dict], path: Path) -> None:
    if path.exists():
        raise FileExistsError(f"Refusing to overwrite: {path}")
    lines: list[str] = []
    offset = 0.0
    index = 1
    for shot in shots:
        for cue in shot["cues"]:
            lines.extend(
                [
                    str(index),
                    f"{format_srt_time(offset + cue['start'])} --> {format_srt_time(offset + cue['end'])}",
                    cue["text"],
                    "",
                ]
            )
            index += 1
        offset += float(shot["output_duration"])
    path.write_text("\n".join(lines), encoding="utf-8")


# ---------------------------------------------------------------------------
# Commands


def cmd_validate(args: argparse.Namespace) -> int:
    project = load_project(Path(args.project))
    print(json.dumps(project, ensure_ascii=False, indent=2))
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    report = {
        "checked_at": now_iso(),
        "root": str(ROOT),
        "python": str(EMBEDDED_PYTHON),
        "python_exists": EMBEDDED_PYTHON.is_file(),
        "comfy_main": str(COMFY_MAIN),
        "comfy_exists": COMFY_MAIN.is_file(),
        "sapi_script": str(SAPI_SCRIPT),
        "sapi_exists": SAPI_SCRIPT.is_file(),
        "font": str(DEFAULT_FONT),
        "font_exists": DEFAULT_FONT.is_file(),
        "ffmpeg": None,
        "ffmpeg_version": None,
        "disk_free_bytes": shutil.disk_usage(ROOT).free if ROOT.exists() else None,
        "packages": {},
        "models": {},
        "project": None,
    }
    for name in ("av", "PIL", "numpy"):
        try:
            module = __import__(name)
            report["packages"][name] = getattr(module, "__version__", "present")
        except Exception as exc:
            report["packages"][name] = f"ERROR: {type(exc).__name__}: {exc}"
    for folder, expected in MODEL_DIRS.items():
        report["models"][folder] = {name: (ROOT / "models" / folder / name).is_file() for name in expected}
    try:
        ffmpeg = find_ffmpeg()
        report["ffmpeg"] = str(ffmpeg)
        version = subprocess.run([str(ffmpeg), "-version"], capture_output=True, text=True, encoding="utf-8", errors="replace")
        report["ffmpeg_version"] = (version.stdout or version.stderr).splitlines()[0] if (version.stdout or version.stderr) else None
    except Exception as exc:
        report["ffmpeg_error"] = f"{type(exc).__name__}: {exc}"
    if args.project:
        try:
            report["project"] = load_project(Path(args.project))
        except Exception as exc:
            report["project_error"] = f"{type(exc).__name__}: {exc}"
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    project_path = Path(args.project).resolve()
    project = load_project(project_path)
    out_dir = Path(args.out_dir).resolve()
    temp_dir = Path(args.temp_dir).resolve()
    if out_dir.exists():
        raise FileExistsError(f"Output directory already exists: {out_dir}")
    if temp_dir.exists():
        raise FileExistsError(f"Temp directory already exists: {temp_dir}")
    out_dir.mkdir(parents=True, exist_ok=False)
    temp_dir.mkdir(parents=True, exist_ok=False)
    clips_dir = out_dir / "clips"
    shots_dir = out_dir / "shots"
    clips_dir.mkdir()
    shots_dir.mkdir()
    log_path = temp_dir / "run_log.jsonl"
    shutil.copy2(project_path, temp_dir / "project.source.json")
    write_json(temp_dir / "project.normalized.json", project)
    log_event(log_path, "run_start", project=str(project_path), out_dir=str(out_dir), temp_dir=str(temp_dir))

    proc = None
    stdout = stderr = None
    started = time.time()
    try:
        prepared = prepare_project_audio(project, temp_dir, log_path)
        run_shots = runtime_shots(project, prepared)
        runtime_project = dict(project)
        runtime_project["shots"] = run_shots
        write_json(temp_dir / "project.runtime.json", runtime_project)

        ffmpeg = find_ffmpeg()
        ffmpeg_version = subprocess.run([str(ffmpeg), "-version"], capture_output=True, text=True, encoding="utf-8", errors="replace")
        log_event(log_path, "ffmpeg", path=str(ffmpeg), version=(ffmpeg_version.stdout or "").splitlines()[0])
        port = find_port()
        proc, stdout, stderr = start_comfy(port, clips_dir, temp_dir)
        health = server_health(port)
        log_event(log_path, "comfy_ready", port=port, health=health)
        models = check_models(port)
        log_event(log_path, "models_checked", models=models)
        clip_results = []
        for shot in run_shots:
            log_event(log_path, "shot_start", shot=shot["id"], effective_num_frames=shot["effective_num_frames"])
            clip = generate_clip(port, runtime_project, shot, clips_dir, temp_dir, args.timeout)
            clip_results.append(clip)
        stop_comfy(proc, stdout, stderr)
        proc = None
        stdout = stderr = None
        log_event(log_path, "comfy_stopped", port=port)

        composed = []
        for shot, clip in zip(run_shots, clip_results):
            composed.append(compose_shot(Path(clip["path"]), shot, runtime_project, shots_dir, temp_dir, prepared[shot["id"]]))
        final = ffmpeg_concat(composed, out_dir, temp_dir, ffmpeg)
        final_srt = out_dir / "final.srt"
        write_final_srt(composed, final_srt)
        final_srt_checks = validate_final_srt(final_srt, composed, final["media_checks"]["video_duration"])
        final_audio = audio_stats(Path(final["path"]))
        manifest = {
            "schema_version": 2,
            "status": "ok",
            "created_at": now_iso(),
            "project": runtime_project,
            "requested_project": project,
            "port": port,
            "elapsed_seconds": round(time.time() - started, 3),
            "prepared_audio": list(prepared.values()),
            "clips": clip_results,
            "shots": composed,
            "final": final,
            "final_srt": str(final_srt),
            "final_srt_checks": final_srt_checks,
            "final_audio": final_audio,
            "ffmpeg": {"path": str(ffmpeg), "version": (ffmpeg_version.stdout or "").splitlines()[0]},
            "limits": {
                "no_cloud_api": True,
                "no_model_download": True,
                "no_custom_node_install": True,
                "freeze_policy": "reject_source_shortage",
            },
        }
        write_json(out_dir / "manifest.json", manifest)
        write_json(out_dir / "final_result.json", {"status": "ok", "final": final, "final_srt": str(final_srt), "final_audio": final_audio, "manifest": str(out_dir / "manifest.json"), "requested_num_frames": [s["requested_num_frames"] for s in run_shots], "effective_num_frames": [s["effective_num_frames"] for s in run_shots]})
        log_event(log_path, "run_done", final=final["path"], final_srt=str(final_srt), elapsed_seconds=manifest["elapsed_seconds"])
        print(json.dumps({"status": "ok", "final": final["path"], "final_srt": str(final_srt), "manifest": str(out_dir / "manifest.json")}, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        stop_comfy(proc, stdout, stderr)
        failure = {
            "status": "failed",
            "created_at": now_iso(),
            "error_type": type(exc).__name__,
            "error": str(exc),
            "traceback": traceback.format_exc()[-6000:],
            "out_dir": str(out_dir),
            "temp_dir": str(temp_dir),
        }
        try:
            write_json(temp_dir / "failure.json", failure)
            log_event(log_path, "run_failed", error_type=type(exc).__name__, error=str(exc))
        except Exception:
            pass
        print(json.dumps(failure, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1


def find_reusable_clip(clips_dir: Path, project: dict, shot: dict) -> dict | None:
    """Return a verified existing raw clip for this shot, or None.

    Only direct children of clips_dir are considered. The resolved path must
    stay inside clips_dir, which rejects symlinks that escape the output tree.
    """
    pattern = f"shot_{shot['id']}_{shot['seed']}_*.mp4"
    expected_key = shot_cache_key(project, shot)
    tagged = re.compile(
        rf"^shot_{re.escape(str(shot['id']))}_{shot['seed']}_(\d+)f_([0-9a-f]{{12}})_"
    )
    root = clips_dir.resolve()
    for candidate in sorted(clips_dir.glob(pattern)):
        try:
            resolved = candidate.resolve()
            resolved.relative_to(root)
            if not resolved.is_file() or resolved.stat().st_size == 0:
                continue
            # New clips carry prompt/sampling parameters in the filename. A
            # mismatched key must never be reused; legacy clips have no key
            # and fall back to the geometric checks below.
            match = tagged.match(resolved.stem)
            if match is not None:
                if int(match.group(1)) != int(shot["num_frames"]):
                    continue
                if match.group(2) != expected_key:
                    continue
            info = probe_video(resolved)
            if info["width"] != project["resolution"][0]:
                continue
            if info["height"] != project["resolution"][1]:
                continue
            if abs(float(info["fps"]) - float(project["fps"])) > 0.01:
                continue
            frames = count_video_frames(resolved)
            if frames != shot["num_frames"]:
                continue
            return {
                "shot_id": shot["id"],
                "path": str(resolved),
                "bytes": resolved.stat().st_size,
                "sha256": sha256_file(resolved),
                "probe": {**{k: str(v) for k, v in info.items()}, "frames": frames},
                "frames": frames,
                "requested_num_frames": int(shot.get("requested_num_frames", shot["num_frames"])),
                "effective_num_frames": int(shot["num_frames"]),
                "cache_key": expected_key,
                "reused": True,
            }
        except Exception:
            continue
    return None


def cmd_resume(args: argparse.Namespace) -> int:
    project_path = Path(args.project).resolve()
    project = load_project(project_path)
    out_dir = Path(args.out_dir).resolve()
    temp_dir = Path(args.temp_dir).resolve()
    if not out_dir.is_dir():
        raise FileNotFoundError(f"Output directory does not exist: {out_dir}")
    if temp_dir.exists():
        raise FileExistsError(f"Temp directory already exists: {temp_dir}")

    final_path = out_dir / "final.mp4"
    manifest_path = out_dir / "manifest.json"
    if final_path.exists():
        if not manifest_path.is_file():
            raise RuntimeError(f"final.mp4 exists without manifest.json; refusing to resume: {final_path}")
        prior = json.loads(manifest_path.read_text(encoding="utf-8"))
        if prior.get("status") != "ok":
            raise RuntimeError(f"manifest.json is not a successful run: {manifest_path}")
        final_srt = out_dir / "final.srt"
        if not final_srt.is_file():
            raise RuntimeError(f"final.mp4 exists without final.srt; refusing to resume: {final_srt}")
        expected = (prior.get("final") or {}).get("sha256")
        actual = sha256_file(final_path)
        if expected and actual != expected:
            raise RuntimeError(f"final.mp4 hash mismatch; refusing to resume: {actual} != {expected}")
        print(json.dumps({"status": "already_complete", "final": str(final_path), "manifest": str(manifest_path), "sha256": actual}, ensure_ascii=False, indent=2))
        return 0
    if manifest_path.exists():
        raise RuntimeError(f"manifest.json exists but final.mp4 is missing; refusing to resume: {manifest_path}")

    clips_dir = out_dir / "clips"
    clips_dir.mkdir(parents=True, exist_ok=True)
    temp_dir.mkdir(parents=True, exist_ok=False)
    log_path = temp_dir / "run_log.jsonl"
    shutil.copy2(project_path, temp_dir / "project.source.json")
    write_json(temp_dir / "project.normalized.json", project)
    log_event(log_path, "resume_start", project=str(project_path), out_dir=str(out_dir), temp_dir=str(temp_dir))

    ffmpeg = find_ffmpeg()
    ffmpeg_version = subprocess.run([str(ffmpeg), "-version"], capture_output=True, text=True, encoding="utf-8", errors="replace")
    log_event(log_path, "ffmpeg", path=str(ffmpeg), version=(ffmpeg_version.stdout or "").splitlines()[0])
    started = time.time()
    proc = None
    stdout = stderr = None
    port = None
    try:
        prepared = prepare_project_audio(project, temp_dir, log_path)
        run_shots = runtime_shots(project, prepared)
        runtime_project = dict(project)
        runtime_project["shots"] = run_shots
        write_json(temp_dir / "project.runtime.json", runtime_project)

        clip_by_id: dict[str, dict] = {}
        missing: list[dict] = []
        for shot in run_shots:
            clip = find_reusable_clip(clips_dir, runtime_project, shot)
            if clip is not None:
                clip_by_id[shot["id"]] = clip
                log_event(log_path, "clip_reused", shot=shot["id"], path=clip["path"], frames=clip["probe"]["frames"])
            else:
                missing.append(shot)
                log_event(log_path, "clip_missing", shot=shot["id"], effective_num_frames=shot["effective_num_frames"])

        if missing:
            port = find_port()
            proc, stdout, stderr = start_comfy(port, clips_dir, temp_dir)
            health = server_health(port)
            log_event(log_path, "comfy_ready", port=port, health=health)
            models = check_models(port)
            log_event(log_path, "models_checked", models=models)
            for shot in missing:
                log_event(log_path, "shot_start", shot=shot["id"], resumed=True, effective_num_frames=shot["effective_num_frames"])
                clip_by_id[shot["id"]] = generate_clip(port, runtime_project, shot, clips_dir, temp_dir, args.timeout)
            stop_comfy(proc, stdout, stderr)
            proc = None
            stdout = stderr = None
            log_event(log_path, "comfy_stopped", port=port)

        clip_results = [clip_by_id[shot["id"]] for shot in run_shots]
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        shots_dir = out_dir / f"shots_resume_{stamp}"
        shots_dir.mkdir(parents=True, exist_ok=False)
        composed = []
        for shot, clip in zip(run_shots, clip_results):
            composed.append(compose_shot(Path(clip["path"]), shot, runtime_project, shots_dir, temp_dir, prepared[shot["id"]]))
        final = ffmpeg_concat(composed, out_dir, temp_dir, ffmpeg)
        final_srt = out_dir / "final.srt"
        write_final_srt(composed, final_srt)
        final_srt_checks = validate_final_srt(final_srt, composed, final["media_checks"]["video_duration"])
        final_audio = audio_stats(Path(final["path"]))
        manifest = {
            "schema_version": 2,
            "status": "ok",
            "created_at": now_iso(),
            "resumed": True,
            "resume_source_out_dir": str(out_dir),
            "project": runtime_project,
            "requested_project": project,
            "port": port,
            "elapsed_seconds": round(time.time() - started, 3),
            "prepared_audio": list(prepared.values()),
            "reused_clip_ids": [c["shot_id"] for c in clip_results if c.get("reused")],
            "generated_clip_ids": [c["shot_id"] for c in clip_results if not c.get("reused")],
            "clips": clip_results,
            "shots": composed,
            "final": final,
            "final_srt": str(final_srt),
            "final_srt_checks": final_srt_checks,
            "final_audio": final_audio,
            "ffmpeg": {"path": str(ffmpeg), "version": (ffmpeg_version.stdout or "").splitlines()[0]},
            "limits": {
                "no_cloud_api": True,
                "no_model_download": True,
                "no_custom_node_install": True,
                "freeze_policy": "reject_source_shortage",
            },
        }
        write_json(out_dir / "manifest.json", manifest)
        write_json(out_dir / "final_result.json", {"status": "ok", "final": final, "final_srt": str(final_srt), "final_audio": final_audio, "manifest": str(out_dir / "manifest.json"), "resumed": True, "requested_num_frames": [s["requested_num_frames"] for s in run_shots], "effective_num_frames": [s["effective_num_frames"] for s in run_shots]})
        log_event(log_path, "run_done", final=final["path"], final_srt=str(final_srt), elapsed_seconds=manifest["elapsed_seconds"], resumed=True)
        print(json.dumps({"status": "ok", "resumed": True, "final": final["path"], "final_srt": str(final_srt), "manifest": str(out_dir / "manifest.json")}, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        stop_comfy(proc, stdout, stderr)
        failure = {
            "status": "failed",
            "created_at": now_iso(),
            "error_type": type(exc).__name__,
            "error": str(exc),
            "traceback": traceback.format_exc()[-6000:],
            "out_dir": str(out_dir),
            "temp_dir": str(temp_dir),
            "resumed": True,
        }
        try:
            write_json(temp_dir / "failure.json", failure)
            log_event(log_path, "run_failed", error_type=type(exc).__name__, error=str(exc))
        except Exception:
            pass
        print(json.dumps(failure, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Local AI video factory")
    sub = parser.add_subparsers(dest="command", required=True)
    p_validate = sub.add_parser("validate")
    p_validate.add_argument("--project", required=True)
    p_validate.set_defaults(func=cmd_validate)
    p_doctor = sub.add_parser("doctor")
    p_doctor.add_argument("--project")
    p_doctor.set_defaults(func=cmd_doctor)
    p_run = sub.add_parser("run")
    p_run.add_argument("--project", required=True)
    p_run.add_argument("--out-dir", required=True)
    p_run.add_argument("--temp-dir", required=True)
    p_run.add_argument("--timeout", type=int, default=600)
    p_run.set_defaults(func=cmd_run)
    p_resume = sub.add_parser("resume")
    p_resume.add_argument("--project", required=True)
    p_resume.add_argument("--out-dir", required=True)
    p_resume.add_argument("--temp-dir", required=True)
    p_resume.add_argument("--timeout", type=int, default=600)
    p_resume.set_defaults(func=cmd_resume)
    args = parser.parse_args()
    try:
        return args.func(args)
    except Exception as exc:
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

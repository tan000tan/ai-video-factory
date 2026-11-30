#!/usr/bin/env python3
"""Local AI video factory: project -> ComfyUI shots -> voice/SRT -> final MP4.

Designed for the portable ComfyUI environment on this machine. It uses only
standard-library/installed pure imaging/numeric packages (Pillow, numpy) plus
Windows SAPI and local FFmpeg/FFprobe binaries. No cloud API is called.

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
`shots_resume_*` directory, and writes the final files if they are absent
(or rebuilds into a timestamped backup when `--rebuild-final` is passed).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
import uuid
import wave
from contextlib import contextmanager
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageFont

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import vf_ssot as ssot

WINDOWS_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)


def is_windows_reserved_name(value: str) -> bool:
    stem = value.strip().split(".", 1)[0].upper()
    return stem in WINDOWS_RESERVED_NAMES


def is_unc_path(value: str | Path) -> bool:
    s = str(value).strip()
    return s.startswith("\\\\") or s.startswith("//")


def resolve_default_font() -> Path:
    for candidate in ssot.OPENSOURCE_STATIC_FONT_CANDIDATES:
        if candidate.is_file():
            return candidate
    for fallback in ssot.FALLBACK_SYSTEM_FONT_CANDIDATES:
        if fallback.is_file():
            return fallback
    return ssot.OPENSOURCE_STATIC_FONT_CANDIDATES[0]


def get_project_root(cli_root: str | None = None) -> Path:
    """动态解析项目根目录优先级：
    1. CLI 参数显式传入的 --root
    2. 环境变量 AI_VIDEO_FACTORY_ROOT
    3. 当前脚本所在目录的父目录 (Path(__file__).resolve().parent.parent)
    """
    if cli_root:
        p = Path(cli_root).expanduser().resolve()
        if not p.is_dir():
            raise FileNotFoundError(f"Specified --root does not exist: {cli_root}")
        return p
    env_val = os.environ.get("AI_VIDEO_FACTORY_ROOT")
    if env_val and env_val.strip():
        p = Path(env_val.strip()).expanduser().resolve()
        if not p.is_dir():
            raise FileNotFoundError(f"AI_VIDEO_FACTORY_ROOT directory does not exist: {env_val}")
        return p
    return Path(__file__).resolve().parent.parent


ROOT = get_project_root()


def setup_paths(cli_root: str | None = None) -> Path:
    global ROOT, PORTABLE, EMBEDDED_PYTHON, COMFY_MAIN, SAPI_SCRIPT, TOOLS_DIR
    ROOT = get_project_root(cli_root)
    PORTABLE = ROOT / "tools" / "ComfyUI_windows_portable"
    EMBEDDED_PYTHON = PORTABLE / "python_embeded" / "python.exe"
    COMFY_MAIN = PORTABLE / "ComfyUI" / "main.py"
    SAPI_SCRIPT = ROOT / "scripts" / "stage5_synthesize.ps1"
    TOOLS_DIR = ROOT / "tools"
    return ROOT


ROOT = setup_paths()
PORTABLE = ROOT / "tools" / "ComfyUI_windows_portable"
EMBEDDED_PYTHON = PORTABLE / "python_embeded" / "python.exe"
COMFY_MAIN = PORTABLE / "ComfyUI" / "main.py"
SAPI_SCRIPT = ROOT / "scripts" / "stage5_synthesize.ps1"
DEFAULT_FONT = resolve_default_font()
DEFAULT_VOICE = ssot.DEFAULT_VOICE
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


def atomic_write_bytes(path: Path, data: bytes, *, allow_overwrite: bool = False) -> None:
    if not allow_overwrite and path.exists():
        raise FileExistsError(f"Refusing to overwrite: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    try:
        with tmp.open("wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def atomic_write_text(
    path: Path,
    text: str,
    *,
    allow_overwrite: bool = False,
    encoding: str = "utf-8",
) -> None:
    atomic_write_bytes(path, text.encode(encoding), allow_overwrite=allow_overwrite)


def write_json(path: Path, obj: Any, *, allow_overwrite: bool = False) -> None:
    payload = json.dumps(obj, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    atomic_write_text(path, payload, allow_overwrite=allow_overwrite, encoding="utf-8")


def log_event(log_path: Path, event: str, **fields: Any) -> None:
    record = {"time": now_iso(), "event": event, **fields}
    line = json.dumps(record, ensure_ascii=False, allow_nan=False)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as f:
        f.write(line + "\n")
    try:
        print(line, flush=True)
    except UnicodeEncodeError:
        print(line.encode("ascii", "replace").decode("ascii"), flush=True)


def diagnose_error(exc: BaseException) -> str:
    """根据异常类型与文本返回面向普通用户的中文可执行修复建议。"""
    msg = str(exc)
    low = msg.lower()
    if (
        isinstance(exc, FileExistsError)
        or "already exists" in low
        or "out_dir_exists" in low
        or "refusing to overwrite" in low
    ):
        return (
            "输出目录或临时目录已存在，系统禁止覆盖既有成片。"
            "请更换新的 --out-dir / --temp-dir，或使用 resume 子命令继续未完成任务。"
        )
    if (
        "project_changed_rebuild_required" in low
        or "project_json_sha256" in low
        or "project modified" in low
        or "incomplete_final_rebuild_required" in low
    ):
        return (
            "检测到 project.json 在中断后发生修改或上次成片状态不完整。"
            "请传入 --rebuild-final 归档旧文件并重建，或使用 run 子命令并指定全新 --out-dir。"
        )
    if (
        "missing required models" in low
        or "missing models" in low
        or "truncated" in low
        or (".safetensors" in low and any(k in low for k in ("missing", "not found", "corrupt", "size")))
    ):
        return (
            "检测到 Wan2.1 模型文件缺失、损坏或体积异常。"
            '请先运行 `"python" "scripts/video_factory.py" doctor` 核对模型检查结果，'
            "并按《使用说明.md》补全或重新下载 models/ 下的权重文件。"
        )
    if (
        isinstance(exc, FileNotFoundError)
        or "not found" in low
        or "does not exist" in low
    ):
        return (
            "找不到指定文件或目录。若移动过整个项目文件夹，请附加 `--root <新项目根目录>` 运行，"
            "并检查 --project、ComfyUI 及模型/字体路径是否正确。"
        )
    if (
        isinstance(exc, json.JSONDecodeError)
        or "num_frames" in low
        or "project root must be" in low
        or "max_shots" in low
        or "unc network" in low
        or any(k in low for k in ("frames", "resolution", "multiples of 16", "schema", "validation"))
    ):
        return (
            f"项目配置校验未通过。请确认 project.json 为合法 JSON、镜头数 <= {ssot.MAX_SHOTS}、"
            f"单镜 num_frames <= {ssot.HARD_MAX_FRAMES}（推荐 <= {ssot.SOFT_MAX_FRAMES}，4n+1 格式，分辨率为 16 的倍数），"
            '可运行 `"python" "scripts/video_factory.py" validate --project "<路径>"` 定位具体字段。'
        )
    if any(k in low for k in ("outofmemory", "out of memory", "cuda", "cublas", "comfyui", "8188", "timeout")):
        return (
            "GPU 显存不足、ComfyUI 启动失败或推理超时。"
            '请先运行 `"python" "scripts/video_factory.py" doctor` 检查独显与 CUDA 状态；'
            "若使用 8GB 显存，建议将 resolution 设为 640x368、steps=20、frames=33~41，并关闭其他占用显存的程序。"
        )
    if any(k in low for k in ("ffmpeg", "ffprobe", "tts", "audio", "wav", "cfr", "concat", "subtitle")):
        return (
            "音视频编码、TTS 配音或字幕合成失败。"
            "请确认系统语音（Microsoft Huihui Desktop）、FFmpeg 及磁盘剩余空间正常，"
            "并查看临时目录中的 run_log.jsonl 定位失败步骤。"
        )
    if any(k in low for k in ("manifest", "reusable", "resume")):
        return (
            "断点续跑状态文件校验或片段复用失败。"
            "请确认 --temp-dir 为全新临时目录、--out-dir 中状态完整，或改用 run 子命令输出到全新目录。"
        )
    return (
        '运行遇到未预期异常，请先运行 `"python" "scripts/video_factory.py" doctor` 检查环境，'
        "并保留报错信息及临时目录中的 run_log.jsonl 与 failure.json 以便排查。"
    )


# ---------------------------------------------------------------------------
# Project validation


def _fail(message: str) -> None:
    raise ValueError(message)


def _require_str(
    mapping: dict,
    key: str,
    *,
    default: str | None = None,
    allow_empty: bool = False,
    label: str | None = None,
) -> str:
    name = label or key
    if key in mapping:
        val = mapping[key]
        if not isinstance(val, str):
            _fail(f"{name} must be a string")
        cleaned = val.strip()
    elif default is not None:
        cleaned = default.strip()
    else:
        _fail(f"{name} is required")
    if not allow_empty and not cleaned:
        _fail(f"{name} is required and cannot be empty")
    return cleaned


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_finite_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def normalize_project(raw: dict, project_path: Path) -> dict:
    if not isinstance(raw, dict):
        _fail("project root must be an object")
    schema_version = raw.get("schema_version", 1)
    if not _is_strict_int(schema_version) or schema_version != 1:
        _fail("schema_version must be integer 1")
    project_id = _require_str(raw, "project_id", default="", allow_empty=True, label="project_id")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", project_id):
        _fail("project_id must match [A-Za-z0-9_-]{1,64}")
    if is_windows_reserved_name(project_id):
        _fail(f"project_id cannot use a Windows reserved device name: {project_id}")
    title = _require_str(raw, "title", label="title")
    resolution = raw.get("resolution", list(ssot.DEFAULT_RESOLUTION))
    if (
        not isinstance(resolution, list)
        or len(resolution) != 2
        or not all(_is_strict_int(v) and v > 0 for v in resolution)
    ):
        _fail("resolution must be [width, height] positive integers")
    width, height = resolution
    if width % 16 or height % 16:
        _fail("resolution width/height must be multiples of 16 for EmptyHunyuanLatentVideo")
    fps = raw.get("fps", ssot.DEFAULT_FPS)
    if not _is_strict_int(fps) or not 1 <= fps <= 60:
        _fail("fps must be an integer 1..60")
    voice = _require_str(raw, "voice", default=ssot.DEFAULT_VOICE, label="voice")
    speech_rate = raw.get("speech_rate", 2)
    if not _is_strict_int(speech_rate) or not -10 <= speech_rate <= 10:
        _fail("speech_rate must be an integer -10..10")
    font = _require_str(raw, "subtitle_font", default=str(DEFAULT_FONT), label="subtitle_font")
    if is_unc_path(font):
        _fail(f"subtitle_font refuses UNC network path: {font}")
    if Path(font).suffix.lower() not in {".ttf", ".ttc", ".otf"}:
        _fail(f"subtitle_font must point to a .ttf/.ttc/.otf font file: {font}")
    if "subtitle_font" in raw and not Path(font).is_file():
        _fail(f"subtitle_font file does not exist: {font}")
    shots = raw.get("shots")
    if not isinstance(shots, list) or not shots:
        _fail("shots must be a non-empty array")
    if len(shots) > ssot.MAX_SHOTS:
        _fail(f"shots count {len(shots)} exceeds MAX_SHOTS={ssot.MAX_SHOTS}")
    normalized = []
    seen = set()
    for i, shot in enumerate(shots):
        if not isinstance(shot, dict):
            _fail(f"shots[{i}] must be an object")
        sid = _require_str(shot, "id", default="", allow_empty=True, label=f"shots[{i}].id")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", sid):
            _fail(f"shots[{i}].id must match [A-Za-z0-9_-]{{1,64}}")
        if is_windows_reserved_name(sid):
            _fail(f"shots[{i}].id cannot use a Windows reserved device name: {sid}")
        if sid in seen:
            _fail(f"duplicate shot id: {sid}")
        seen.add(sid)
        prompt = _require_str(shot, "prompt", label=f"shot {sid}: prompt")
        negative = _require_str(
            shot,
            "negative_prompt",
            default=ssot.NEGATIVE_PROMPT,
            allow_empty=True,
            label=f"shot {sid}: negative_prompt",
        )
        narration = _require_str(shot, "narration", label=f"shot {sid}: narration")
        if "subtitle" in shot:
            subtitle = _require_str(shot, "subtitle", label=f"shot {sid}: subtitle")
        else:
            subtitle = narration
        num_frames = shot.get("num_frames", ssot.DEFAULT_NUM_FRAMES)
        if (
            not _is_strict_int(num_frames)
            or num_frames < ssot.MIN_NUM_FRAMES
            or num_frames > ssot.HARD_MAX_FRAMES
            or num_frames % 4 != 1
        ):
            _fail(f"shot {sid}: num_frames must be 4n+1 in {ssot.MIN_NUM_FRAMES}..{ssot.HARD_MAX_FRAMES}")
        steps = shot.get("steps", ssot.DEFAULT_STEPS)
        if not _is_strict_int(steps) or not 1 <= steps <= 60:
            _fail(f"shot {sid}: steps must be 1..60")
        cfg = shot.get("cfg", ssot.DEFAULT_CFG)
        if not _is_finite_number(cfg) or not 0 <= float(cfg) <= 30:
            _fail(f"shot {sid}: cfg must be 0..30")
        seed = shot.get("seed", 12345 + i)
        if not _is_strict_int(seed) or not 0 <= seed <= 2**32 - 1:
            _fail(f"shot {sid}: seed must be a uint32")
        sampler = _require_str(shot, "sampler", default=ssot.DEFAULT_SAMPLER, label=f"shot {sid}: sampler")
        scheduler = _require_str(shot, "scheduler", default=ssot.DEFAULT_SCHEDULER, label=f"shot {sid}: scheduler")
        shift = shot.get("shift", ssot.DEFAULT_SHIFT)
        if not _is_finite_number(shift) or not 0 < float(shift) <= 20:
            _fail(f"shot {sid}: shift must be >0 and <=20")
        tail = shot.get("tail_padding", ssot.DEFAULT_TAIL_PADDING)
        if not _is_finite_number(tail) or not 0 <= float(tail) <= 3:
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


def _find_tool(binary_name: str, fallback_names: tuple[str, ...]) -> Path:
    ffmpeg_root = TOOLS_DIR / "ffmpeg"
    if ffmpeg_root.is_dir():
        candidates = sorted(ffmpeg_root.rglob(binary_name))
        for p in candidates:
            if p.is_file():
                return p
    for name in (binary_name, *fallback_names):
        found = shutil.which(name)
        if found:
            return Path(found)
    raise FileNotFoundError(f"{binary_name} not found under {ffmpeg_root} or PATH")


def find_ffmpeg() -> Path:
    return _find_tool("ffmpeg.exe", ("ffmpeg",))


def find_ffprobe() -> Path:
    try:
        ffmpeg_dir = find_ffmpeg().parent
        for name in ("ffprobe.exe", "ffprobe"):
            sibling = ffmpeg_dir / name
            if sibling.is_file():
                return sibling
    except FileNotFoundError:
        pass
    return _find_tool("ffprobe.exe", ("ffprobe",))


def _run_ffprobe_json(args: list[str], *, timeout: int = 30) -> dict:
    ffprobe = find_ffprobe()
    proc = subprocess.run(
        [str(ffprobe), "-v", "error", "-of", "json", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    if proc.returncode != 0:
        raise ValueError(f"ffprobe failed (rc={proc.returncode}): {(proc.stderr or proc.stdout).strip()}")
    try:
        return json.loads(proc.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid ffprobe JSON output: {exc}") from exc


def _parse_rate_fraction(rate_str: str | None) -> Fraction | None:
    if not rate_str or rate_str in ("0/0", "N/A"):
        return None
    try:
        val = Fraction(rate_str)
    except (ValueError, ZeroDivisionError):
        return None
    return val if val > 0 else None


def probe_video(path: Path) -> dict:
    if not path.is_file():
        raise FileNotFoundError(path)
    data = _run_ffprobe_json(
        [
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height,r_frame_rate,avg_frame_rate,codec_name,time_base,nb_frames,duration",
            "-show_entries",
            "format=duration",
            str(path),
        ]
    )
    streams = data.get("streams") or []
    if not streams:
        raise ValueError(f"No video stream: {path}")
    stream = streams[0]
    fps = _parse_rate_fraction(stream.get("avg_frame_rate")) or _parse_rate_fraction(stream.get("r_frame_rate"))
    if fps is None:
        raise ValueError(f"Cannot determine frame rate: {path}")
    width = int(stream.get("width") or 0)
    height = int(stream.get("height") or 0)
    if width <= 0 or height <= 0:
        raise ValueError(f"Invalid video dimensions ({width}x{height}): {path}")
    raw_dur = stream.get("duration") or (data.get("format") or {}).get("duration")
    try:
        duration = float(raw_dur) if raw_dur is not None and raw_dur != "N/A" else 0.0
    except (TypeError, ValueError):
        duration = 0.0
    raw_frames = stream.get("nb_frames")
    stream_frames = int(raw_frames) if isinstance(raw_frames, str) and raw_frames.isdigit() else (raw_frames if isinstance(raw_frames, int) else 0)
    return {
        "width": width,
        "height": height,
        "fps": fps,
        "duration": duration,
        "codec": str(stream.get("codec_name") or ""),
        "time_base": str(stream.get("time_base") or ""),
        "stream_frames": stream_frames,
    }


def count_video_frames(path: Path) -> int:
    if not path.is_file():
        raise FileNotFoundError(path)
    data = _run_ffprobe_json(
        [
            "-select_streams",
            "v:0",
            "-count_frames",
            "-show_entries",
            "stream=nb_read_frames,nb_frames",
            str(path),
        ],
        timeout=60,
    )
    streams = data.get("streams") or []
    if not streams:
        raise ValueError(f"No video stream: {path}")
    stream = streams[0]
    for key in ("nb_read_frames", "nb_frames"):
        val = stream.get(key)
        if val is not None and str(val).isdigit():
            return int(val)
    raise ValueError(f"Cannot count video frames: {path}")


def audio_stats(path: Path) -> dict:
    if not path.is_file():
        raise FileNotFoundError(path)
    probe = _run_ffprobe_json(
        [
            "-select_streams",
            "a:0",
            "-show_entries",
            "stream=sample_rate,channels",
            str(path),
        ]
    )
    streams = probe.get("streams") or []
    if not streams:
        raise ValueError(f"No audio stream: {path}")
    sample_rate = int(streams[0].get("sample_rate") or 0)
    channels = max(1, int(streams[0].get("channels") or 1))
    ffmpeg = find_ffmpeg()
    dec = subprocess.run(
        [str(ffmpeg), "-v", "error", "-i", str(path), "-vn", "-f", "f32le", "pipe:1"],
        capture_output=True,
        timeout=120,
    )
    if dec.returncode != 0:
        raise ValueError(f"ffmpeg audio decode failed for {path}: {(dec.stderr or b'').decode('utf-8', errors='replace').strip()}")
    arr = np.frombuffer(dec.stdout, dtype="<f4").astype(np.float64)
    samples = int(arr.size)
    if samples:
        rms = float(math.sqrt(float(np.mean(arr * arr))))
        peak = float(np.max(np.abs(arr)))
    else:
        rms = 0.0
        peak = 0.0
    frames = samples // channels
    return {
        "samples": samples,
        "sample_rate": sample_rate,
        "duration": frames / sample_rate if sample_rate else 0.0,
        "rms": rms,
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
    if audio_duration <= 0:
        raise ValueError(f"audio_duration must be > 0, got {audio_duration}")
    total_chars = sum(max(1, len(s)) for s in segments)
    if audio_duration <= 0.30:
        start = min(0.04, audio_duration * 0.1)
        end_limit = max(start + min(0.02, audio_duration * 0.2), audio_duration * 0.95)
    else:
        start = 0.08
        end_limit = min(audio_duration - 0.04, max(start + 0.1, audio_duration - 0.08))
    end_limit = min(audio_duration, max(start + 1e-3, end_limit))
    span = max(1e-3, end_limit - start)
    cues: list[dict] = []
    cursor = start
    min_slice = max(1e-4, span / max(1, len(segments)) * 0.5)
    for index, segment in enumerate(segments):
        if index == len(segments) - 1:
            cue_end = end_limit
        else:
            share = span * max(1, len(segment)) / total_chars
            cue_end = min(end_limit, cursor + share)
        if cue_end <= cursor:
            cue_end = min(audio_duration, cursor + min_slice)
        cues.append({"start": cursor, "end": cue_end, "text": segment})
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

    The frame count is the model-facing value; it must be 4n+1 in 9..129.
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
    raw_frames = max(ssot.MIN_NUM_FRAMES, int(math.ceil(required_duration * fps_float - 1e-9)))
    frames = next_valid_frame_count(raw_frames)
    if frames > ssot.HARD_MAX_FRAMES:
        raise ValueError(
            f"narration needs {frames} frames at {fps} fps, above the {ssot.HARD_MAX_FRAMES}-frame limit; "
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
    atomic_write_text(path, "\n".join(lines), allow_overwrite=False, encoding="utf-8")


_FONT_CACHE: dict[tuple[str, int], ImageFont.FreeTypeFont] = {}


def _is_variable_font(candidate: Path) -> bool:
    lower = candidate.name.lower()
    return lower.endswith("-vf.ttf") or lower.endswith("_vf.ttf")


_FALLBACK_FONT_WARNED: bool = False


def choose_font(font_path: Path, size: int) -> ImageFont.FreeTypeFont:
    global _FALLBACK_FONT_WARNED
    if is_unc_path(font_path):
        raise ValueError(f"Refusing UNC network font path: {font_path}")
    candidates: list[Path] = []
    # 若显式传入的是用户自定义的合法非商业兜底字体，优先使用；否则优先探测开源静态字体
    fallback_set = {str(p).lower() for p in ssot.FALLBACK_SYSTEM_FONT_CANDIDATES}
    if str(font_path).lower() not in fallback_set:
        candidates.append(font_path)
    for p in ssot.OPENSOURCE_STATIC_FONT_CANDIDATES:
        if p not in candidates:
            candidates.append(p)
    for p in (DEFAULT_FONT, font_path, *ssot.FALLBACK_SYSTEM_FONT_CANDIDATES):
        if p not in candidates:
            candidates.append(p)
    for candidate in candidates:
        if is_unc_path(candidate) or _is_variable_font(candidate) or not candidate.is_file():
            continue
        key = (str(candidate), int(size))
        cached = _FONT_CACHE.get(key)
        if cached is not None:
            return cached
        try:
            loaded = ImageFont.truetype(str(candidate), int(size), index=0)
            _FONT_CACHE[key] = loaded
            if str(candidate).lower() in fallback_set and not _FALLBACK_FONT_WARNED:
                _FALLBACK_FONT_WARNED = True
                print(
                    f"NOTICE: 未找到开源静态字体 Noto Sans SC，正在回退使用系统字体: {candidate}",
                    file=sys.stderr,
                )
            return loaded
        except OSError:
            continue
    raise FileNotFoundError("No usable Chinese TrueType static font found")


_NO_LINE_START_PUNCT = frozenset("，。！？；：、,.!?;:》」）】’”")


def _wrap_subtitle_lines(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont,
    max_width: int,
) -> list[str]:
    paragraphs = [p for p in text.splitlines() if p.strip()] or [text.strip()]
    lines: list[str] = []
    for para in paragraphs:
        current = ""
        last_space = -1
        for ch in para:
            candidate = current + ch
            bbox = draw.textbbox((0, 0), candidate, font=font, stroke_width=1)
            if (bbox[2] - bbox[0]) <= max_width or not current:
                current = candidate
                if ch.isspace():
                    last_space = len(current) - 1
                continue
            if last_space > 0 and last_space >= len(current) // 2:
                head = current[:last_space].rstrip()
                tail = current[last_space + 1 :]
                lines.append(head)
                current = (tail + ch).lstrip()
                last_space = -1
            elif ch in _NO_LINE_START_PUNCT:
                lines.append(current + ch)
                current = ""
                last_space = -1
            else:
                lines.append(current)
                current = ch
                last_space = -1
        if current:
            lines.append(current)
    return lines or [text]


def render_subtitle_overlay(
    image_size: tuple[int, int],
    text: str,
    font_path: Path,
    base_size: int,
) -> Image.Image:
    width, height = image_size
    overlay = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    max_text_width = max(80, int(width * 0.88) - 28)
    max_block_height = max(40, int(height * 0.34))
    size = max(14, int(base_size))
    font = choose_font(font_path, size)
    lines: list[str] = []
    bbox = (0, 0, 0, 0)
    spacing = 4
    while True:
        lines = _wrap_subtitle_lines(draw, text, font, max_text_width)
        joined = "\n".join(lines)
        spacing = max(4, int(size * 0.2))
        bbox = draw.multiline_textbbox((0, 0), joined, font=font, stroke_width=1, spacing=spacing, align="center")
        box_w = bbox[2] - bbox[0]
        box_h = bbox[3] - bbox[1]
        if (box_w <= max_text_width and box_h <= max_block_height) or size <= 14:
            break
        size = max(14, size - 2)
        font = choose_font(font_path, size)
    joined = "\n".join(lines)
    text_width = bbox[2] - bbox[0]
    text_height = bbox[3] - bbox[1]
    pad_x, pad_y = 14, 8
    target_center_y = int(height * 0.84)
    min_top = 8 + pad_y
    max_bottom = height - 8 - pad_y
    top = target_center_y - text_height // 2
    if top + text_height > max_bottom:
        top = max_bottom - text_height
    if top < min_top:
        top = min_top
    x = max(pad_x + 4 - bbox[0], (width - text_width) // 2 - bbox[0])
    y = top - bbox[1]
    rect_left = max(4, x + bbox[0] - pad_x)
    rect_top = max(4, y + bbox[1] - pad_y)
    rect_right = min(width - 4, x + bbox[2] + pad_x)
    rect_bottom = min(height - 4, y + bbox[3] + pad_y)
    draw.rounded_rectangle(
        [rect_left, rect_top, rect_right, rect_bottom],
        radius=8,
        fill=(0, 0, 0, 155),
    )
    draw.multiline_text(
        (x, y),
        joined,
        font=font,
        fill=(255, 255, 255, 255),
        stroke_width=1,
        stroke_fill=(0, 0, 0, 255),
        spacing=spacing,
        align="center",
    )
    return overlay


def draw_subtitle(image: Image.Image, text: str, font_path: Path, base_size: int) -> Image.Image:
    rgba = image.convert("RGBA")
    overlay = render_subtitle_overlay(rgba.size, text, font_path, base_size)
    return Image.alpha_composite(rgba, overlay).convert("RGB")


# ---------------------------------------------------------------------------
# ComfyUI server and API


def http_json(url: str, data: dict | None = None, timeout: int = 30) -> Any:
    body = None
    headers = {}
    if data is not None:
        body = json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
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


_PORT_LOCKS_HELD: dict[int, Path] = {}


def _port_lock_dir() -> Path:
    return ROOT / "temp" / ".port_locks"


def _release_port_lock(port: int | None) -> None:
    if port is None:
        return
    lock_path = _PORT_LOCKS_HELD.pop(port, None)
    if lock_path is not None:
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass


def find_port() -> int:
    lock_dir = _port_lock_dir()
    lock_dir.mkdir(parents=True, exist_ok=True)
    for port in range(8188, 8210):
        lock_path = lock_dir / f"port_{port}.lock"
        # 清理超过 12 小时或已死亡 PID 的陈旧锁
        if lock_path.exists():
            try:
                content = lock_path.read_text(encoding="utf-8", errors="ignore").strip()
                if content.isdigit():
                    old_pid = int(content)
                    if old_pid != os.getpid():
                        # 若端口已空闲，尝试通过 os.kill(pid, 0) 检查存活；若不存活则清理旧锁
                        alive = False
                        try:
                            os.kill(old_pid, 0)
                            alive = True
                        except OSError:
                            alive = False
                        if not alive and port_free(port):
                            lock_path.unlink(missing_ok=True)
            except OSError:
                pass
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            continue
        except OSError:
            continue
        try:
            os.write(fd, str(os.getpid()).encode("ascii"))
        finally:
            os.close(fd)
        if port_free(port):
            _PORT_LOCKS_HELD[port] = lock_path
            return port
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass
    raise RuntimeError("No free localhost port in 8188..8209")


def _rewrite_comfyui_yaml_block(content: str, models_posix: str) -> str:
    """只读解析 YAML 文本：仅在顶层 `comfyui:` 块内更新 `base_path:`，绝不破坏前置或同级其他配置块。"""
    lines = content.splitlines(keepends=True)
    out: list[str] = []
    in_comfy_block = False
    replaced = False
    for line in lines:
        stripped = line.lstrip(" \t")
        indent = len(line) - len(stripped)
        is_comment_or_blank = not stripped.strip() or stripped.startswith("#")
        if not is_comment_or_blank and indent == 0:
            if re.match(r"^comfyui:\s*(#.*)?$", stripped.rstrip("\r\n")):
                in_comfy_block = True
            else:
                in_comfy_block = False
        if in_comfy_block and not is_comment_or_blank and indent > 0:
            m = re.match(r"^(\s*base_path:\s*)(.*?)(\r?\n?)$", line)
            if m:
                out.append(f"{m.group(1)}{models_posix}{m.group(3)}")
                replaced = True
                continue
        out.append(line)
    if replaced:
        return "".join(out)
    # 若原文件中不含 comfyui.base_path，则追加独立 comfyui 块
    sep = "" if (not content or content.endswith("\n")) else "\n"
    return (
        content
        + sep
        + "comfyui:\n"
        + f"    base_path: {models_posix}\n"
        + "    is_default: true\n"
        + "    diffusion_models: diffusion_models\n"
        + "    text_encoders: text_encoders\n"
        + "    vae: vae\n"
    )


def build_runtime_extra_model_paths(extra_yaml: Path, models_dir: Path, runtime_yaml: Path) -> Path:
    """基于原 extra_model_paths.yaml（只读）或标准模板在临时目录生成隔离运行时配置，绝不修改 tools/ 下原文件。"""
    models_posix = models_dir.as_posix()
    if extra_yaml.is_file():
        content = extra_yaml.read_text(encoding="utf-8", errors="replace")
        new_content = _rewrite_comfyui_yaml_block(content, models_posix)
    else:
        new_content = (
            "comfyui:\n"
            f"    base_path: {models_posix}\n"
            "    is_default: true\n"
            "    diffusion_models: diffusion_models\n"
            "    text_encoders: text_encoders\n"
            "    vae: vae\n"
        )
    atomic_write_text(runtime_yaml, new_content, allow_overwrite=True, encoding="utf-8")
    return runtime_yaml


def sync_extra_model_paths(extra_yaml: Path, models_dir: Path, runtime_yaml: Path | None = None) -> bool:
    """兼容接口：废除原地修改 extra_model_paths.yaml，改为只读检查并仅在提供 runtime_yaml 时写出临时配置。"""
    if runtime_yaml is not None:
        build_runtime_extra_model_paths(extra_yaml, models_dir, runtime_yaml)
        return True
    return False


def _win32_descendant_pids(root_pid: int) -> list[int]:
    """Snapshot active child/descendant PIDs for root_pid via Windows Toolhelp32."""
    if os.name != "nt":
        return []
    try:
        import ctypes
        from ctypes import wintypes

        TH32CS_SNAPPROCESS = 0x00000002
        INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

        class PROCESSENTRY32W(ctypes.Structure):
            _fields_ = [
                ("dwSize", wintypes.DWORD),
                ("cntUsage", wintypes.DWORD),
                ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.c_void_p),
                ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD),
                ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", wintypes.LONG),
                ("dwFlags", wintypes.DWORD),
                ("szExeFile", wintypes.WCHAR * 260),
            ]

        kernel32 = ctypes.windll.kernel32
        snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if not snap or snap == INVALID_HANDLE_VALUE:
            return []
        children: dict[int, list[int]] = {}
        try:
            entry = PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
            ok = kernel32.Process32FirstW(snap, ctypes.byref(entry))
            while ok:
                children.setdefault(int(entry.th32ParentProcessID), []).append(int(entry.th32ProcessID))
                ok = kernel32.Process32NextW(snap, ctypes.byref(entry))
        finally:
            kernel32.CloseHandle(snap)
        out: list[int] = []
        queue = list(children.get(int(root_pid), ()))
        seen = {int(root_pid)}
        while queue:
            pid = queue.pop(0)
            if pid in seen or pid <= 0:
                continue
            seen.add(pid)
            out.append(pid)
            queue.extend(children.get(pid, ()))
        return out
    except Exception:
        return []


def terminate_and_kill_process(proc: subprocess.Popen | None, term_timeout: float = 5.0, kill_timeout: float = 5.0) -> list[Exception]:
    """尽最大努力终止子进程及其子进程树，杜绝孤儿/僵尸进程残留。

    阶段 A: 尝试优雅终止 (terminate) 并等待有限时间；
    阶段 B: 若仍有残留或超时未退出则强制结束进程树（Windows 使用 taskkill /T /F 并补强 kill）并确认退出；
    若进程为 None 或已退出则安全跳过。返回清理过程中的所有异常列表，绝不向外抛出异常以防掩盖原始业务异常。
    """
    errors: list[Exception] = []
    if proc is None:
        return errors
    try:
        if proc.poll() is not None:
            return errors
    except Exception as exc:
        errors.append(exc)

    pid = getattr(proc, "pid", None)
    real_pid = pid if (isinstance(pid, int) and not isinstance(pid, bool) and pid > 0) else None
    descendants = _win32_descendant_pids(real_pid) if real_pid is not None else []

    # 1. 尝试优雅终止
    try:
        proc.terminate()
    except Exception as exc:
        errors.append(exc)

    # 2. 等待优雅退出
    timed_out = False
    try:
        proc.wait(timeout=term_timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
    except Exception as exc:
        errors.append(exc)
        timed_out = True

    # 3. 清理残留子进程树（含快速 terminate 后残留的孙进程）并强制 kill 兜底
    if os.name == "nt":
        kill_targets: list[int] = []
        if timed_out and real_pid is not None:
            kill_targets.append(real_pid)
        for dpid in descendants:
            if dpid not in kill_targets:
                kill_targets.append(dpid)
        for tpid in kill_targets:
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(tpid), "/T", "/F"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=5,
                )
            except Exception as exc:
                errors.append(exc)

    if not timed_out:
        return errors

    try:
        if proc.poll() is None:
            proc.kill()
    except Exception as exc:
        errors.append(exc)

    # 4. 等待确认杀死
    try:
        proc.wait(timeout=kill_timeout)
    except Exception as exc:
        errors.append(exc)

    return errors


def close_handles_independently(*handles: Any) -> list[Exception]:
    """独立关闭多个文件/流句柄，确保单个句柄的关闭异常绝不阻断后续句柄的释放。

    返回关闭过程中捕获的所有异常列表。
    """
    errors: list[Exception] = []
    for h in handles:
        if h is not None and hasattr(h, "close"):
            try:
                h.close()
            except Exception as exc:
                errors.append(exc)
    return errors


def start_comfy(port: int, clips_dir: Path, temp_dir: Path, max_wait_seconds: float = 180.0) -> tuple[subprocess.Popen, Any, Any]:
    if not EMBEDDED_PYTHON.is_file() or not COMFY_MAIN.is_file():
        raise FileNotFoundError("ComfyUI portable python/main.py not found")

    # 仅在临时目录生成 runtime YAML 并透传，绝不原地修改 tools/ 下的 extra_model_paths.yaml；失败立即中止
    extra_yaml = PORTABLE / "ComfyUI" / "extra_model_paths.yaml"
    runtime_extra_yaml = temp_dir / "extra_model_paths.runtime.yaml"
    build_runtime_extra_model_paths(extra_yaml, ROOT / "models", runtime_extra_yaml)

    comfy_user_dir = temp_dir / "comfy_user"
    comfy_temp_dir = temp_dir / "comfy_temp"
    comfy_user_dir.mkdir(parents=True, exist_ok=True)
    comfy_temp_dir.mkdir(parents=True, exist_ok=True)

    stdout_path = temp_dir / "comfyui.stdout.log"
    stderr_path = temp_dir / "comfyui.stderr.log"
    for p in (stdout_path, stderr_path):
        if p.exists():
            raise FileExistsError(f"Refusing to overwrite: {p}")

    stdout = None
    stderr = None
    proc = None
    try:
        stdout = stdout_path.open("w", encoding="utf-8")
        stderr = stderr_path.open("w", encoding="utf-8")
        cmd = [
            str(EMBEDDED_PYTHON),
            "-s",
            str(COMFY_MAIN),
            "--windows-standalone-build",
            "--disable-auto-launch",
            "--disable-assets",
            "--offline",
            "--listen",
            "127.0.0.1",
            "--port",
            str(port),
            "--output-directory",
            str(clips_dir),
            "--user-directory",
            str(comfy_user_dir),
            "--temp-directory",
            str(comfy_temp_dir),
            "--extra-model-paths-config",
            str(runtime_extra_yaml),
        ]
        creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        proc = subprocess.Popen(
            cmd,
            cwd=str(PORTABLE),
            stdout=stdout,
            stderr=stderr,
            creationflags=creationflags,
        )
        deadline = time.time() + max_wait_seconds
        while time.time() < deadline:
            if proc.poll() is not None:
                try:
                    if stderr is not None:
                        stderr.flush()
                except Exception:
                    pass
                tail = ""
                try:
                    tail = stderr_path.read_text(encoding="utf-8", errors="replace")[-4000:]
                except Exception:
                    pass
                raise RuntimeError(f"ComfyUI exited early ({proc.returncode}):\n{tail}")
            health = server_health(port)
            if health is not None:
                if proc.poll() is not None:
                    raise RuntimeError(f"Port {port} responded after owned ComfyUI process exited ({proc.returncode})")
                # 阶段 B：服务成功就绪，转交资源所有权给调用方
                return proc, stdout, stderr
            time.sleep(2)

        raise TimeoutError(f"ComfyUI did not become ready within {max_wait_seconds} seconds")
    except BaseException as exc:
        # 阶段 A：启动失败/异常/超时，执行严格且独立的资源回收并释放端口锁
        cleanup_errors: list[Exception] = []
        if proc is not None:
            cleanup_errors.extend(terminate_and_kill_process(proc, term_timeout=5.0, kill_timeout=5.0))
        cleanup_errors.extend(close_handles_independently(stdout, stderr))
        _release_port_lock(port)
        if cleanup_errors:
            note_lines = [f"[start_comfy cleanup error] {type(e).__name__}: {e}" for e in cleanup_errors]
            if hasattr(exc, "add_note"):
                try:
                    exc.add_note("\n".join(note_lines))
                except Exception:
                    pass
            else:
                setattr(exc, "__cleanup_errors__", cleanup_errors)
        raise


def stop_comfy(proc: subprocess.Popen | None, stdout: Any, stderr: Any, port: int | None = None) -> None:
    if proc is not None:
        terminate_and_kill_process(proc, term_timeout=15.0, kill_timeout=10.0)
    close_handles_independently(stdout, stderr)
    _release_port_lock(port)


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
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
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


def generate_clip(
    port: int,
    project: dict,
    shot: dict,
    clips_dir: Path,
    temp_dir: Path,
    timeout: int,
    comfy_proc: subprocess.Popen | None = None,
) -> dict:
    shot_temp = temp_dir / f"shot_{shot['id']}"
    shot_temp.mkdir(parents=True, exist_ok=False)
    workflow = build_workflow(project, shot)
    request_path = shot_temp / "request.json"
    write_json(request_path, workflow)
    if comfy_proc is not None and comfy_proc.poll() is not None:
        raise RuntimeError(f"ComfyUI exited before prompt submission ({comfy_proc.returncode})")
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
        if comfy_proc is not None and comfy_proc.poll() is not None:
            raise RuntimeError(f"ComfyUI exited unexpectedly during {shot['id']} ({comfy_proc.returncode})")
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
                raise RuntimeError(f"ComfyUI generation failed: {json.dumps(status, ensure_ascii=False, allow_nan=False)}")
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
                                clip_sha = sha256_file(candidate)
                                try:
                                    atomic_write_text(candidate.with_suffix(".sha256"), clip_sha + "\n", allow_overwrite=True, encoding="utf-8")
                                except Exception:
                                    pass
                                return {
                                    "shot_id": shot["id"],
                                    "path": str(candidate),
                                    "bytes": candidate.stat().st_size,
                                    "sha256": clip_sha,
                                    "probe": {k: str(v) for k, v in info.items()},
                                    "frames": frames,
                                    "requested_num_frames": int(shot.get("requested_num_frames", shot["num_frames"])),
                                    "effective_num_frames": int(shot["num_frames"]),
                                    "cache_key": shot_cache_key(project, shot),
                                    "prompt_id": prompt_id,
                                }
                            time.sleep(0.5)
                        raise RuntimeError(f"Output listed but missing: {candidate}")
                raise RuntimeError(f"No video output found in history: {json.dumps(outputs, ensure_ascii=False, allow_nan=False)[:1000]}")
        time.sleep(2)
    raise TimeoutError(f"ComfyUI generation exceeded {timeout} seconds for {shot['id']}")


# ---------------------------------------------------------------------------
# TTS and shot composition


def _read_exact(stream: Any, size: int) -> bytes:
    chunks: list[bytes] = []
    remaining = size
    while remaining > 0:
        part = stream.read(remaining)
        if not part:
            break
        chunks.append(part)
        remaining -= len(part)
    return b"".join(chunks)


def _drain_pipes_and_wait(*proc_specs: tuple[subprocess.Popen, int]) -> list[str]:
    """在循环读写完成后并发排空多个子进程的 stderr，再按各自 timeout wait，杜绝管道缓冲区阻塞死锁。"""
    def _drain_single(proc: subprocess.Popen, buf: list[str]) -> None:
        if proc.stderr is not None:
            try:
                buf.append(proc.stderr.read().decode("utf-8", errors="replace"))
            except Exception as exc:
                buf.append(f"[stderr read error: {exc}]")
        else:
            buf.append("")

    buffers: list[list[str]] = [[] for _ in proc_specs]
    threads: list[threading.Thread] = []
    for (proc, _), buf in zip(proc_specs, buffers):
        t = threading.Thread(target=_drain_single, args=(proc, buf), daemon=True)
        t.start()
        threads.append(t)
    for t in threads:
        t.join(timeout=30.0)
    for proc, timeout in proc_specs:
        proc.wait(timeout=timeout)
    return ["".join(buf) for buf in buffers]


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
    result = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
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
    atomic_write_text(narration_path, shot["narration"] + "\n", allow_overwrite=False, encoding="utf-8")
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
        extra = {}
        if int(entry["effective_num_frames"]) > 81:
            extra["quality_warning"] = (
                "effective_num_frames > 81 (above Wan2.1 1.3B native 81-frame window; "
                "long single shots risk diffusion texture degradation)"
            )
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
            **extra,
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
    if shot_dir.exists():
        raise FileExistsError(f"Refusing to overwrite: {shot_dir}")
    shot_temp = temp_dir / f"shot_{shot['id']}"
    preview_path = shot_temp / "preview.png"
    if preview_path.exists():
        raise FileExistsError(f"Refusing to overwrite: {preview_path}")
    wav_path = Path(prepared_audio["wav"])
    audio_duration = float(prepared_audio["audio_duration"])
    audio, sample_rate = read_wav_mono16(wav_path)
    if audio_duration <= 0.1:
        raise ValueError(f"TTS audio too short for {shot['id']}: {audio_duration}")
    in_audio_64 = audio.astype(np.float64)
    in_rms = float(math.sqrt(float(np.mean(in_audio_64 * in_audio_64)))) if in_audio_64.size else 0.0
    in_peak = float(np.max(np.abs(in_audio_64))) if in_audio_64.size else 0.0
    if in_rms < 0.005 or in_peak < 0.05:
        raise ValueError(f"Input TTS audio looks silent for {shot['id']}: rms={in_rms:.6f}, peak={in_peak:.6f}")

    video_info = probe_video(source)
    fps_float = float(project["fps"])
    if abs(float(video_info["fps"]) - fps_float) > 0.01:
        raise ValueError(f"Source fps mismatch for {shot['id']}: {video_info['fps']} != {fps_float}")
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
    target_samples = int(round(final_duration * sample_rate))
    if len(audio) > target_samples:
        raise ValueError(
            f"refusing to truncate audio for {shot['id']}: "
            f"{len(audio)} samples > {target_samples} target samples"
        )
    source_frames = count_video_frames(source)
    if source_frames < target_frames:
        raise RuntimeError(
            f"source frames {source_frames} < required {target_frames} for {shot['id']}; "
            "refusing to duplicate the last frame"
        )
    cues = build_cues(shot["subtitle"], audio_duration)
    validate_cues(cues, audio_duration, shot["id"])

    shot_temp.mkdir(parents=True, exist_ok=True)
    preview_index = max(0, min(target_frames - 1, int(((cues[0]["start"] + cues[0]["end"]) / 2) * fps_float)))
    font_size = max(22, int(height * 0.07))
    subtitle_font = Path(project["subtitle_font"])
    ffmpeg = find_ffmpeg()
    log_event(
        temp_dir / "run_log.jsonl",
        "compose_start",
        shot=shot["id"],
        source=str(source),
        audio_duration=audio_duration,
        source_frames=source_frames,
        target_frames=target_frames,
    )

    stage_dir = out_dir / f".staging_shot_{shot['id']}_{os.getpid()}_{uuid.uuid4().hex[:8]}"
    stage_dir.mkdir(parents=True, exist_ok=False)
    padded_wav = shot_temp / f"voice_padded_{os.getpid()}_{uuid.uuid4().hex[:8]}.wav"
    stage_srt = stage_dir / "shot.srt"
    stage_mp4 = stage_dir / "shot_with_voice_subs.mp4"
    dec_proc: subprocess.Popen | None = None
    enc_proc: subprocess.Popen | None = None
    try:
        write_srt(cues, stage_srt)
        padded = np.pad(audio, (0, target_samples - len(audio))) if len(audio) < target_samples else audio
        pcm16 = np.clip(np.round(padded * 32768.0), -32768, 32767).astype("<i2")
        with wave.open(str(padded_wav), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sample_rate)
            wf.writeframes(pcm16.tobytes())

        dec_cmd = [
            str(ffmpeg),
            "-v",
            "error",
            "-i",
            str(source),
            "-frames:v",
            str(target_frames),
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "pipe:1",
        ]
        enc_cmd = [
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
            str(int(project["fps"])),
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
        ]
        dec_proc = subprocess.Popen(dec_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        enc_proc = subprocess.Popen(enc_cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        assert dec_proc.stdout is not None and enc_proc.stdin is not None
        frame_bytes = width * height * 3
        overlay_cache: dict[str, Image.Image] = {}
        try:
            for index in range(target_frames):
                raw_frame = _read_exact(dec_proc.stdout, frame_bytes)
                if len(raw_frame) != frame_bytes:
                    raise RuntimeError(
                        f"source frames {index} < required {target_frames} for {shot['id']}; "
                        "refusing to duplicate the last frame"
                    )
                image = Image.frombytes("RGB", (width, height), raw_frame)
                timestamp = index / fps_float
                active = next((cue for cue in cues if cue["start"] <= timestamp <= cue["end"]), None)
                if active is not None:
                    sub_text = active["text"]
                    overlay = overlay_cache.get(sub_text)
                    if overlay is None:
                        overlay = render_subtitle_overlay((width, height), sub_text, subtitle_font, font_size)
                        overlay_cache[sub_text] = overlay
                    image = Image.alpha_composite(image.convert("RGBA"), overlay).convert("RGB")
                if index == preview_index:
                    image.save(preview_path, format="PNG")
                enc_proc.stdin.write(image.tobytes())
            enc_proc.stdin.close()
        finally:
            if dec_proc.stdout is not None:
                dec_proc.stdout.close()

        dec_stderr, enc_stderr = _drain_pipes_and_wait((dec_proc, 60), (enc_proc, 180))
        dec_rc = dec_proc.returncode
        enc_rc = enc_proc.returncode
        if dec_rc != 0:
            raise RuntimeError(f"FFmpeg decode failed ({dec_rc}) for {shot['id']}: {dec_stderr.strip()}")
        if enc_rc != 0:
            raise RuntimeError(f"FFmpeg encode failed ({enc_rc}) for {shot['id']}: {enc_stderr.strip()}")

        a_stats = audio_stats(stage_mp4)
        frames = count_video_frames(stage_mp4)
        if a_stats["rms"] < 0.005 or a_stats["peak"] < 0.05:
            raise ValueError(f"Output audio looks silent for {shot['id']}: {a_stats}")
        if frames != target_frames:
            raise ValueError(f"Frame count mismatch for {shot['id']}: {frames} != {target_frames}")

        mp4_path = shot_dir / "shot_with_voice_subs.mp4"
        srt_path = shot_dir / "shot.srt"
        result = {
            "shot_id": shot["id"],
            "source": str(source),
            "source_duration": video_info["duration"],
            "mp4": str(mp4_path),
            "mp4_bytes": stage_mp4.stat().st_size,
            "mp4_sha256": sha256_file(stage_mp4),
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
        write_json(stage_dir / "result.json", result)
        if shot_dir.exists():
            raise FileExistsError(f"Refusing to overwrite: {shot_dir}")
        os.replace(stage_dir, shot_dir)
        log_event(temp_dir / "run_log.jsonl", "compose_done", shot=shot["id"], **{k: v for k, v in result.items() if k not in ("cues", "tts_stdout")})
        return result
    except BaseException:
        terminate_and_kill_process(dec_proc, term_timeout=2.0, kill_timeout=2.0)
        terminate_and_kill_process(enc_proc, term_timeout=2.0, kill_timeout=2.0)
        shutil.rmtree(stage_dir, ignore_errors=True)
        raise
    finally:
        for p in (dec_proc, enc_proc):
            if p is not None:
                close_handles_independently(getattr(p, "stdin", None), getattr(p, "stdout", None), getattr(p, "stderr", None))
        try:
            padded_wav.unlink(missing_ok=True)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Final concatenation


def validate_final_timeline(path: Path, expected_frames: int, expected_duration: float, fps: int) -> dict:
    """Decode the final file and enforce a continuous CFR timeline plus audio sanity.

    This gate intentionally rejects a file that merely exists: frame count,
    first PTS, every frame interval, duration and audio presence are checked.
    Black/duplicate-frame counts are reported as warnings, not hard failures.
    """
    if expected_frames <= 0 or fps <= 0:
        raise ValueError("expected_frames and fps must be positive")
    meta = _run_ffprobe_json(
        [
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height,duration,time_base",
            "-show_entries",
            "frame=best_effort_timestamp_time,pts_time,pkt_pts_time",
            str(path),
        ],
        timeout=120,
    )
    streams = meta.get("streams") or []
    if not streams:
        raise ValueError(f"No video stream in final: {path}")
    vstream = streams[0]
    width = int(vstream.get("width") or 0)
    height = int(vstream.get("height") or 0)
    if width <= 0 or height <= 0:
        raise ValueError(f"Invalid video dimensions in final: {width}x{height}")
    raw_stream_dur = vstream.get("duration")
    stream_duration = float(raw_stream_dur) if raw_stream_dur not in (None, "N/A", "") else None

    frame_pts: list[float] = []
    for frame in meta.get("frames") or []:
        pts_raw = frame.get("best_effort_timestamp_time")
        if pts_raw in (None, "N/A", ""):
            pts_raw = frame.get("pts_time")
        if pts_raw in (None, "N/A", ""):
            pts_raw = frame.get("pkt_pts_time")
        if pts_raw in (None, "N/A", ""):
            raise ValueError("Final video contains a frame without PTS")
        frame_pts.append(float(pts_raw))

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

    ffmpeg = find_ffmpeg()
    dec_proc: subprocess.Popen | None = None
    black_frames = 0
    duplicate_runs = 0
    current_dup_run = 0
    previous_digest: str | None = None
    frame_bytes = width * height * 3
    decoded_frames = 0
    try:
        dec_proc = subprocess.Popen(
            [str(ffmpeg), "-v", "error", "-i", str(path), "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        assert dec_proc.stdout is not None
        while True:
            buf = _read_exact(dec_proc.stdout, frame_bytes)
            if not buf:
                break
            if len(buf) != frame_bytes:
                raise ValueError(f"Final video truncated during decode: expected {frame_bytes} bytes, got {len(buf)}")
            decoded_frames += 1
            arr = np.frombuffer(buf, dtype=np.uint8).reshape((height, width, 3))
            if float(arr.mean()) < 8.0 and float(arr.std()) < 3.0:
                black_frames += 1
            digest = hashlib.sha256(arr[::8, ::8].tobytes()).hexdigest()
            if digest == previous_digest:
                current_dup_run += 1
                duplicate_runs = max(duplicate_runs, current_dup_run)
            else:
                current_dup_run = 0
                previous_digest = digest
        (dec_stderr,) = _drain_pipes_and_wait((dec_proc, 60))
        dec_rc = dec_proc.returncode
        if dec_rc != 0:
            raise ValueError(f"FFmpeg final decode failed ({dec_rc}): {dec_stderr.strip()}")
        if decoded_frames != expected_frames:
            raise ValueError(f"Final decoded frame count mismatch: {decoded_frames} != {expected_frames}")
    except BaseException:
        terminate_and_kill_process(dec_proc, term_timeout=2.0, kill_timeout=2.0)
        raise
    finally:
        if dec_proc is not None:
            close_handles_independently(getattr(dec_proc, "stdout", None), getattr(dec_proc, "stderr", None))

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

    staged_final = out_dir / f".staging_final_{os.getpid()}_{uuid.uuid4().hex[:8]}.mp4"
    cmd = [str(ffmpeg), "-hide_banner", "-loglevel", "error", "-y"]
    for shot in shots:
        cmd.extend(["-i", str(Path(shot["mp4"]).resolve())])
    cmd.extend([
        "-filter_complex", ";".join(graph), "-map", "[v]", "-map", "[a]",
        "-r", str(fps), "-fps_mode", "cfr",
        "-c:v", "libx264", "-crf", "18", "-preset", "medium", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart",
        "-max_muxing_queue_size", "1024", str(staged_final),
    ])
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=600)
        if result.returncode != 0:
            raise RuntimeError(f"FFmpeg CFR concat failed ({result.returncode}): {result.stderr.strip()}")
        if not staged_final.is_file():
            raise RuntimeError("FFmpeg CFR concat reported success but staged final.mp4 is missing")
        info = probe_video(staged_final)
        checks = validate_final_timeline(staged_final, expected_frames, expected_duration, fps)
        if final_path.exists():
            raise FileExistsError(f"Refusing to overwrite: {final_path}")
        os.replace(staged_final, final_path)
    except BaseException:
        try:
            staged_final.unlink(missing_ok=True)
        except OSError:
            pass
        raise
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
    atomic_write_text(path, "\n".join(lines), allow_overwrite=False, encoding="utf-8")


# ---------------------------------------------------------------------------
# Commands


def cmd_validate(args: argparse.Namespace) -> int:
    if hasattr(args, "root") and args.root:
        setup_paths(args.root)
    project = load_project(Path(args.project))
    print(json.dumps(project, ensure_ascii=False, indent=2, allow_nan=False))
    return 0


MODEL_MIN_BYTES = {
    "wan2.1_t2v_1.3B_fp16.safetensors": 2_500_000_000,
    "umt5_xxl_fp8_e4m3fn_scaled.safetensors": 6_000_000_000,
    "wan_2.1_vae.safetensors": 200_000_000,
}


def probe_cuda_runtime() -> dict:
    """在嵌入 Python 环境内只读探测 PyTorch 与 CUDA 设备可用性。"""
    info = {
        "torch_version": None,
        "cuda_build": None,
        "cuda_available": False,
        "device_count": 0,
        "device_name": None,
        "cuda_error": None,
    }
    if not EMBEDDED_PYTHON.is_file():
        info["cuda_error"] = "Embedded Python missing"
        return info
    try:
        if EMBEDDED_PYTHON.stat().st_size <= 1024:
            info["cuda_error"] = "Embedded Python is a non-executable stub"
            return info
    except OSError as exc:
        info["cuda_error"] = f"{type(exc).__name__}: {exc}"
        return info
    code = (
        "import json, torch; "
        "ok = bool(torch.cuda.is_available()); "
        "cnt = int(torch.cuda.device_count()) if ok else 0; "
        "print(json.dumps({'torch_version': getattr(torch, '__version__', None), "
        "'cuda_build': getattr(getattr(torch, 'version', None), 'cuda', None), "
        "'cuda_available': ok, 'device_count': cnt, "
        "'device_name': torch.cuda.get_device_name(0) if (ok and cnt > 0) else None}, allow_nan=False))"
    )
    try:
        proc = subprocess.run(
            [str(EMBEDDED_PYTHON), "-B", "-c", code],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
        )
    except Exception as exc:
        info["cuda_error"] = f"{type(exc).__name__}: {exc}"
        return info
    if proc.returncode != 0:
        msg = (proc.stderr or proc.stdout or "").strip()
        info["cuda_error"] = f"CUDA probe failed (rc={proc.returncode}): {msg[-400:]}"
        return info
    try:
        lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
        parsed = json.loads(lines[-1]) if lines else {}
    except Exception as exc:
        info["cuda_error"] = f"CUDA probe JSON parse error: {exc}"
        return info
    info["torch_version"] = parsed.get("torch_version")
    info["cuda_build"] = parsed.get("cuda_build")
    info["cuda_available"] = bool(parsed.get("cuda_available"))
    info["device_count"] = int(parsed.get("device_count") or 0)
    info["device_name"] = parsed.get("device_name")
    if not info["cuda_available"] or info["device_count"] <= 0:
        info["cuda_error"] = "torch.cuda.is_available() is False or device_count == 0"
    return info


def evaluate_doctor(args: argparse.Namespace | None = None, project_root: Path | None = None) -> dict:
    """执行环境健康检查并返回结构化诊断报告字典。"""
    if args and hasattr(args, "root") and args.root:
        setup_paths(args.root)
    elif project_root:
        setup_paths(str(project_root))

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
        "ffprobe": None,
        "ffprobe_version": None,
        "disk_free_bytes": shutil.disk_usage(ROOT).free if ROOT.exists() else None,
        "packages": {},
        "models": {},
        "models_ready": True,
        "enhance_ready": False,
        "gpu_name": None,
        "gpu_vram_total_mb": None,
        "gpu_vram_free_mb": None,
        "gpu_status": "UNAVAILABLE",
        "gpu_ready": False,
        "gpu_warning": None,
        "torch_version": None,
        "cuda_build": None,
        "cuda_available": False,
        "cuda_device_count": 0,
        "cuda_error": None,
        "project": None,
        "requirements": {},
        "missing_required": [],
        "ready": False,
    }
    for name in ("PIL", "numpy"):
        try:
            module = __import__(name)
            report["packages"][name] = getattr(module, "__version__", "present")
        except Exception as exc:
            report["packages"][name] = f"ERROR: {type(exc).__name__}: {exc}"

    all_models_ok = True
    for folder, expected in MODEL_DIRS.items():
        report["models"][folder] = {}
        for name in expected:
            p = ROOT / "models" / folder / name
            exists = p.is_file()
            size = p.stat().st_size if exists else 0
            min_bytes = MODEL_MIN_BYTES.get(name, 1)
            if not exists:
                m_status = "MISSING"
                is_complete = False
            elif size < min_bytes:
                m_status = "TRUNCATED"
                is_complete = False
            else:
                m_status = "READY"
                is_complete = True
            report["models"][folder][name] = {
                "exists": exists,
                "size_bytes": size,
                "status": m_status,
                "complete": is_complete,
            }
            if not is_complete:
                all_models_ok = False
    report["models_ready"] = all_models_ok

    # 可选增强工具探测
    rife_dir = ROOT / "tools" / "enhance" / "rife-ncnn-vulkan-20221029-windows"
    rife_exe = rife_dir / "rife-ncnn-vulkan.exe"
    rife_model = rife_dir / "rife-v4.6"
    report["enhance_ready"] = rife_exe.is_file() and rife_model.is_dir()

    # GPU 与 PyTorch CUDA 强门禁探测 (nvidia-smi + 嵌入 Python CUDA 可用性)
    smi_ok = False
    total_mb = None
    try:
        smi_bin = shutil.which("nvidia-smi") or "nvidia-smi"
        smi = subprocess.run(
            [smi_bin, "--query-gpu=name,memory.total,memory.free", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
        if smi.returncode == 0 and smi.stdout.strip():
            parts = [p.strip() for p in smi.stdout.strip().splitlines()[0].split(",")]
            if len(parts) >= 3:
                report["gpu_name"] = parts[0]
                total_mb = int(parts[1])
                report["gpu_vram_total_mb"] = total_mb
                report["gpu_vram_free_mb"] = int(parts[2])
                smi_ok = True
            elif len(parts) >= 2:
                total_mb = int(parts[0])
                report["gpu_vram_total_mb"] = total_mb
                report["gpu_vram_free_mb"] = int(parts[1])
                smi_ok = True
            else:
                report["gpu_status"] = "UNAVAILABLE"
                report["gpu_warning"] = f"nvidia-smi unexpected output: {smi.stdout.strip()}"
        else:
            report["gpu_status"] = "UNAVAILABLE"
            report["gpu_warning"] = "nvidia-smi returned non-zero or empty"
    except Exception as exc:
        report["gpu_status"] = "UNAVAILABLE"
        report["gpu_warning"] = f"nvidia-smi query unavailable: {exc}"

    cuda_info = probe_cuda_runtime()
    report["torch_version"] = cuda_info["torch_version"]
    report["cuda_build"] = cuda_info["cuda_build"]
    report["cuda_available"] = cuda_info["cuda_available"]
    report["cuda_device_count"] = cuda_info["device_count"]
    report["cuda_error"] = cuda_info["cuda_error"]
    if report["gpu_name"] is None and cuda_info.get("device_name"):
        report["gpu_name"] = cuda_info["device_name"]

    if not smi_ok:
        report["gpu_status"] = "UNAVAILABLE"
        report["gpu_ready"] = False
    elif not report["cuda_available"] or report["cuda_device_count"] <= 0:
        report["gpu_status"] = "CUDA_UNAVAILABLE"
        report["gpu_ready"] = False
        report["gpu_warning"] = (
            "nvidia-smi detected GPU, but PyTorch CUDA is unavailable: "
            f"{report['cuda_error'] or 'cuda_available=False'}"
        )
    elif total_mb is not None and total_mb < 7500:
        report["gpu_status"] = "LOW_VRAM"
        report["gpu_ready"] = True
        report["gpu_warning"] = f"Total VRAM ({total_mb}MB) is below recommended 8192MB; suggest using 640x368 resolution."
    else:
        report["gpu_status"] = "READY"
        report["gpu_ready"] = True

    try:
        ffmpeg = find_ffmpeg()
        report["ffmpeg"] = str(ffmpeg)
        version = subprocess.run(
            [str(ffmpeg), "-version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
        if version.returncode != 0:
            raise RuntimeError(f"ffmpeg -version failed ({version.returncode}): {(version.stderr or version.stdout).strip()}")
        first_line = (version.stdout or version.stderr).splitlines()[0] if (version.stdout or version.stderr) else ""
        if not first_line:
            raise RuntimeError("ffmpeg -version returned empty output")
        report["ffmpeg_version"] = first_line
    except Exception as exc:
        report["ffmpeg_error"] = f"{type(exc).__name__}: {exc}"

    try:
        ffprobe = find_ffprobe()
        report["ffprobe"] = str(ffprobe)
        pver = subprocess.run(
            [str(ffprobe), "-version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
        if pver.returncode != 0:
            raise RuntimeError(f"ffprobe -version failed ({pver.returncode}): {(pver.stderr or pver.stdout).strip()}")
        first_line = (pver.stdout or pver.stderr).splitlines()[0] if (pver.stdout or pver.stderr) else ""
        if not first_line:
            raise RuntimeError("ffprobe -version returned empty output")
        report["ffprobe_version"] = first_line
    except Exception as exc:
        report["ffprobe_error"] = f"{type(exc).__name__}: {exc}"

    if args and getattr(args, "project", None):
        try:
            report["project"] = load_project(Path(args.project))
        except Exception as exc:
            report["project_error"] = f"{type(exc).__name__}: {exc}"

    # 明确区分 GPU 生成必需条件与 RIFE 增强等可选条件
    required_checks = {
        "python": report["python_exists"],
        "comfy_ui": report["comfy_exists"],
        "sapi_script": report["sapi_exists"],
        "font": report["font_exists"],
        "ffmpeg": report["ffmpeg_version"] is not None,
        "ffprobe": report["ffprobe_version"] is not None,
        "packages": all(not str(v).startswith("ERROR") for v in report["packages"].values()),
        "models": report["models_ready"],
        "disk_10gb": (report["disk_free_bytes"] is not None and report["disk_free_bytes"] >= 10 * 1024 * 1024 * 1024),
        "gpu": report["gpu_ready"],
    }
    optional_checks = {
        "rife_enhance": report["enhance_ready"],
        "project_config": (report["project"] is not None) if (args and getattr(args, "project", None)) else None,
    }
    report["requirements"] = {"required": required_checks, "optional": optional_checks}
    report["missing_required"] = [k for k, ok in required_checks.items() if not ok]
    report["ready"] = all(required_checks.values())
    return report


def cmd_doctor(args: argparse.Namespace) -> int:
    report = evaluate_doctor(args)
    print(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))
    return 0 if report["ready"] else 2


@contextmanager
def _sigbreak_to_keyboard_interrupt():
    """On Windows, convert SIGBREAK (CTRL_BREAK_EVENT) into KeyboardInterrupt cleanly on the main thread."""
    sigbreak = getattr(signal, "SIGBREAK", None)
    if sigbreak is None or threading.current_thread() is not threading.main_thread():
        yield
        return
    prev = signal.getsignal(sigbreak)
    changed = False
    if prev == signal.SIG_DFL:
        signal.signal(sigbreak, signal.default_int_handler)
        changed = True
    ctrl_cb = None
    kernel32 = None
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            HandlerRoutine = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)

            def _on_ctrl(ctrl_type: int) -> bool:
                if ctrl_type == 1:  # CTRL_BREAK_EVENT: wake blocking Win32 waits immediately via SIGINT
                    try:
                        signal.raise_signal(signal.SIGINT)
                    except Exception:
                        pass
                    return True
                return False

            ctrl_cb = HandlerRoutine(_on_ctrl)
            kernel32 = ctypes.windll.kernel32
            if not kernel32.SetConsoleCtrlHandler(ctrl_cb, True):
                ctrl_cb = None
        except Exception:
            ctrl_cb = None
    try:
        yield
    finally:
        if ctrl_cb is not None and kernel32 is not None:
            try:
                kernel32.SetConsoleCtrlHandler(ctrl_cb, False)
            except Exception:
                pass
        if changed:
            signal.signal(sigbreak, prev)


def cmd_run(args: argparse.Namespace) -> int:
    with _sigbreak_to_keyboard_interrupt():
        return _cmd_run_impl(args)


def _cmd_run_impl(args: argparse.Namespace) -> int:
    if hasattr(args, "root") and args.root:
        setup_paths(args.root)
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
    port: int | None = None
    staged_run: Path | None = None
    started = time.time()
    try:
        prepared = prepare_project_audio(project, temp_dir, log_path)
        run_shots = runtime_shots(project, prepared)
        runtime_project = dict(project)
        runtime_project["shots"] = run_shots
        write_json(temp_dir / "project.runtime.json", runtime_project)

        ffmpeg = find_ffmpeg()
        ffmpeg_version = subprocess.run(
            [str(ffmpeg), "-version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
        if ffmpeg_version.returncode != 0:
            raise RuntimeError(f"ffmpeg -version failed ({ffmpeg_version.returncode}): {(ffmpeg_version.stderr or ffmpeg_version.stdout).strip()}")
        ff_ver_line = (ffmpeg_version.stdout or ffmpeg_version.stderr or "").splitlines()[0] if (ffmpeg_version.stdout or ffmpeg_version.stderr) else ""
        if not ff_ver_line:
            raise RuntimeError("ffmpeg -version returned empty output")
        find_ffprobe()
        log_event(log_path, "ffmpeg", path=str(ffmpeg), version=ff_ver_line)
        port = find_port()
        proc, stdout, stderr = start_comfy(port, clips_dir, temp_dir)
        health = server_health(port)
        log_event(log_path, "comfy_ready", port=port, health=health)
        models = check_models(port)
        log_event(log_path, "models_checked", models=models)
        clip_results = []
        for shot in run_shots:
            log_event(log_path, "shot_start", shot=shot["id"], effective_num_frames=shot["effective_num_frames"])
            clip = generate_clip(port, runtime_project, shot, clips_dir, temp_dir, args.timeout, comfy_proc=proc)
            clip_results.append(clip)
        stop_comfy(proc, stdout, stderr, port=port)
        proc = None
        stdout = stderr = None
        log_event(log_path, "comfy_stopped", port=port)

        composed = []
        for shot, clip in zip(run_shots, clip_results):
            composed.append(compose_shot(Path(clip["path"]), shot, runtime_project, shots_dir, temp_dir, prepared[shot["id"]]))
        stamp = f"{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}_{os.getpid()}_{uuid.uuid4().hex[:6]}"
        staged_run = out_dir / f".staging_run_{stamp}"
        staged_run.mkdir(parents=True, exist_ok=False)
        final = ffmpeg_concat(composed, staged_run, temp_dir, ffmpeg)
        staged_srt = staged_run / "final.srt"
        write_final_srt(composed, staged_srt)
        final_srt_checks = validate_final_srt(staged_srt, composed, final["media_checks"]["video_duration"])
        final_audio = audio_stats(Path(final["path"]))
        real_final_mp4 = out_dir / "final.mp4"
        real_final_srt = out_dir / "final.srt"
        real_manifest = out_dir / "manifest.json"
        final = {**final, "path": str(real_final_mp4)}
        manifest = {
            "schema_version": 2,
            "status": "ok",
            "created_at": now_iso(),
            "project_json_sha256": sha256_file(project_path),
            "project": runtime_project,
            "requested_project": project,
            "port": port,
            "elapsed_seconds": round(time.time() - started, 3),
            "prepared_audio": list(prepared.values()),
            "clips": clip_results,
            "shots": composed,
            "final": final,
            "final_srt": str(real_final_srt),
            "final_srt_sha256": sha256_file(staged_srt),
            "final_srt_checks": final_srt_checks,
            "final_audio": final_audio,
            "ffmpeg": {"path": str(ffmpeg), "version": ff_ver_line},
            "limits": {
                "no_cloud_api": True,
                "no_model_download": True,
                "no_custom_node_install": True,
                "freeze_policy": "reject_source_shortage",
            },
        }
        final_result_obj = {
            "status": "ok",
            "final": final,
            "final_srt": str(real_final_srt),
            "final_audio": final_audio,
            "manifest": str(real_manifest),
            "requested_num_frames": [s["requested_num_frames"] for s in run_shots],
            "effective_num_frames": [s["effective_num_frames"] for s in run_shots],
        }
        # 先在 staging 完成清单与结果生成，再按 manifest -> final_result -> final.srt -> final.mp4 顺序提交，杜绝半成品无清单状态
        write_json(staged_run / "manifest.json", manifest)
        write_json(staged_run / "final_result.json", final_result_obj)
        for fname in ("manifest.json", "final_result.json", "final.srt", "final.mp4"):
            os.replace(staged_run / fname, out_dir / fname)
        shutil.rmtree(staged_run, ignore_errors=True)
        staged_run = None
        log_event(log_path, "run_done", final=final["path"], final_srt=str(real_final_srt), elapsed_seconds=manifest["elapsed_seconds"])
        print(json.dumps({"status": "ok", "final": final["path"], "final_srt": str(real_final_srt), "manifest": str(real_manifest)}, ensure_ascii=False, indent=2, allow_nan=False))
        return 0
    except BaseException as exc:
        stop_comfy(proc, stdout, stderr, port=port)
        if staged_run is not None:
            shutil.rmtree(staged_run, ignore_errors=True)
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            try:
                log_event(log_path, "run_interrupted", error_type=type(exc).__name__)
            except Exception:
                pass
            raise
        failure_file = temp_dir / "failure.json"
        failure = {
            "status": "failed",
            "created_at": now_iso(),
            "error_type": type(exc).__name__,
            "error": str(exc),
            "hint": diagnose_error(exc),
            "traceback": traceback.format_exc()[-6000:],
            "out_dir": str(out_dir),
            "temp_dir": str(temp_dir),
        }
        try:
            write_json(failure_file, failure)
            log_event(log_path, "run_failed", error_type=type(exc).__name__, error=str(exc))
        except Exception:
            pass
        cli_failure = {k: v for k, v in failure.items() if k != "traceback"}
        cli_failure["failure_file"] = str(failure_file)
        print(json.dumps(cli_failure, ensure_ascii=False, indent=2, allow_nan=False), file=sys.stderr)
        return 1


def find_reusable_clip(clips_dir: Path, project: dict, shot: dict) -> dict | None:
    """Return a verified existing raw clip for this shot, or None.

    Only direct children of clips_dir are considered. The resolved path must
    stay inside clips_dir, carry a matching cache-key filename tag, match any
    recorded SHA256 digest in sidecar/manifest, and satisfy geometry + frame count.
    """
    pattern = f"shot_{shot['id']}_{shot['seed']}_*.mp4"
    expected_key = shot_cache_key(project, shot)
    tagged = re.compile(
        rf"^shot_{re.escape(str(shot['id']))}_{shot['seed']}_(\d+)f_([0-9a-f]{{12}})_"
    )
    manifest_hashes_by_name: dict[str, str] = {}
    manifest_hashes_by_path: dict[str, str] = {}
    manifest_path = clips_dir.parent / "manifest.json"
    if manifest_path.is_file():
        try:
            manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
            for item in manifest_data.get("clips") or []:
                if not isinstance(item, dict):
                    continue
                clip_p = item.get("path")
                clip_sha = item.get("sha256")
                if clip_p and clip_sha:
                    p_obj = Path(str(clip_p))
                    manifest_hashes_by_name[p_obj.name] = str(clip_sha)
                    try:
                        manifest_hashes_by_path[str(p_obj.resolve())] = str(clip_sha)
                    except OSError:
                        pass
        except Exception:
            pass

    root = clips_dir.resolve()
    for candidate in sorted(clips_dir.glob(pattern)):
        try:
            resolved = candidate.resolve()
            resolved.relative_to(root)
            if not resolved.is_file() or resolved.stat().st_size == 0:
                continue
            match = tagged.match(resolved.stem)
            if match is None:
                continue
            if int(match.group(1)) != int(shot["num_frames"]):
                continue
            if match.group(2) != expected_key:
                continue
            actual_sha = sha256_file(resolved)
            sidecar_sha = resolved.with_suffix(".sha256")
            if sidecar_sha.is_file():
                tokens = sidecar_sha.read_text(encoding="utf-8", errors="replace").strip().split()
                recorded_sidecar = tokens[0].lower() if tokens else ""
                if not re.fullmatch(r"[0-9a-f]{64}", recorded_sidecar) or recorded_sidecar != actual_sha:
                    continue
            expected_manifest_sha = manifest_hashes_by_path.get(str(resolved)) or manifest_hashes_by_name.get(resolved.name)
            if expected_manifest_sha and expected_manifest_sha != actual_sha:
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
                "sha256": actual_sha,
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


def _verify_legacy_project_identity(prior: dict, current_project: dict) -> bool:
    """对缺乏 project_json_sha256 的历史 manifest，校验项目身份（project_id 与镜头序列）是否一致。"""
    candidate = prior.get("requested_project") or prior.get("project")
    if not isinstance(candidate, dict):
        return False
    if candidate.get("project_id") != current_project.get("project_id"):
        return False
    prior_shots = candidate.get("shots")
    curr_shots = current_project.get("shots")
    if not isinstance(prior_shots, list) or not isinstance(curr_shots, list):
        return False
    if len(prior_shots) != len(curr_shots):
        return False
    for ps, cs in zip(prior_shots, curr_shots):
        if not isinstance(ps, dict) or not isinstance(cs, dict):
            return False
        if ps.get("id") != cs.get("id") or ps.get("narration") != cs.get("narration"):
            return False
    return True


def _streaming_copy(src: Path, dst: Path) -> None:
    """流式复制文件至临时目标后原子替换，避免整文件读入内存。"""
    tmp_dst = dst.parent / f".{dst.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:6]}"
    try:
        shutil.copy2(src, tmp_dst)
        os.replace(tmp_dst, dst)
    except BaseException:
        try:
            tmp_dst.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def cmd_resume(args: argparse.Namespace) -> int:
    with _sigbreak_to_keyboard_interrupt():
        return _cmd_resume_impl(args)


def _cmd_resume_impl(args: argparse.Namespace) -> int:
    if hasattr(args, "root") and args.root:
        setup_paths(args.root)
    project_path = Path(args.project).resolve()
    project = load_project(project_path)
    out_dir = Path(args.out_dir).resolve()
    temp_dir = Path(args.temp_dir).resolve()
    if not out_dir.is_dir():
        raise FileNotFoundError(f"Output directory does not exist: {out_dir}")
    if temp_dir.exists():
        raise FileExistsError(f"Temp directory already exists: {temp_dir}")

    rebuild_final = bool(getattr(args, "rebuild_final", False))
    assume_complete = bool(getattr(args, "assume_complete", False))
    final_path = out_dir / "final.mp4"
    manifest_path = out_dir / "manifest.json"
    is_rebuild = False
    prior_project_sha: str | None = None

    if final_path.exists() and not manifest_path.is_file():
        if not rebuild_final:
            payload = {
                "status": "blocked",
                "reason": "INCOMPLETE_FINAL_REBUILD_REQUIRED",
                "out_dir": str(out_dir),
                "final": str(final_path),
                "message": "final.mp4 exists without manifest.json (likely interrupted before completion); pass --rebuild-final to archive incomplete artifacts (.bak) and recover",
            }
            print(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False), file=sys.stderr)
            return 2
        is_rebuild = True
    elif not final_path.exists() and manifest_path.exists():
        if not rebuild_final:
            payload = {
                "status": "blocked",
                "reason": "INCOMPLETE_FINAL_REBUILD_REQUIRED",
                "out_dir": str(out_dir),
                "manifest": str(manifest_path),
                "message": "manifest.json exists without final.mp4; pass --rebuild-final to archive stale manifest (.bak) and recover",
            }
            print(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False), file=sys.stderr)
            return 2
        is_rebuild = True
    elif final_path.exists() and manifest_path.is_file():
        try:
            prior = json.loads(manifest_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            if not rebuild_final:
                raise RuntimeError(f"corrupt manifest.json (invalid JSON): {manifest_path}: {exc}") from exc
            prior = None
        if prior is not None and not isinstance(prior, dict):
            if not rebuild_final:
                raise RuntimeError(f"corrupt manifest.json (root is not an object): {manifest_path}")
            prior = None

        if prior is None or prior.get("status") != "ok":
            if not rebuild_final:
                raise RuntimeError(f"manifest.json is not a successful run: {manifest_path}")
            is_rebuild = True
        else:
            final_srt_existing = out_dir / "final.srt"
            if not final_srt_existing.is_file() or final_srt_existing.stat().st_size == 0:
                if not rebuild_final:
                    raise RuntimeError(f"final.mp4 exists without valid final.srt; refusing to resume: {final_srt_existing}")
                is_rebuild = True
            else:
                expected = (prior.get("final") or {}).get("sha256")
                actual = sha256_file(final_path)
                expected_srt_sha = prior.get("final_srt_sha256")
                srt_mismatch = bool(expected_srt_sha and sha256_file(final_srt_existing) != expected_srt_sha)
                if not expected or actual != expected or srt_mismatch:
                    if not rebuild_final:
                        raise RuntimeError(
                            f"final artifact hash missing or mismatch; refusing to resume: actual={actual}, expected={expected}"
                        )
                    is_rebuild = True
                else:
                    current_project_sha = sha256_file(project_path)
                    prior_project_sha = prior.get("project_json_sha256")
                    if current_project_sha == prior_project_sha:
                        print(
                            json.dumps(
                                {
                                    "status": "already_complete",
                                    "final": str(final_path),
                                    "manifest": str(manifest_path),
                                    "sha256": actual,
                                    "project_json_sha256": current_project_sha,
                                },
                                ensure_ascii=False,
                                indent=2,
                                allow_nan=False,
                            )
                        )
                        return 0
                    if prior_project_sha is None:
                        if assume_complete:
                            if not _verify_legacy_project_identity(prior, project):
                                payload = {
                                    "status": "blocked",
                                    "reason": "PROJECT_IDENTITY_MISMATCH",
                                    "out_dir": str(out_dir),
                                    "manifest": str(manifest_path),
                                    "message": "project.json identity does not match legacy manifest.json; refusing --assume-complete",
                                }
                                print(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False), file=sys.stderr)
                                return 2
                            print(
                                json.dumps(
                                    {
                                        "status": "already_complete",
                                        "final": str(final_path),
                                        "manifest": str(manifest_path),
                                        "sha256": actual,
                                        "note": "legacy manifest accepted via --assume-complete",
                                    },
                                    ensure_ascii=False,
                                    indent=2,
                                    allow_nan=False,
                                )
                            )
                            return 0
                        if not rebuild_final:
                            payload = {
                                "status": "blocked",
                                "reason": "LEGACY_MANIFEST_NO_PROJECT_HASH",
                                "out_dir": str(out_dir),
                                "manifest": str(manifest_path),
                                "message": "legacy manifest.json lacks project_json_sha256; pass --assume-complete to accept existing final.mp4 or --rebuild-final to rebuild with archive backup",
                            }
                            print(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False), file=sys.stderr)
                            return 2
                        is_rebuild = True
                    else:
                        if not rebuild_final:
                            payload = {
                                "status": "blocked",
                                "reason": "PROJECT_CHANGED_REBUILD_REQUIRED",
                                "out_dir": str(out_dir),
                                "manifest": str(manifest_path),
                                "prior_project_json_sha256": prior_project_sha,
                                "current_project_json_sha256": current_project_sha,
                                "message": "project.json changed since previous final.mp4 build; pass --rebuild-final to archive existing final files (.bak) and rebuild, or use a new --out-dir",
                            }
                            print(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False), file=sys.stderr)
                            return 2
                        is_rebuild = True

    clips_dir = out_dir / "clips"
    clips_dir.mkdir(parents=True, exist_ok=True)
    temp_dir.mkdir(parents=True, exist_ok=False)
    log_path = temp_dir / "run_log.jsonl"
    shutil.copy2(project_path, temp_dir / "project.source.json")
    write_json(temp_dir / "project.normalized.json", project)
    log_event(log_path, "resume_start", project=str(project_path), out_dir=str(out_dir), temp_dir=str(temp_dir), rebuild_final=is_rebuild)

    started = time.time()
    proc = None
    stdout = stderr = None
    port = None
    staged_out: Path | None = None
    try:
        ffmpeg = find_ffmpeg()
        ffmpeg_version = subprocess.run(
            [str(ffmpeg), "-version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
        if ffmpeg_version.returncode != 0:
            raise RuntimeError(f"ffmpeg -version failed ({ffmpeg_version.returncode}): {(ffmpeg_version.stderr or ffmpeg_version.stdout).strip()}")
        ff_ver_line = (ffmpeg_version.stdout or ffmpeg_version.stderr or "").splitlines()[0] if (ffmpeg_version.stdout or ffmpeg_version.stderr) else ""
        if not ff_ver_line:
            raise RuntimeError("ffmpeg -version returned empty output")
        find_ffprobe()
        log_event(log_path, "ffmpeg", path=str(ffmpeg), version=ff_ver_line)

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
                clip_by_id[shot["id"]] = generate_clip(port, runtime_project, shot, clips_dir, temp_dir, args.timeout, comfy_proc=proc)
            stop_comfy(proc, stdout, stderr, port=port)
            proc = None
            stdout = stderr = None
            log_event(log_path, "comfy_stopped", port=port)

        clip_results = [clip_by_id[shot["id"]] for shot in run_shots]
        stamp = f"{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}_{os.getpid()}_{uuid.uuid4().hex[:6]}"
        shots_dir = out_dir / f"shots_resume_{stamp}"
        shots_dir.mkdir(parents=True, exist_ok=False)
        composed = []
        for shot, clip in zip(run_shots, clip_results):
            composed.append(compose_shot(Path(clip["path"]), shot, runtime_project, shots_dir, temp_dir, prepared[shot["id"]]))

        staged_out = out_dir / f".staging_resume_{stamp}"
        staged_out.mkdir(parents=True, exist_ok=False)
        target_base = staged_out

        final = ffmpeg_concat(composed, target_base, temp_dir, ffmpeg)
        staged_srt = target_base / "final.srt"
        write_final_srt(composed, staged_srt)
        final_srt_checks = validate_final_srt(staged_srt, composed, final["media_checks"]["video_duration"])
        final_audio = audio_stats(Path(final["path"]))

        real_final_mp4 = out_dir / "final.mp4"
        real_final_srt = out_dir / "final.srt"
        real_manifest = out_dir / "manifest.json"
        final = {**final, "path": str(real_final_mp4)}

        manifest = {
            "schema_version": 2,
            "status": "ok",
            "created_at": now_iso(),
            "project_json_sha256": sha256_file(project_path),
            "resumed": True,
            "rebuilt_final": is_rebuild,
            "prior_project_json_sha256": prior_project_sha,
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
            "final_srt": str(real_final_srt),
            "final_srt_sha256": sha256_file(staged_srt),
            "final_srt_checks": final_srt_checks,
            "final_audio": final_audio,
            "ffmpeg": {"path": str(ffmpeg), "version": ff_ver_line},
            "limits": {
                "no_cloud_api": True,
                "no_model_download": True,
                "no_custom_node_install": True,
                "freeze_policy": "reject_source_shortage",
            },
        }
        final_result_obj = {
            "status": "ok",
            "final": final,
            "final_srt": str(real_final_srt),
            "final_audio": final_audio,
            "manifest": str(real_manifest),
            "resumed": True,
            "rebuilt_final": is_rebuild,
            "requested_num_frames": [s["requested_num_frames"] for s in run_shots],
            "effective_num_frames": [s["effective_num_frames"] for s in run_shots],
        }
        write_json(target_base / "manifest.json", manifest)
        write_json(target_base / "final_result.json", final_result_obj)
        backed_up: list[tuple[str, Path]] = []
        for fname in ("manifest.json", "final_result.json", "final.srt", "final.mp4"):
            existing = out_dir / fname
            if existing.exists():
                bak = out_dir / f"{fname}.bak.{stamp}"
                _streaming_copy(existing, bak)
                backed_up.append((fname, bak))
        replaced_names: list[str] = []
        try:
            for fname in ("manifest.json", "final_result.json", "final.srt", "final.mp4"):
                os.replace(target_base / fname, out_dir / fname)
                replaced_names.append(fname)
        except BaseException:
            # 替换中断时从备份自动回滚已替换的旧文件，维持多文件一致性
            bak_map = dict(backed_up)
            for rname in reversed(replaced_names):
                if rname in bak_map and bak_map[rname].exists():
                    try:
                        _streaming_copy(bak_map[rname], out_dir / rname)
                    except Exception:
                        pass
            raise
        shutil.rmtree(target_base, ignore_errors=True)
        staged_out = None
        if backed_up:
            log_event(log_path, "final_rebuilt_with_backup", backups=[str(b) for _, b in backed_up])
        log_event(log_path, "run_done", final=final["path"], final_srt=str(real_final_srt), elapsed_seconds=manifest["elapsed_seconds"], resumed=True)
        print(json.dumps({"status": "ok", "resumed": True, "rebuilt_final": is_rebuild, "final": final["path"], "final_srt": str(real_final_srt), "manifest": str(real_manifest)}, ensure_ascii=False, indent=2, allow_nan=False))
        return 0
    except BaseException as exc:
        stop_comfy(proc, stdout, stderr, port=port)
        if staged_out is not None:
            shutil.rmtree(staged_out, ignore_errors=True)
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            try:
                log_event(log_path, "run_interrupted", error_type=type(exc).__name__)
            except Exception:
                pass
            raise
        failure_file = temp_dir / "failure.json"
        failure = {
            "status": "failed",
            "created_at": now_iso(),
            "error_type": type(exc).__name__,
            "error": str(exc),
            "hint": diagnose_error(exc),
            "traceback": traceback.format_exc()[-6000:],
            "out_dir": str(out_dir),
            "temp_dir": str(temp_dir),
            "resumed": True,
        }
        try:
            write_json(failure_file, failure)
            log_event(log_path, "run_failed", error_type=type(exc).__name__, error=str(exc))
        except Exception:
            pass
        cli_failure = {k: v for k, v in failure.items() if k != "traceback"}
        cli_failure["failure_file"] = str(failure_file)
        print(json.dumps(cli_failure, ensure_ascii=False, indent=2, allow_nan=False), file=sys.stderr)
        return 1


def configure_utf8_stdio() -> None:
    """在未设置 PYTHONUTF8=1 的 Windows 管道模式下强制标准流使用 UTF-8。"""
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(encoding="utf-8", errors="replace")
            except Exception:
                pass


def main() -> int:
    configure_utf8_stdio()
    parser = argparse.ArgumentParser(description="Local AI video factory")
    parser.add_argument("--root", default=None, help="Root directory of ai-video-factory (overrides AI_VIDEO_FACTORY_ROOT)")
    sub = parser.add_subparsers(dest="command", required=True)
    p_validate = sub.add_parser("validate")
    p_validate.add_argument("--project", required=True)
    p_validate.add_argument("--root", default=argparse.SUPPRESS, help="Override root directory")
    p_validate.set_defaults(func=cmd_validate)
    p_doctor = sub.add_parser("doctor")
    p_doctor.add_argument("--project")
    p_doctor.add_argument("--root", default=argparse.SUPPRESS, help="Override root directory")
    p_doctor.set_defaults(func=cmd_doctor)
    p_run = sub.add_parser("run")
    p_run.add_argument("--project", required=True)
    p_run.add_argument("--out-dir", required=True)
    p_run.add_argument("--temp-dir", required=True)
    p_run.add_argument("--timeout", type=int, default=ssot.DEFAULT_TIMEOUT)
    p_run.add_argument("--root", default=argparse.SUPPRESS, help="Override root directory")
    p_run.set_defaults(func=cmd_run)
    p_resume = sub.add_parser("resume")
    p_resume.add_argument("--project", required=True)
    p_resume.add_argument("--out-dir", required=True)
    p_resume.add_argument("--temp-dir", required=True)
    p_resume.add_argument("--timeout", type=int, default=ssot.DEFAULT_TIMEOUT)
    p_resume.add_argument("--rebuild-final", action="store_true", help="Rebuild completed final.mp4 into timestamped .bak archive when project.json changed")
    p_resume.add_argument("--assume-complete", action="store_true", help="Accept legacy manifest.json missing project_json_sha256 as already_complete")
    p_resume.add_argument("--root", default=argparse.SUPPRESS, help="Override root directory")
    p_resume.set_defaults(func=cmd_resume)
    args = parser.parse_args()
    try:
        if hasattr(args, "root") and args.root:
            setup_paths(args.root)
        with _sigbreak_to_keyboard_interrupt():
            return args.func(args)
    except KeyboardInterrupt:
        print("ERROR: Interrupted by user", file=sys.stderr)
        return 130
    except Exception as exc:
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        print(f"HINT: {diagnose_error(exc)}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

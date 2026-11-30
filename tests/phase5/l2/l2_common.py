"""Shared helpers, paths, process tracking, and independent FFmpeg/FFprobe verification for Phase 5 L2 (zero PyAV)."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import math
import os
import re
import subprocess
import sys
import wave
from pathlib import Path
from typing import Any

import numpy as np
import psutil

WORK_ROOT = Path(__file__).resolve().parents[3]
SOURCE_WORKSPACE = Path(os.environ.get("AI_VIDEO_FACTORY_WORKSPACE_DIR") or WORK_ROOT)
SCRIPTS_DIR = Path(os.environ.get("AI_VIDEO_FACTORY_SCRIPTS_DIR") or (SOURCE_WORKSPACE / "scripts"))
TOOLS_ROOT = Path(os.environ.get("AI_VIDEO_FACTORY_TOOLS_ROOT") or (WORK_ROOT / "tools"))
FFMPEG_EXE = TOOLS_ROOT / "ffmpeg" / "ffmpeg-9.0.2-essentials_build" / "bin" / "ffmpeg.exe"
FFPROBE_EXE = TOOLS_ROOT / "ffmpeg" / "ffmpeg-9.0.2-essentials_build" / "bin" / "ffprobe.exe"
PYTHON_EXE = TOOLS_ROOT / "ComfyUI_windows_portable" / "python_embeded" / "python.exe"

L2_ROOT = Path(__file__).resolve().parent
FIXTURES_DIR = WORK_ROOT / "temp" / "phase5_l2_fixtures"
OUTPUTS_DIR = WORK_ROOT / "temp" / "phase5_l2_outputs"
REPORTS_DIR = WORK_ROOT / "reports" / "phase5-l2-baseline"
RAW_LOGS_DIR = REPORTS_DIR / "raw-logs"
TEST_RESULTS_DIR = REPORTS_DIR / "test-results"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
import vf_ssot as ssot


def _resolve_default_font() -> Path:
    for p in ssot.OPENSOURCE_STATIC_FONT_CANDIDATES:
        if p.is_file():
            return p
    for p in ssot.FALLBACK_SYSTEM_FONT_CANDIDATES:
        if p.is_file():
            return p
    return ssot.OPENSOURCE_STATIC_FONT_CANDIDATES[0]


DEFAULT_FONT = _resolve_default_font()


class L2AssertionFailed(AssertionError):
    """Assertion failure carrying structured diagnostic evidence for JSON/report logging."""

    def __init__(self, message: str, evidence: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.evidence = evidence or {}


def load_source_module(module_name: str):
    """Import a production script from main repo scripts without mutating sys.dont_write_bytecode."""
    target = SCRIPTS_DIR / f"{module_name}.py"
    if not target.is_file():
        raise FileNotFoundError(f"Production script missing: {target}")
    mod_key = f"_l2_prod_{module_name}"
    if mod_key in sys.modules:
        return sys.modules[mod_key]
    spec = importlib.util.spec_from_file_location(mod_key, str(target))
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load spec for {target}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_key] = mod
    spec.loader.exec_module(mod)
    return mod


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def collect_protected_hashes() -> dict[str, dict[str, dict[str, Any]]]:
    groups = {
        "scripts": SCRIPTS_DIR,
        "config": WORK_ROOT / "config",
    }
    out: dict[str, dict[str, dict[str, Any]]] = {}
    for gname, gpath in groups.items():
        entries: dict[str, dict[str, Any]] = {}
        if gpath.is_dir():
            for f in sorted(gpath.rglob("*")):
                if f.is_file() and f.suffix != ".pyc" and "__pycache__" not in f.parts:
                    rel = str(f.relative_to(WORK_ROOT)).replace("\\", "/")
                    entries[rel] = {"bytes": f.stat().st_size, "sha256": sha256_file(f)}
        out[gname] = entries
    return out


def list_tracked_processes() -> list[dict[str, Any]]:
    targets = ("python", "ffmpeg", "ffprobe", "rife")
    items: list[dict[str, Any]] = []
    for proc in psutil.process_iter(["pid", "ppid", "name", "cmdline", "create_time"]):
        try:
            info = proc.info
            pname = (info.get("name") or "").lower()
            if any(t in pname for t in targets):
                items.append(
                    {
                        "pid": info.get("pid"),
                        "ppid": info.get("ppid"),
                        "name": info.get("name"),
                        "cmdline": info.get("cmdline") or [],
                        "create_time": info.get("create_time"),
                    }
                )
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    items.sort(key=lambda x: int(x["pid"] or 0))
    return items


def run_subprocess_logged(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    timeout: int = 120,
    extra_env: dict[str, str] | None = None,
) -> dict[str, Any]:
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if extra_env:
        env.update(extra_env)
    res = subprocess.run(
        [str(c) for c in cmd],
        cwd=str(cwd) if cwd else None,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    return {
        "cmd": [str(c) for c in cmd],
        "returncode": res.returncode,
        "stdout": res.stdout,
        "stderr": res.stderr,
    }


def write_pcm16_wav(path: Path, samples_float: np.ndarray, sample_rate: int = 44100, channels: int = 1) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    clipped = np.clip(samples_float, -0.9999, 0.9999)
    pcm = (clipped * 32767.0).astype("<i2")
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm.tobytes())
    return path


def parse_srt_independent(srt_path: Path) -> list[dict[str, Any]]:
    raw = srt_path.read_text(encoding="utf-8")
    blocks = [b for b in re.split(r"\n\s*\n", raw.strip()) if b.strip()]
    parsed: list[dict[str, Any]] = []
    for idx, block in enumerate(blocks, start=1):
        lines = block.splitlines()
        if len(lines) < 3:
            raise ValueError(f"Independent SRT parse error: block {idx} has <3 lines")
        if lines[0].strip() != str(idx):
            raise ValueError(f"Independent SRT parse error: expected index {idx}, got {lines[0]!r}")
        m = re.fullmatch(
            r"(\d{2}):(\d{2}):(\d{2}),(\d{3}) --> (\d{2}):(\d{2}):(\d{2}),(\d{3})",
            lines[1].strip(),
        )
        if not m:
            raise ValueError(f"Independent SRT parse error: invalid timecode {lines[1]!r}")
        g = [int(v) for v in m.groups()]
        start = g[0] * 3600 + g[1] * 60 + g[2] + g[3] / 1000.0
        end = g[4] * 3600 + g[5] * 60 + g[6] + g[7] / 1000.0
        if end <= start:
            raise ValueError(f"Independent SRT parse error: non-positive cue duration {start}..{end}")
        if parsed and start < parsed[-1]["end"] - 0.002:
            raise ValueError(f"Independent SRT parse error: overlapping cue {idx}")
        parsed.append({"index": idx, "start": start, "end": end, "text": "\n".join(lines[2:])})
    return parsed


def _run_ffmpeg_bytes(cmd: list[str], timeout: int = 120) -> tuple[int, bytes, str]:
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    res = subprocess.run([str(c) for c in cmd], env=env, capture_output=True, timeout=timeout)
    return res.returncode, res.stdout, res.stderr.decode("utf-8", errors="replace")


def independent_media_audit(
    mp4_path: Path,
    *,
    srt_path: Path | None = None,
    decode_audio: bool = True,
) -> dict[str, Any]:
    """Bypass manifest/final_result completely: verify media via ffmpeg & ffprobe only (zero PyAV)."""
    if not mp4_path.is_file():
        raise FileNotFoundError(f"Target media missing: {mp4_path}")

    ffmpeg_null = run_subprocess_logged(
        [str(FFMPEG_EXE), "-hide_banner", "-v", "error", "-i", str(mp4_path), "-f", "null", "-"]
    )
    ffprobe_res = run_subprocess_logged(
        [
            str(FFPROBE_EXE),
            "-v",
            "error",
            "-show_format",
            "-show_streams",
            "-of",
            "json",
            str(mp4_path),
        ]
    )
    probe_json = json.loads(ffprobe_res["stdout"]) if ffprobe_res["returncode"] == 0 and ffprobe_res["stdout"].strip() else {}
    streams = probe_json.get("streams", [])
    fmt = probe_json.get("format", {})
    v_streams = [s for s in streams if s.get("codec_type") == "video"]
    a_streams = [s for s in streams if s.get("codec_type") == "audio"]
    if not v_streams:
        raise ValueError(f"No video stream in {mp4_path}")
    vs = v_streams[0]
    width = int(vs.get("width") or 0)
    height = int(vs.get("height") or 0)
    v_codec = vs.get("codec_name")
    pix_fmt = vs.get("pix_fmt")
    v_fps = str(vs.get("avg_frame_rate") or vs.get("r_frame_rate") or "0/1")
    v_duration = float(vs.get("duration") or fmt.get("duration") or 0.0)

    # Probe exact frame PTS list using ffprobe
    pts_res = run_subprocess_logged(
        [
            str(FFPROBE_EXE),
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "frame=best_effort_timestamp_time,pkt_pts_time",
            "-of",
            "json",
            str(mp4_path),
        ]
    )
    frame_pts: list[float] = []
    if pts_res["returncode"] == 0 and pts_res["stdout"].strip():
        pts_json = json.loads(pts_res["stdout"])
        for fr in pts_json.get("frames", []):
            raw_t = fr.get("best_effort_timestamp_time") or fr.get("pkt_pts_time")
            if raw_t is None:
                raise ValueError("Decoded frame missing PTS")
            frame_pts.append(float(raw_t))

    # Decode video frames via ffmpeg rawvideo rgb24 to measure black frames
    black_frames = 0
    decoded_v_frames = 0
    if width > 0 and height > 0:
        rc_v, raw_v, err_v = _run_ffmpeg_bytes(
            [str(FFMPEG_EXE), "-v", "error", "-i", str(mp4_path), "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"]
        )
        if rc_v == 0:
            frame_bytes = width * height * 3
            decoded_v_frames = len(raw_v) // frame_bytes
            for idx in range(decoded_v_frames):
                chunk = raw_v[idx * frame_bytes : (idx + 1) * frame_bytes]
                arr = np.frombuffer(chunk, dtype=np.uint8)
                if float(arr.mean()) < 8.0 and float(arr.std()) < 3.0:
                    black_frames += 1

    v_frames = len(frame_pts) if frame_pts else decoded_v_frames

    a_codec = None
    a_rate = None
    a_samples = 0
    a_rms = 0.0
    a_peak = 0.0
    a_dur = 0.0
    if decode_audio and a_streams:
        aus = a_streams[0]
        a_codec = aus.get("codec_name")
        a_rate = int(aus.get("sample_rate") or 44100)
        rc_a, raw_a, _ = _run_ffmpeg_bytes(
            [str(FFMPEG_EXE), "-v", "error", "-i", str(mp4_path), "-vn", "-f", "f32le", "-ac", "1", "-ar", str(a_rate), "pipe:1"]
        )
        if rc_a == 0 and raw_a:
            arr_a = np.frombuffer(raw_a, dtype=np.float32).astype(np.float64)
            a_samples = int(arr_a.size)
            if a_samples > 0:
                a_rms = float(np.sqrt(np.mean(arr_a * arr_a)))
                a_peak = float(np.max(np.abs(arr_a)))
                a_dur = a_samples / float(a_rate)

    non_monotonic = any(frame_pts[i] <= frame_pts[i - 1] for i in range(1, len(frame_pts)))
    deltas = [round(frame_pts[i] - frame_pts[i - 1], 9) for i in range(1, len(frame_pts))]
    black_ratio = (black_frames / v_frames) if v_frames else 1.0

    srt_summary = None
    if srt_path is not None:
        cues = parse_srt_independent(srt_path)
        srt_summary = {
            "path": str(srt_path),
            "cue_count": len(cues),
            "last_end": cues[-1]["end"] if cues else 0.0,
            "within_video_duration": (cues[-1]["end"] <= v_duration + 0.05) if cues else False,
        }

    return {
        "file": str(mp4_path),
        "bytes": mp4_path.stat().st_size,
        "sha256": sha256_file(mp4_path),
        "ffmpeg_null_cmd": ffmpeg_null["cmd"],
        "ffmpeg_null_rc": ffmpeg_null["returncode"],
        "ffmpeg_null_stderr": ffmpeg_null["stderr"],
        "ffprobe_cmd": ffprobe_res["cmd"],
        "ffprobe_rc": ffprobe_res["returncode"],
        "ffprobe_streams": streams,
        "ffprobe_format": fmt,
        "media_audit": {
            "width": width,
            "height": height,
            "video_codec": v_codec,
            "pix_fmt": pix_fmt,
            "fps": v_fps,
            "video_frames": v_frames,
            "first_pts": frame_pts[0] if frame_pts else None,
            "last_pts": frame_pts[-1] if frame_pts else None,
            "non_monotonic_pts": non_monotonic,
            "min_delta": min(deltas) if deltas else 0.0,
            "max_delta": max(deltas) if deltas else 0.0,
            "video_duration": v_duration,
            "black_frames": black_frames,
            "black_ratio": round(black_ratio, 6),
            "audio_codec": a_codec,
            "audio_sample_rate": a_rate,
            "audio_samples": a_samples,
            "audio_duration": a_dur,
            "audio_rms": round(a_rms, 6),
            "audio_peak": round(a_peak, 6),
            "av_diff": round(a_dur - v_duration, 6),
        },
        "srt_audit": srt_summary,
    }


def extract_window_audio_rms(mp4_path: Path, t_start: float, t_end: float) -> dict[str, Any]:
    """Decode audio via FFmpeg into float32 mono buffer and measure RMS in [t_start, t_end]."""
    ffprobe_res = run_subprocess_logged(
        [str(FFPROBE_EXE), "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=sample_rate", "-of", "json", str(mp4_path)]
    )
    probe_json = json.loads(ffprobe_res["stdout"]) if ffprobe_res["returncode"] == 0 and ffprobe_res["stdout"].strip() else {}
    a_streams = probe_json.get("streams", [])
    if not a_streams:
        raise ValueError(f"No audio stream: {mp4_path}")
    sr = int(a_streams[0].get("sample_rate") or 44100)
    rc_a, raw_a, err_a = _run_ffmpeg_bytes(
        [str(FFMPEG_EXE), "-v", "error", "-i", str(mp4_path), "-vn", "-f", "f32le", "-ac", "1", "-ar", str(sr), "pipe:1"]
    )
    if rc_a != 0:
        raise RuntimeError(f"FFmpeg audio decode failed: {err_a}")
    full = np.frombuffer(raw_a, dtype=np.float32).astype(np.float64)
    i0 = max(0, int(round(t_start * sr)))
    i1 = min(len(full), int(round(t_end * sr)))
    seg = full[i0:i1]
    if seg.size == 0:
        return {"sample_rate": sr, "total_samples": len(full), "segment_samples": 0, "rms": 0.0, "peak": 0.0}
    return {
        "sample_rate": sr,
        "total_samples": len(full),
        "segment_samples": int(seg.size),
        "rms": float(np.sqrt(np.mean(seg * seg))),
        "peak": float(np.max(np.abs(seg))),
    }

# -*- coding: utf-8 -*-
"""enhance_final.py — 成片增强后处理（独立工具，不属于 video_factory 流程）。

对任意 final.mp4 执行固定增强链并输出高帧率版：
  1) hqdn3d 时域降噪 + unsharp 锐化（原帧率）
  2) rife-ncnn-vulkan 光流插帧（默认 16fps -> 48fps，x3）
  3) 与原音频合成 final_enhanced<fps>fps.mp4

设计约束：
  - 只读输入成片；所有输出写入 --out-dir（若未指定则自动推导全新目录，绝不覆盖历史成果）
  - 不联网、不下载；依赖本地已就位的 ffmpeg 与 rife-ncnn-vulkan 便携版
  - 失败时保留现场并返回非零退出码；不清理任何中间文件
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from fractions import Fraction
from pathlib import Path


def get_project_root(cli_root: str | None = None) -> Path:
    """动态解析项目根目录优先级：
    1. CLI 参数显式传入的 --root
    2. 环境变量 AI_VIDEO_FACTORY_ROOT
    3. 当前脚本所在目录的父目录 (Path(__file__).resolve().parent.parent)
    """
    if cli_root:
        return Path(cli_root).expanduser().resolve()
    env_val = os.environ.get("AI_VIDEO_FACTORY_ROOT")
    if env_val and env_val.strip():
        return Path(env_val.strip()).expanduser().resolve()
    return Path(__file__).resolve().parent.parent


ROOT = get_project_root()


def find_ffmpeg(root: Path) -> Path:
    tools_dir = root / "tools" / "ffmpeg"
    candidates = sorted(tools_dir.glob("**/ffmpeg.exe")) if tools_dir.is_dir() else []
    if candidates:
        return candidates[0]
    sys_ffmpeg = shutil.which("ffmpeg")
    if sys_ffmpeg:
        return Path(sys_ffmpeg)
    raise FileNotFoundError(f"ffmpeg.exe not found under {tools_dir} or PATH")


def find_ffprobe(root: Path) -> Path | None:
    tools_dir = root / "tools" / "ffmpeg"
    candidates = sorted(tools_dir.glob("**/ffprobe.exe")) if tools_dir.is_dir() else []
    if candidates:
        return candidates[0]
    sys_ffprobe = shutil.which("ffprobe")
    if sys_ffprobe:
        return Path(sys_ffprobe)
    return None


def probe_video_fps(ffprobe: Path | None, video_path: Path) -> float:
    """严格探测视频真实帧率（Fraction 高精度解析），失败直接抛出异常，不做默认回退。"""
    if not video_path.is_file():
        raise FileNotFoundError(f"Video file does not exist: {video_path}")
    if ffprobe is None or not Path(ffprobe).is_file():
        sys_ffprobe = shutil.which("ffprobe")
        if not sys_ffprobe:
            raise FileNotFoundError("ffprobe.exe not found; refusing to assume default 16.0 fps")
        ffprobe = Path(sys_ffprobe)
    cmd = [
        str(ffprobe),
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=avg_frame_rate,r_frame_rate",
        "-of",
        "json",
        str(video_path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15)
    if res.returncode != 0:
        raise RuntimeError(f"ffprobe failed ({res.returncode}): {(res.stderr or res.stdout).strip()}")
    try:
        data = json.loads(res.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid ffprobe JSON output: {exc}") from exc
    streams = data.get("streams") or []
    if not streams:
        raise ValueError(f"No video stream found in {video_path}")
    s = streams[0]
    for key in ("avg_frame_rate", "r_frame_rate"):
        rate_str = s.get(key)
        if not rate_str or rate_str in ("0/0", "N/A"):
            continue
        try:
            frac = Fraction(rate_str)
        except (ValueError, ZeroDivisionError) as exc:
            raise ValueError(f"Invalid {key}={rate_str!r} in {video_path}") from exc
        if frac > 0:
            return float(frac)
    raise ValueError(f"Cannot determine valid video FPS for {video_path}: {s}")


def select_vulkan_gpu_id(explicit_gpu: int | None) -> tuple[int | None, str]:
    """选择 Vulkan GPU 设备编号；显式传入优先，未指定时优先自动识别独立 NVIDIA GPU。"""
    if explicit_gpu is not None:
        return explicit_gpu, "explicit"
    vk_exe = shutil.which("vulkaninfo")
    if not vk_exe:
        return None, "default_no_vulkaninfo"
    try:
        proc = subprocess.run(
            [vk_exe, "--summary"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
    except Exception:
        return None, "default_vulkaninfo_error"
    if proc.returncode != 0 or not proc.stdout:
        return None, "default_vulkaninfo_rc"

    blocks = re.split(r"(?m)^\s*GPU(\d+):\s*$", proc.stdout)
    # re.split returns [prefix, id0, body0, id1, body1, ...]
    candidates: list[tuple[int, str]] = []
    for i in range(1, len(blocks) - 1, 2):
        candidates.append((int(blocks[i]), blocks[i + 1]))
    for gpu_id, body in candidates:
        if re.search(r"vendorID\s*=\s*0x10de\b", body, flags=re.IGNORECASE):
            return gpu_id, "auto_nvidia_vulkan"
    for gpu_id, body in candidates:
        if "PHYSICAL_DEVICE_TYPE_DISCRETE_GPU" in body:
            return gpu_id, "auto_discrete_vulkan"
    return None, "default_no_discrete"


def detect_scene_segments(frame_paths: list[Path], final_path: Path, mae_threshold: float = 28.0) -> tuple[list[tuple[int, int]], list[int]]:
    """识别镜头切换切点，避免 RIFE 跨镜头硬切产生光流重影。"""
    n_frames = len(frame_paths)
    if n_frames <= 1:
        return ([(0, n_frames)] if n_frames == 1 else []), []

    cut_indices: set[int] = set()
    manifest_path = final_path.parent / "manifest.json"
    if manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            shots = manifest.get("shots") if isinstance(manifest, dict) else None
            if isinstance(shots, list) and len(shots) >= 2:
                counts = [int(s.get("output_frames", 0)) for s in shots]
                if all(c > 0 for c in counts) and sum(counts) == n_frames:
                    cursor = 0
                    for c in counts[:-1]:
                        cursor += c
                        cut_indices.add(cursor)
        except Exception:
            pass

    try:
        import numpy as np  # noqa: PLC0415
        from PIL import Image  # noqa: PLC0415

        prev_arr = None
        for idx, fp in enumerate(frame_paths):
            with Image.open(fp) as im:
                thumb = im.convert("RGB").resize((96, 54))
                arr = np.asarray(thumb, dtype=np.float32)
            if prev_arr is not None and idx not in cut_indices:
                if float(np.mean(np.abs(arr - prev_arr))) > mae_threshold:
                    cut_indices.add(idx)
            prev_arr = arr
    except Exception:
        pass

    sorted_cuts = sorted(c for c in cut_indices if 0 < c < n_frames)
    segments: list[tuple[int, int]] = []
    start = 0
    for c in sorted_cuts:
        segments.append((start, c))
        start = c
    segments.append((start, n_frames))
    return segments, sorted_cuts


def run(cmd: list[str], *, timeout: int = 1800) -> tuple[str, str]:
    proc = subprocess.run(
        [str(c) for c in cmd],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    if proc.returncode != 0:
        sys.stderr.write((proc.stdout or "")[-2000:] + "\n" + (proc.stderr or "")[-2000:] + "\n")
        raise RuntimeError(f"command failed ({proc.returncode}): {cmd[0]} ...")
    return (proc.stdout or ""), (proc.stderr or "")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Enhance a final.mp4: denoise+sharpen then RIFE frame interpolation.")
    ap.add_argument("--final", "--input", dest="final", required=True, type=Path, help="input final.mp4 path")
    ap.add_argument("--out-dir", dest="out_dir", type=Path, default=None, help="fresh output directory (default: <input>_enhanced)")
    ap.add_argument("--fps-mult", type=int, default=3, help="RIFE interpolation multiplier (default 3: 16->48fps)")
    ap.add_argument("--root", default=None, help="Override root directory")
    ap.add_argument("--ffmpeg", type=Path, default=None)
    ap.add_argument("--rife-root", type=Path, default=None)
    ap.add_argument("--model", default="rife-v4.6")
    ap.add_argument("--crf", type=int, default=18)
    ap.add_argument("--gpu", type=int, default=None, help="Vulkan GPU device id for rife-ncnn-vulkan (default: auto)")
    return ap


def _configure_utf8_stdio() -> None:
    """在未设置 PYTHONUTF8=1 的 Windows 管道模式下强制标准流使用 UTF-8。"""
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(encoding="utf-8", errors="replace")
            except Exception:
                pass


def main() -> int:
    _configure_utf8_stdio()
    ap = build_parser()
    args = ap.parse_args()

    if not 2 <= args.fps_mult <= 8:
        print(f"INVALID_ARGS --fps-mult must be 2..8, got {args.fps_mult}")
        print("HINT: --fps-mult 必须在 2 到 8 之间（默认 3，即 16fps 升至 48fps）。")
        return 2
    if not 0 <= args.crf <= 51:
        print(f"INVALID_ARGS --crf must be 0..51, got {args.crf}")
        print("HINT: --crf 必须在 0 到 51 之间（推荐 18~23）。")
        return 2

    root = get_project_root(args.root)
    final = args.final.resolve()
    if not final.is_file():
        print(f"INPUT_MISSING {final}")
        print("HINT: 请检查 --final / --input 传入的视频文件路径是否存在。")
        return 2

    if args.out_dir is not None:
        out_dir = args.out_dir.resolve()
    else:
        out_dir = final.parent / f"{final.stem}_enhanced{args.fps_mult}x"

    if out_dir.exists():
        print(f"OUT_DIR_EXISTS {out_dir} — 输出目录必须为全新目录，禁止覆盖")
        print("HINT: 请更换一个不存在的 --out-dir 目录路径。")
        return 2

    try:
        ffmpeg = args.ffmpeg or find_ffmpeg(root)
        ffprobe = find_ffprobe(root)
    except FileNotFoundError as exc:
        print(f"TOOL_MISSING {exc}")
        print("HINT: 请先运行 check_environment.py 或 video_factory.py doctor 检查 tools/ffmpeg 是否完整。")
        return 2
    rife_root = args.rife_root or (root / "tools" / "enhance" / "rife-ncnn-vulkan-20221029-windows")
    rife_exe = rife_root / "rife-ncnn-vulkan.exe"
    rife_model = rife_root / args.model
    if ffprobe is None:
        print("TOOL_MISSING ffprobe.exe not found under tools/ffmpeg or PATH")
        print("HINT: 请先安装或补全 FFmpeg（需同时包含 ffmpeg.exe 与 ffprobe.exe）后重试。")
        return 2
    for p in (ffmpeg, ffprobe, rife_exe, rife_model):
        if not p.exists():
            print(f"TOOL_MISSING {p}")
            print("HINT: 请确认 tools/enhance/rife-ncnn-vulkan-20221029-windows 与 FFmpeg 工具目录完整。")
            return 2

    try:
        src_fps = probe_video_fps(ffprobe, final)
    except Exception as exc:
        print(f"PROBE_FAILED {type(exc).__name__}: {exc}")
        print("HINT: 输入视频可能已损坏、为空文件或缺少有效视频流，请先用 ffprobe 检查源文件。")
        return 2

    target_fps_frac = Fraction(src_fps).limit_denominator(10000) * args.fps_mult
    if target_fps_frac.denominator == 1:
        target_fps_arg = str(target_fps_frac.numerator)
        target_fps_label = str(target_fps_frac.numerator)
        target_fps_val: int | float = target_fps_frac.numerator
    else:
        target_fps_arg = f"{target_fps_frac.numerator}/{target_fps_frac.denominator}"
        target_fps_val = round(float(target_fps_frac), 6)
        target_fps_label = f"{target_fps_val:.3f}".rstrip("0").rstrip(".")
    src_fps_int = int(round(src_fps))

    out_dir.mkdir(parents=True)

    base = final.stem
    enhanced_src = out_dir / f"{base}_enhanced{src_fps_int}fps.mp4"
    frames_in = out_dir / "frames_in"
    frames_out = out_dir / "frames_out"
    final_out = out_dir / f"{base}_enhanced{target_fps_label}fps.mp4"

    # 1) 时域降噪 + 锐化（保持原帧率与音频）
    run([
        ffmpeg, "-y", "-v", "error", "-i", final,
        "-vf", "hqdn3d=1.5:1.5:6:6,unsharp=5:5:0.8:5:5:0.0",
        "-c:v", "libx264", "-crf", str(args.crf), "-preset", "medium",
        "-pix_fmt", "yuv420p", "-c:a", "copy", enhanced_src,
    ])

    # 2) 抽帧
    frames_in.mkdir()
    run([ffmpeg, "-y", "-v", "error", "-i", enhanced_src, "-fps_mode", "passthrough", "-start_number", "0", frames_in / "%04d.png"])
    in_paths = sorted(frames_in.glob("*.png"))
    n_in = len(in_paths)
    if n_in == 0:
        print("NO_FRAMES_EXTRACTED", file=sys.stderr)
        return 1

    # 3) RIFE 插帧（按镜头切点分段插帧，杜绝跨硬切光流重影；优先选择独立 NVIDIA Vulkan GPU）
    selected_gpu, gpu_source = select_vulkan_gpu_id(args.gpu)
    segments, cut_frames = detect_scene_segments(in_paths, final)
    frames_out.mkdir()
    rife_outputs: list[str] = []
    if n_in == 1:
        src_one = in_paths[0]
        for out_idx in range(1, args.fps_mult + 1):
            shutil.copy2(src_one, frames_out / f"{out_idx:04d}.png")
    elif len(segments) <= 1:
        rife_cmd = [rife_exe, "-i", frames_in, "-o", frames_out, "-n", n_in * args.fps_mult, "-m", rife_model, "-f", "%04d.png"]
        if selected_gpu is not None:
            rife_cmd.extend(["-g", str(selected_gpu)])
        rife_stdout, rife_stderr = run(rife_cmd)
        rife_outputs.append((rife_stdout + "\n" + rife_stderr).strip())
    else:
        seg_base = out_dir / "segments"
        seg_base.mkdir()
        out_counter = 1
        for seg_idx, (seg_start, seg_end) in enumerate(segments):
            seg_len = seg_end - seg_start
            if seg_len <= 0:
                continue
            if seg_len == 1:
                src_one = in_paths[seg_start]
                for _ in range(args.fps_mult):
                    shutil.copy2(src_one, frames_out / f"{out_counter:04d}.png")
                    out_counter += 1
                continue
            seg_in = seg_base / f"seg_{seg_idx:03d}_in"
            seg_out = seg_base / f"seg_{seg_idx:03d}_out"
            seg_in.mkdir()
            seg_out.mkdir()
            for local_i, src_p in enumerate(in_paths[seg_start:seg_end]):
                shutil.copy2(src_p, seg_in / f"{local_i:04d}.png")
            seg_cmd = [rife_exe, "-i", seg_in, "-o", seg_out, "-n", seg_len * args.fps_mult, "-m", rife_model, "-f", "%04d.png"]
            if selected_gpu is not None:
                seg_cmd.extend(["-g", str(selected_gpu)])
            seg_stdout, seg_stderr = run(seg_cmd)
            rife_outputs.append((seg_stdout + "\n" + seg_stderr).strip())
            seg_rendered = sorted(seg_out.glob("*.png"))
            expected_seg_out = seg_len * args.fps_mult
            if len(seg_rendered) != expected_seg_out:
                raise RuntimeError(f"RIFE segment {seg_idx} frame mismatch: {len(seg_rendered)} != {expected_seg_out}")
            for rp in seg_rendered:
                os.replace(rp, frames_out / f"{out_counter:04d}.png")
                out_counter += 1
            shutil.rmtree(seg_in, ignore_errors=True)
            shutil.rmtree(seg_out, ignore_errors=True)
        shutil.rmtree(seg_base, ignore_errors=True)

    shutil.rmtree(frames_in, ignore_errors=True)
    n_out = len(list(frames_out.glob("*.png")))
    if n_out == 0:
        print("NO_INTERPOLATED_FRAMES", file=sys.stderr)
        return 1

    # 4) 合成高帧率版（音频直拷；若输入视频无音轨则优雅跳过音频映射）
    run([
        ffmpeg, "-y", "-v", "error", "-framerate", target_fps_arg,
        "-i", frames_out / "%04d.png", "-i", final,
        "-map", "0:v", "-map", "1:a?",
        "-c:v", "libx264", "-crf", str(args.crf), "-preset", "medium",
        "-pix_fmt", "yuv420p", "-c:a", "copy", "-movflags", "+faststart", final_out,
    ])

    summary = {
        "status": "ok",
        "input": str(final),
        "source_fps": src_fps,
        "target_fps": target_fps_val,
        "input_frames": n_in,
        "output_frames": n_out,
        "fps_multiplier": args.fps_mult,
        "gpu_arg": args.gpu,
        "selected_gpu": selected_gpu,
        "gpu_selection": gpu_source,
        "scene_segments": len(segments),
        "cut_frames": cut_frames,
        "rife_output": "\n---\n".join(o for o in rife_outputs if o)[-2000:],
        "enhanced_source": str(enhanced_src),
        "enhanced_final": str(final_out),
    }
    payload = json.dumps(summary, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    print(payload.rstrip())
    tmp_result = out_dir / f".enhance_result.tmp.{os.getpid()}.json"
    tmp_result.write_text(payload, encoding="utf-8")
    os.replace(tmp_result, out_dir / "enhance_result.json")
    return 0


def diagnose_enhance_error(exc: BaseException) -> str:
    """将后期增强运行时异常转换为用户可执行的中文建议。"""
    low = str(exc).lower()
    if "vulkan" in low or "rife" in low:
        return "RIFE Vulkan 插帧失败，请检查独立显卡驱动与 `--gpu` 设备编号（或先运行 vulkaninfo --summary 验证）。"
    if "ffmpeg" in low or "ffprobe" in low or "invalid data" in low:
        return "FFmpeg 转码/合成失败，请确认输入视频流未损坏且输出盘剩余空间充足。"
    return "后期增强出现异常，请先检查输入 MP4 是否可正常播放，并尝试使用全新的 --out-dir 重新执行。"


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("ERROR: Interrupted by user", file=sys.stderr)
        raise SystemExit(130)
    except Exception as exc:
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        print(f"HINT: {diagnose_enhance_error(exc)}", file=sys.stderr)
        raise SystemExit(1)

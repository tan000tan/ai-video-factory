# -*- coding: utf-8 -*-
"""enhance_final.py — 成片增强后处理（独立工具，不属于 video_factory 流程）。

对任意 final.mp4 执行固定增强链并输出高帧率版：
  1) hqdn3d 时域降噪 + unsharp 锐化（原帧率）
  2) rife-ncnn-vulkan 光流插帧（默认 16fps -> 48fps，x3）
  3) 与原音频合成 final_enhanced<fps>fps.mp4

设计约束：
  - 只读输入成片；所有输出写入 --out-dir（必须为全新目录，绝不覆盖历史成果）
  - 不联网、不下载；依赖仓库内已就位的 ffmpeg 与 rife-ncnn-vulkan 便携版
  - 失败时保留现场并返回非零退出码；不清理任何中间文件
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(r"D:\AI视频工厂")
DEFAULT_FFMPEG = ROOT / "tools" / "ffmpeg" / "ffmpeg-9.0.2-essentials_build" / "bin" / "ffmpeg.exe"
DEFAULT_RIFE_ROOT = ROOT / "tools" / "enhance" / "rife-ncnn-vulkan-20221029-windows"
DEFAULT_MODEL = "rife-v4.6"


def run(cmd: list[str]) -> None:
    proc = subprocess.run([str(c) for c in cmd], capture_output=True, text=True)
    if proc.returncode != 0:
        sys.stderr.write(proc.stdout[-2000:] + "\n" + proc.stderr[-2000:] + "\n")
        raise RuntimeError(f"command failed ({proc.returncode}): {cmd[0]} ...")


def main() -> int:
    ap = argparse.ArgumentParser(description="Enhance a final.mp4: denoise+sharpen then RIFE frame interpolation.")
    ap.add_argument("--final", required=True, type=Path, help="input final.mp4")
    ap.add_argument("--out-dir", required=True, type=Path, help="fresh output directory (must not exist)")
    ap.add_argument("--fps-mult", type=int, default=3, help="RIFE interpolation multiplier (default 3: 16->48fps)")
    ap.add_argument("--ffmpeg", type=Path, default=DEFAULT_FFMPEG)
    ap.add_argument("--rife-root", type=Path, default=DEFAULT_RIFE_ROOT)
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--crf", type=int, default=18)
    args = ap.parse_args()

    final = args.final.resolve()
    out_dir = args.out_dir.resolve()
    if not final.is_file():
        print(f"INPUT_MISSING {final}")
        return 2
    if out_dir.exists():
        print(f"OUT_DIR_EXISTS {out_dir} — 输出目录必须为全新目录，禁止覆盖")
        return 2
    out_dir.mkdir(parents=True)

    ffmpeg = args.ffmpeg
    rife_exe = args.rife_root / "rife-ncnn-vulkan.exe"
    rife_model = args.rife_root / args.model
    for p in (ffmpeg, rife_exe, rife_model):
        if not p.exists():
            print(f"TOOL_MISSING {p}")
            return 2

    base = final.stem
    enhanced16 = out_dir / f"{base}_enhanced16fps.mp4"
    frames_in = out_dir / "frames_in"
    frames_out = out_dir / "frames_out"
    final_out = out_dir / f"{base}_enhanced{16 * args.fps_mult}fps.mp4"

    # 1) 时域降噪 + 锐化（保持原帧率与音频）
    run([
        ffmpeg, "-y", "-v", "error", "-i", final,
        "-vf", "hqdn3d=1.5:1.5:6:6,unsharp=5:5:0.8:5:5:0.0",
        "-c:v", "libx264", "-crf", str(args.crf), "-preset", "medium",
        "-pix_fmt", "yuv420p", "-c:a", "copy", enhanced16,
    ])

    # 2) 抽帧
    frames_in.mkdir()
    run([ffmpeg, "-y", "-v", "error", "-i", enhanced16, "-fps_mode", "passthrough", "-start_number", "0", frames_in / "%04d.png"])
    n_in = len(list(frames_in.glob("*.png")))
    if n_in == 0:
        print("NO_FRAMES_EXTRACTED")
        return 1

    # 3) RIFE 插帧
    frames_out.mkdir()
    run([rife_exe, "-i", frames_in, "-o", frames_out, "-n", n_in * args.fps_mult, "-m", rife_model, "-f", "%04d.png"])
    n_out = len(list(frames_out.glob("*.png")))
    if n_out == 0:
        print("NO_INTERPOLATED_FRAMES")
        return 1

    # 4) 合成高帧率版（音频直拷）
    run([
        ffmpeg, "-y", "-v", "error", "-framerate", str(16 * args.fps_mult),
        "-i", frames_out / "%04d.png", "-i", final,
        "-map", "0:v", "-map", "1:a",
        "-c:v", "libx264", "-crf", str(args.crf), "-preset", "medium",
        "-pix_fmt", "yuv420p", "-c:a", "copy", "-movflags", "+faststart", final_out,
    ])

    summary = {
        "status": "ok",
        "input": str(final),
        "input_frames": n_in,
        "output_frames": n_out,
        "fps_multiplier": args.fps_mult,
        "enhanced16": str(enhanced16),
        "enhanced_final": str(final_out),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    (out_dir / "enhance_result.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

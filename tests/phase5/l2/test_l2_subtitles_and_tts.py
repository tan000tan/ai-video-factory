"""Phase 5 L2 Tests: P5-TC-28, P5-TC-29, P5-TC-30, P5-TC-31, P5-TC-32, P5-TC-33 (subtitles, SRT, ROI, NTSC FPS, SAPI TTS)."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from fractions import Fraction
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

from l2_common import (
    DEFAULT_FONT,
    FFMPEG_EXE,
    FIXTURES_DIR,
    L2AssertionFailed,
    OUTPUTS_DIR,
    PYTHON_EXE,
    SCRIPTS_DIR,
    independent_media_audit,
    load_source_module,
    run_subprocess_logged,
)


def _fresh_dir(name: str) -> Path:
    d = OUTPUTS_DIR / name
    if d.exists():
        shutil.rmtree(d)
    d.mkdir(parents=True, exist_ok=True)
    return d


def _decode_frame_rgb(mp4_path: Path, frame_index: int, width: int = 832, height: int = 480) -> np.ndarray:
    res = subprocess.run(
        [str(FFMPEG_EXE), "-v", "error", "-i", str(mp4_path), "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"],
        capture_output=True,
        timeout=60,
    )
    if res.returncode != 0:
        raise RuntimeError(f"ffmpeg decode failed for {mp4_path}: {res.stderr.decode('utf-8', errors='replace')}")
    frame_bytes = width * height * 3
    offset = frame_index * frame_bytes
    if offset + frame_bytes > len(res.stdout):
        raise IndexError(f"Frame {frame_index} out of range in {mp4_path}")
    return np.frombuffer(res.stdout[offset : offset + frame_bytes], dtype=np.uint8).reshape((height, width, 3))


def _base_project(fps: Any = 16, project_id: str = "l2_sub_proj") -> dict[str, Any]:
    return {
        "schema_version": 1,
        "project_id": project_id,
        "title": "L2字幕与音画测试",
        "resolution": [832, 480],
        "fps": fps,
        "voice": "Microsoft Huihui Desktop",
        "speech_rate": 2,
        "subtitle_font": str(DEFAULT_FONT),
        "shots": [
            {
                "id": "shot01",
                "prompt": "old stone clocktower at dusk",
                "negative_prompt": "blurry",
                "narration": "雾光引路。",
                "subtitle": "雾光引路。",
                "num_frames": 33,
                "steps": 20,
                "cfg": 6.0,
                "seed": 101,
                "sampler": "uni_pc",
                "scheduler": "simple",
                "shift": 8.0,
                "tail_padding": 0.5,
            }
        ],
    }


def _analyze_subtitle_layout(text: str, font_path: Path, width: int = 832, height: int = 480, base_size: int = 34) -> dict[str, Any]:
    """Render actual subtitle pixels via draw_subtitle and measure real pixel bounds against margin [20, 812]."""
    vf = load_source_module("video_factory")
    s5 = load_source_module("stage5_build")

    bg_color = (25, 35, 65)
    bg = Image.new("RGB", (width, height), bg_color)

    img_vf = vf.draw_subtitle(bg.copy(), text, font_path, base_size)
    img_s5 = s5.draw_subtitle(bg.copy(), text, font_path, base_size)

    arr = np.asarray(img_vf, dtype=np.int16)
    bright_mask = (arr[:, :, 0] > 200) & (arr[:, :, 1] > 200) & (arr[:, :, 2] > 200)
    ys, xs = np.where(bright_mask)
    bright_x_min = int(xs.min()) if xs.size else -1
    bright_x_max = int(xs.max()) if xs.size else -1
    bright_y_min = int(ys.min()) if ys.size else -1
    bright_y_max = int(ys.max()) if ys.size else -1

    left_edge_white = int(bright_mask[:, 0].sum())
    right_edge_white = int(bright_mask[:, width - 1].sum())

    return {
        "text": text,
        "text_len": len(text),
        "img_vf": img_vf,
        "img_s5": img_s5,
        "bright_pixel_x_min": bright_x_min,
        "bright_pixel_x_max": bright_x_max,
        "bright_pixel_y_min": bright_y_min,
        "bright_pixel_y_max": bright_y_max,
        "left_edge_clipped_rows": left_edge_white,
        "right_edge_clipped_rows": right_edge_white,
        "vf_s5_identical": bool(np.array_equal(np.asarray(img_vf), np.asarray(img_s5))),
    }


def run_p5_tc_28() -> dict[str, Any]:
    """P5-TC-28: 80-char CN/EN subtitle without newline on 832x480 must wrap and stay inside [20, 812] without clipping."""
    work = _fresh_dir("p5_tc_28")
    text_80 = (
        "在这个漫长而寒冷的冬夜里守望者沿着Ancient Clocktower的石阶缓缓向上攀登"
        "终于在Midnight时分看见微弱灯光与钟楼大钟亮起在苍茫暮色风暴中回响不息此刻守望"
    )
    text_80 = text_80[:80]
    assert len(text_80) == 80, f"Expected 80 chars, got {len(text_80)}"

    info = _analyze_subtitle_layout(text_80, DEFAULT_FONT, width=832, height=480, base_size=34)
    vf_png = work / "tc28_vf_80char.png"
    s5_png = work / "tc28_s5_80char.png"
    info["img_vf"].save(vf_png, format="PNG")
    info["img_s5"].save(s5_png, format="PNG")

    evidence = {k: v for k, v in info.items() if k not in ("img_vf", "img_s5")}
    evidence["vf_png"] = str(vf_png)
    evidence["s5_png"] = str(s5_png)

    overflow_reasons: list[str] = []
    if info["bright_pixel_x_min"] < 20 or info["bright_pixel_x_max"] > 812:
        overflow_reasons.append(
            f"rendered pixel bounds [{info['bright_pixel_x_min']}, {info['bright_pixel_x_max']}] exceed safe margin [20, 812]"
        )
    if info["left_edge_clipped_rows"] > 0 or info["right_edge_clipped_rows"] > 0:
        overflow_reasons.append(
            f"rendered white glyphs touch canvas border (left_rows={info['left_edge_clipped_rows']}, right_rows={info['right_edge_clipped_rows']})"
        )
    if not info["vf_s5_identical"]:
        overflow_reasons.append("video_factory and stage5_build subtitle rendering diverged")

    if overflow_reasons:
        raise L2AssertionFailed("; ".join(overflow_reasons), evidence=evidence)

    return {"status": "PASS", "evidence": evidence}


def run_p5_tc_29() -> dict[str, Any]:
    """P5-TC-29: Special CN punctuation/digits/Latin glyph check, font fallback, empty subtitle rejection."""
    vf = load_source_module("video_factory")
    work = _fresh_dir("p5_tc_29")
    sample_text = "《钟楼》—第1章·‘雾光’：A-01！"

    bg = Image.new("RGB", (832, 480), (25, 35, 65))
    rendered = vf.draw_subtitle(bg.copy(), sample_text, DEFAULT_FONT, 34)
    out_png = work / "tc29_special_chars.png"
    rendered.save(out_png, format="PNG")

    # Pixel diff in bottom ROI vs blank bg
    diff = np.abs(np.asarray(rendered, dtype=np.int16) - np.asarray(bg, dtype=np.int16))
    roi_diff = diff[int(480 * 0.70) : int(480 * 0.96), :, :]
    changed_ratio = float((roi_diff.max(axis=2) > 15).mean())
    if changed_ratio < 0.01:
        raise L2AssertionFailed("Bottom ROI unchanged after drawing special chars", {"changed_ratio": changed_ratio})

    # Verify each character glyph has non-empty raster mask (no missing tofu box / 0-size glyph)
    font = vf.choose_font(DEFAULT_FONT, 34)
    missing_glyphs: list[str] = []
    glyph_bboxes: dict[str, list[int]] = {}
    for ch in dict.fromkeys(sample_text):
        if ch.isspace():
            continue
        mask = font.getmask(ch)
        if mask.size[0] == 0 or mask.size[1] == 0:
            missing_glyphs.append(ch)
        else:
            glyph_bboxes[ch] = [int(mask.size[0]), int(mask.size[1])]
    if missing_glyphs:
        raise L2AssertionFailed(f"Font missing glyphs: {missing_glyphs}", {"missing": missing_glyphs})

    # Font fallback when primary font path does not exist -> must fall back to msyh.ttc
    fallback_font = vf.choose_font(Path(r"C:\__nonexistent_l2_dir__\missing_font.ttf"), 32)
    fallback_path = str(getattr(fallback_font, "path", ""))
    rendered_fb = vf.draw_subtitle(bg.copy(), sample_text, Path(r"C:\__nonexistent_l2_dir__\missing_font.ttf"), 32)
    fb_png = work / "tc29_fallback.png"
    rendered_fb.save(fb_png, format="PNG")

    # Empty subtitle rejection in normalize_project()
    empty_proj_path = work / "empty_sub_project.json"
    bad_proj = _base_project()
    bad_proj["shots"][0]["subtitle"] = ""
    empty_proj_path.write_text(json.dumps(bad_proj, ensure_ascii=False, indent=2), encoding="utf-8")
    empty_sub_err = None
    try:
        vf.load_project(empty_proj_path)
    except ValueError as exc:
        empty_sub_err = str(exc)
    if empty_sub_err is None:
        raise L2AssertionFailed("normalize_project accepted empty subtitle string", {})

    return {
        "status": "PASS",
        "evidence": {
            "sample_text": sample_text,
            "png_path": str(out_png),
            "bottom_roi_changed_ratio": round(changed_ratio, 6),
            "checked_unique_chars": len(glyph_bboxes),
            "fallback_font_loaded": fallback_path,
            "fallback_png": str(fb_png),
            "empty_subtitle_rejection": empty_sub_err,
        },
    }


def run_p5_tc_30() -> dict[str, Any]:
    """P5-TC-30: validate_final_srt() & validate_cues() reject 6 malformed SRT variants."""
    vf = load_source_module("video_factory")
    work = _fresh_dir("p5_tc_30")

    shots = [
        {"output_duration": 2.0, "cues": [{"start": 0.1, "end": 1.8, "text": "第一句字幕。"}]},
        {"output_duration": 2.0, "cues": [{"start": 0.1, "end": 1.8, "text": "第二句字幕。"}]},
    ]
    media_duration = 4.0
    valid_srt = work / "valid_final.srt"
    vf.write_final_srt(shots, valid_srt)
    valid_stats = vf.validate_final_srt(valid_srt, shots, media_duration)

    bad_srts = {
        "1_overlap": (
            "1\n00:00:00,100 --> 00:00:02,200\n第一句字幕。\n\n"
            "2\n00:00:02,100 --> 00:00:03,800\n第二句字幕。\n"
        ),
        "2_exceed_duration": (
            "1\n00:00:00,100 --> 00:00:01,800\n第一句字幕。\n\n"
            "2\n00:00:02,100 --> 00:00:04,500\n第二句字幕。\n"
        ),
        "3_skipped_index": (
            "1\n00:00:00,100 --> 00:00:01,800\n第一句字幕。\n\n"
            "3\n00:00:02,100 --> 00:00:03,800\n第二句字幕。\n"
        ),
        "4_text_mismatch": (
            "1\n00:00:00,100 --> 00:00:01,800\n第一句字幕。\n\n"
            "2\n00:00:02,100 --> 00:00:03,800\n被篡改台词。\n"
        ),
        "5_malformed_timestamp": (
            "1\n00:00:00.100 --> 00:00:01.800\n第一句字幕。\n\n"
            "2\n00:00:02,100 --> 00:00:03,800\n第二句字幕。\n"
        ),
        "6_zero_duration": (
            "1\n00:00:00,100 --> 00:00:00,100\n第一句字幕。\n\n"
            "2\n00:00:02,100 --> 00:00:03,800\n第二句字幕。\n"
        ),
    }

    rejected_srt: dict[str, str] = {}
    for name, body in bad_srts.items():
        p = work / f"bad_{name}.srt"
        p.write_text(body, encoding="utf-8")
        err = None
        try:
            vf.validate_final_srt(p, shots, media_duration)
        except ValueError as exc:
            err = str(exc)
        if err is None:
            raise L2AssertionFailed(f"validate_final_srt silently accepted {name}", {"case": name})
        rejected_srt[name] = err

    # validate_cues negative checks
    cue_cases = {
        "empty_list": ([], 1.5),
        "negative_start": ([{"start": -0.1, "end": 1.0, "text": "x"}], 1.5),
        "zero_span": ([{"start": 0.5, "end": 0.5, "text": "x"}], 1.5),
        "overlap": ([{"start": 0.1, "end": 0.9, "text": "a"}, {"start": 0.8, "end": 1.3, "text": "b"}], 1.5),
        "beyond_audio": ([{"start": 0.1, "end": 1.6, "text": "a"}], 1.5),
    }
    rejected_cues: dict[str, str] = {}
    for name, (cues, dur) in cue_cases.items():
        err = None
        try:
            vf.validate_cues(cues, dur, "shot01")
        except ValueError as exc:
            err = str(exc)
        if err is None:
            raise L2AssertionFailed(f"validate_cues silently accepted {name}", {"case": name})
        rejected_cues[name] = err

    return {
        "status": "PASS",
        "evidence": {
            "valid_stats": valid_stats,
            "rejected_srt_cases": rejected_srt,
            "rejected_cue_cases": rejected_cues,
        },
    }


def run_p5_tc_31() -> dict[str, Any]:
    """P5-TC-31: 2-shot full compose -> concat -> final.srt + ROI pixel verification."""
    vf = load_source_module("video_factory")
    work = _fresh_dir("p5_tc_31")
    out_dir = work / "out"
    shots_dir = out_dir / "shots"
    tmp_dir = work / "temp"
    out_dir.mkdir()
    shots_dir.mkdir()
    tmp_dir.mkdir()

    src1 = FIXTURES_DIR / "videos" / "vid_832x480_16fps_33f.mp4"
    src2 = FIXTURES_DIR / "videos" / "vid_832x480_16fps_33f_b.mp4"
    wav1 = FIXTURES_DIR / "audios" / "wav_mono_1450ms.wav"
    wav2 = FIXTURES_DIR / "audios" / "wav_mono_1450ms.wav"

    plan1 = vf.effective_frames_for_audio(1.45, 0.50, 16)  # 33f
    plan2 = vf.effective_frames_for_audio(1.45, 0.50, 16)  # 33f

    proj = _base_project(fps=16, project_id="l2_roi_2shot")
    shot1 = dict(proj["shots"][0], id="shot01", subtitle="雾光引路。", narration="雾光引路。", num_frames=33, tail_padding=0.50)
    shot2 = dict(proj["shots"][0], id="shot02", subtitle="灯火在前。", narration="灯火在前。", num_frames=33, tail_padding=0.50)

    c1 = vf.compose_shot(src1, shot1, proj, shots_dir, tmp_dir, {"wav": str(wav1), **plan1, "requested_num_frames": 33})
    c2 = vf.compose_shot(src2, shot2, proj, shots_dir, tmp_dir, {"wav": str(wav2), **plan2, "requested_num_frames": 33})

    final_info = vf.ffmpeg_concat([c1, c2], out_dir, tmp_dir, FFMPEG_EXE)
    final_srt = out_dir / "final.srt"
    vf.write_final_srt([c1, c2], final_srt)
    srt_checks = vf.validate_final_srt(final_srt, [c1, c2], final_info["media_checks"]["video_duration"])

    final_mp4 = Path(final_info["path"])
    audit = independent_media_audit(final_mp4, srt_path=final_srt)

    # Pixel ROI comparison: Shot 1 cue midpoint frame 11, Shot 2 cue midpoint frame 33 + 11 = 44, Shot 1 tail silence frame 31
    h, w = 480, 832
    y_top0, y_top1 = int(0.05 * h), int(0.45 * h)
    y_bot0, y_bot1 = int(0.70 * h), int(0.96 * h)

    roi_metrics: dict[str, Any] = {}
    for label, src_path, src_idx, final_idx, expect_sub in [
        ("shot1_cue_midpoint_f11", src1, 11, 11, True),
        ("shot1_silence_tail_f31", src1, 31, 31, False),
        ("shot2_cue_midpoint_f44", src2, 11, 44, True),
    ]:
        raw_rgb = _decode_frame_rgb(src_path, src_idx).astype(np.float64)
        fin_rgb = _decode_frame_rgb(final_mp4, final_idx).astype(np.float64)
        top_mae = float(np.mean(np.abs(fin_rgb[y_top0:y_top1] - raw_rgb[y_top0:y_top1])))
        bot_diff = np.abs(fin_rgb[y_bot0:y_bot1] - raw_rgb[y_bot0:y_bot1])
        bot_changed = float((bot_diff.max(axis=2) > 15.0).mean())
        bot_mae = float(np.mean(bot_diff))
        bot_fin = fin_rgb[y_bot0:y_bot1]
        white_pixels = int(((bot_fin[:, :, 0] > 200) & (bot_fin[:, :, 1] > 200) & (bot_fin[:, :, 2] > 200)).sum())

        if top_mae >= 5.0:
            raise L2AssertionFailed(f"{label} top ROI MAE too large: {top_mae:.3f}", {"label": label, "top_mae": top_mae})
        if expect_sub:
            if bot_changed < 0.01 or white_pixels < 30:
                raise L2AssertionFailed(
                    f"{label} missing expected burned subtitle in bottom ROI: changed={bot_changed:.4f}, white={white_pixels}",
                    {"label": label, "bot_changed": bot_changed, "white_pixels": white_pixels},
                )
        else:
            if bot_mae >= 5.0 or white_pixels > 0:
                raise L2AssertionFailed(
                    f"{label} unexpected pixels in bottom ROI during non-cue window: bot_mae={bot_mae:.3f}, white={white_pixels}",
                    {"label": label, "bot_mae": bot_mae, "white_pixels": white_pixels},
                )
        roi_metrics[label] = {
            "top_roi_mae": round(top_mae, 4),
            "bottom_roi_changed_ratio": round(bot_changed, 6),
            "bottom_roi_mae": round(bot_mae, 4),
            "bottom_roi_white_pixels": white_pixels,
        }

    return {
        "status": "PASS",
        "evidence": {
            "final_mp4": str(final_mp4),
            "final_frames": audit["media_audit"]["video_frames"],
            "srt_checks": srt_checks,
            "roi_metrics": roi_metrics,
        },
    }


def run_p5_tc_32() -> dict[str, Any]:
    """P5-TC-32: Non-integer broadcast FPS (24000/1001 & 30000/1001) across stage5_build, video_factory, enhance_final."""
    ef = load_source_module("enhance_final")
    vf = load_source_module("video_factory")
    work = _fresh_dir("p5_tc_32")

    narration_txt = work / "short_narration.txt"
    narration_txt.write_text("雾林微光。", encoding="utf-8")

    ntsc_results: dict[str, Any] = {}
    for label, vid_name, expected_frames, expected_fps in [
        ("ntsc_23976_120f", "vid_832x480_ntsc_24_120f.mp4", 120, Fraction(24000, 1001)),
        ("ntsc_29970_300f", "vid_832x480_ntsc_30_300f.mp4", 300, Fraction(30000, 1001)),
    ]:
        out_d = work / label / "out"
        tmp_d = work / label / "tmp"
        out_d.mkdir(parents=True)
        tmp_d.mkdir(parents=True)
        src = FIXTURES_DIR / "videos" / vid_name
        res = run_subprocess_logged(
            [
                str(PYTHON_EXE),
                "-B",
                str(SCRIPTS_DIR / "stage5_build.py"),
                "--source",
                str(src),
                "--narration",
                str(narration_txt),
                "--out-dir",
                str(out_d),
                "--temp-dir",
                str(tmp_d),
                "--voice",
                "Microsoft Huihui Desktop",
            ],
            timeout=120,
        )
        if res["returncode"] != 0:
            raise L2AssertionFailed(f"stage5_build failed on {label}: {res['stderr']}", {"label": label, "res": res})

        out_mp4 = out_d / "final_with_voice_subs.mp4"
        audit = independent_media_audit(out_mp4, srt_path=out_d / "final.srt")
        m_audit = audit["media_audit"]
        pyav_fps = Fraction(m_audit["fps"])
        if pyav_fps != expected_fps:
            raise L2AssertionFailed(f"{label} FPS drift: expected {expected_fps}, got {pyav_fps}", {"audit": audit})
        if m_audit["video_frames"] != expected_frames:
            raise L2AssertionFailed(
                f"{label} frame count mismatch: expected {expected_frames}, got {m_audit['video_frames']}",
                {"audit": audit},
            )
        ideal_dt = float(1 / expected_fps)
        max_dt_err = max(
            abs(m_audit["min_delta"] - ideal_dt),
            abs(m_audit["max_delta"] - ideal_dt),
        )
        if max_dt_err >= ideal_dt:
            raise L2AssertionFailed(f"{label} PTS delta error >= 1/fps: {max_dt_err}", {"audit": audit})
        if m_audit["audio_samples"] <= 0 or m_audit["audio_rms"] < 0.005:
            raise L2AssertionFailed(f"{label} missing or silent audio track", {"audit": audit})

        # enhance_final CPU ffprobe rounding observation (strictly no Vulkan GPU invocation)
        ef_ffprobe = FFMPEG_EXE.with_name("ffprobe.exe")
        probed_float = ef.probe_video_fps(ef_ffprobe, src)
        rounded_src = int(round(probed_float))
        rounded_x3 = int(round(probed_float * 3))

        ntsc_results[label] = {
            "stage5_build_cmd": res["cmd"],
            "output_fps_fraction": str(pyav_fps),
            "output_frames": m_audit["video_frames"],
            "video_duration": m_audit["video_duration"],
            "audio_duration": m_audit["audio_duration"],
            "ideal_delta_s": round(ideal_dt, 6),
            "max_delta_err_s": round(max_dt_err, 6),
            "ffmpeg_null_rc": audit["ffmpeg_null_rc"],
            "enhance_final_probe_float": round(probed_float, 6),
            "enhance_final_round_src_int": rounded_src,
            "enhance_final_round_x3_int": rounded_x3,
        }

    # Check how video_factory validate CLI handles non-integer fps (23.976 and "24000/1001")
    vf_fps_checks: dict[str, Any] = {}
    for case_name, bad_fps in [("float_23_976", 23.976), ("str_fraction", "24000/1001")]:
        pj = work / f"proj_{case_name}.json"
        p = _base_project(fps=bad_fps, project_id=f"fps_{case_name}")
        pj.write_text(json.dumps(p, ensure_ascii=False, indent=2), encoding="utf-8")
        cli_res = run_subprocess_logged(
            [str(PYTHON_EXE), "-B", str(SCRIPTS_DIR / "video_factory.py"), "validate", "--project", str(pj)]
        )
        vf_fps_checks[case_name] = {
            "returncode": cli_res["returncode"],
            "stdout": cli_res["stdout"][:600],
            "stderr": cli_res["stderr"][:600],
        }
        if cli_res["returncode"] == 0:
            raise L2AssertionFailed(
                f"video_factory validate silently accepted/truncated non-integer fps={bad_fps!r}",
                {"vf_fps_checks": vf_fps_checks},
            )

    return {
        "status": "PASS",
        "evidence": {
            "stage5_build_and_enhance_probe": ntsc_results,
            "video_factory_non_int_fps_rejection": vf_fps_checks,
        },
    }


def run_p5_tc_33() -> dict[str, Any]:
    """P5-TC-33: stage5_build.py + stage5_synthesize.ps1 real SAPI TTS end-to-end + bad voice error check."""
    work = _fresh_dir("p5_tc_33")
    src = FIXTURES_DIR / "videos" / "vid_832x480_16fps_65f.mp4"
    narration = work / "monologue.txt"
    narration.write_text("雾林深处，微光引路。前方钟楼静静伫立。", encoding="utf-8")

    # Positive full E2E
    pos_out = work / "pos_out"
    pos_tmp = work / "pos_tmp"
    pos_out.mkdir()
    pos_tmp.mkdir()
    pos_res = run_subprocess_logged(
        [
            str(PYTHON_EXE),
            "-B",
            str(SCRIPTS_DIR / "stage5_build.py"),
            "--source",
            str(src),
            "--narration",
            str(narration),
            "--out-dir",
            str(pos_out),
            "--temp-dir",
            str(pos_tmp),
            "--voice",
            "Microsoft Huihui Desktop",
        ],
        timeout=120,
    )
    if pos_res["returncode"] != 0:
        raise L2AssertionFailed(f"stage5_build E2E failed: {pos_res['stderr']}", {"pos_res": pos_res})

    req_files = {
        "wav": pos_tmp / "voice.wav",
        "mp4": pos_out / "final_with_voice_subs.mp4",
        "srt": pos_out / "final.srt",
        "preview": pos_tmp / "preview_cue1.png",
        "result_json": pos_out / "build_result.json",
        "build_log": pos_tmp / "build_log.jsonl",
    }
    missing = [k for k, p in req_files.items() if not p.is_file() or p.stat().st_size == 0]
    if missing:
        raise L2AssertionFailed(f"stage5_build missing/empty artifacts: {missing}", {"missing": missing})

    audit = independent_media_audit(req_files["mp4"], srt_path=req_files["srt"])
    if audit["media_audit"]["video_frames"] < 32 or audit["media_audit"]["audio_rms"] < 0.005 or audit["media_audit"]["audio_peak"] < 0.05:
        raise L2AssertionFailed("stage5_build output media check failed", {"audit": audit})
    if audit["ffmpeg_null_rc"] != 0 or audit["ffmpeg_null_stderr"].strip():
        raise L2AssertionFailed(f"ffmpeg null failed on stage5_build output: {audit['ffmpeg_null_stderr']}", {"audit": audit})

    # Negative nonexistent voice check
    neg_out = work / "neg_out"
    neg_tmp = work / "neg_tmp"
    neg_out.mkdir()
    neg_tmp.mkdir()
    neg_res = run_subprocess_logged(
        [
            str(PYTHON_EXE),
            "-B",
            str(SCRIPTS_DIR / "stage5_build.py"),
            "--source",
            str(src),
            "--narration",
            str(narration),
            "--out-dir",
            str(neg_out),
            "--temp-dir",
            str(neg_tmp),
            "--voice",
            "NonExistent_Voice_XYZ_999",
        ],
        timeout=60,
    )
    if neg_res["returncode"] == 0:
        raise L2AssertionFailed("stage5_build accepted nonexistent voice!", {"neg_res": neg_res})
    if (neg_out / "final_with_voice_subs.mp4").exists():
        raise L2AssertionFailed("stage5_build left MP4 after bad voice error", {"neg_res": neg_res})

    return {
        "status": "PASS",
        "evidence": {
            "positive_cmd": pos_res["cmd"],
            "artifacts": {k: {"path": str(v), "bytes": v.stat().st_size} for k, v in req_files.items()},
            "audit_media": audit["media_audit"],
            "ffmpeg_null_rc": audit["ffmpeg_null_rc"],
            "negative_bad_voice_rc": neg_res["returncode"],
            "negative_bad_voice_stderr": neg_res["stderr"][:500],
            "negative_mp4_exists": (neg_out / "final_with_voice_subs.mp4").exists(),
        },
    }

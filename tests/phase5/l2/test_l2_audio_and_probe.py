"""Phase 5 L2 Tests: P5-TC-23, P5-TC-24, P5-TC-25, P5-TC-26, P5-TC-27 (real media probe, audio mux, boundaries)."""

from __future__ import annotations

import shutil
import sys
from fractions import Fraction
from pathlib import Path
from typing import Any

_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

from l2_common import (
    DEFAULT_FONT,
    FIXTURES_DIR,
    OUTPUTS_DIR,
    PYTHON_EXE,
    SCRIPTS_DIR,
    extract_window_audio_rms,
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


def _sample_shot(shot_id: str, num_frames: int, subtitle: str, tail_padding: float = 0.5) -> dict[str, Any]:
    return {
        "id": shot_id,
        "prompt": "quiet misty forest",
        "negative_prompt": "blurry",
        "narration": subtitle,
        "subtitle": subtitle,
        "num_frames": num_frames,
        "steps": 20,
        "cfg": 6.0,
        "seed": 1001,
        "sampler": "uni_pc",
        "scheduler": "simple",
        "shift": 8.0,
        "tail_padding": tail_padding,
    }


def _sample_project(fps: int = 16, width: int = 832, height: int = 480) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "project_id": "l2_audio_probe_proj",
        "title": "L2音频探针测试",
        "resolution": [width, height],
        "fps": fps,
        "voice": "Microsoft Huihui Desktop",
        "speech_rate": 2,
        "subtitle_font": str(DEFAULT_FONT),
        "shots": [],
    }


def run_p5_tc_23() -> dict[str, Any]:
    """P5-TC-23: probe_video() and count_video_frames() on real MP4 + no-video/corrupt MP4."""
    vf = load_source_module("video_factory")
    v_ok = FIXTURES_DIR / "videos" / "vid_832x480_16fps_16f.mp4"
    v_audio_only = FIXTURES_DIR / "videos" / "vid_no_video_audio_only.mp4"
    v_corrupt = FIXTURES_DIR / "videos" / "vid_corrupt_header.mp4"

    info = vf.probe_video(v_ok)
    counted = vf.count_video_frames(v_ok)
    if info["width"] != 832 or info["height"] != 480:
        raise AssertionError(f"Geometry mismatch: {info}")
    if info["fps"] != Fraction(16, 1):
        raise AssertionError(f"FPS mismatch: expected Fraction(16,1), got {info['fps']!r}")
    if info["codec"] != "h264":
        raise AssertionError(f"Codec mismatch: {info['codec']}")
    if abs(float(info["duration"]) - 1.0) > 0.05:
        raise AssertionError(f"Duration mismatch: {info['duration']}")
    if counted != 16:
        raise AssertionError(f"count_video_frames expected 16, got {counted}")

    # Negative 1: audio-only MP4
    no_vid_err = None
    try:
        vf.probe_video(v_audio_only)
    except Exception as exc:
        no_vid_err = f"{type(exc).__name__}: {exc}"
    if no_vid_err is None:
        raise AssertionError("probe_video accepted audio-only MP4 without video stream")

    # Negative 2: corrupt header MP4
    corrupt_probe_err = None
    try:
        vf.probe_video(v_corrupt)
    except Exception as exc:
        corrupt_probe_err = f"{type(exc).__name__}: {exc}"
    if corrupt_probe_err is None:
        raise AssertionError("probe_video accepted corrupt MP4")

    corrupt_count_err = None
    try:
        vf.count_video_frames(v_corrupt)
    except Exception as exc:
        corrupt_count_err = f"{type(exc).__name__}: {exc}"
    if corrupt_count_err is None:
        raise AssertionError("count_video_frames accepted corrupt MP4")

    return {
        "status": "PASS",
        "evidence": {
            "valid_probe": {k: str(v) for k, v in info.items()},
            "counted_frames": counted,
            "audio_only_error": no_vid_err,
            "corrupt_probe_error": corrupt_probe_err,
            "corrupt_count_error": corrupt_count_err,
        },
    }


def run_p5_tc_24() -> dict[str, Any]:
    """P5-TC-24: compose_shot() aligns 4n+1=33 frames with 1.45s WAV + trailing ~0.6125s silence padding."""
    vf = load_source_module("video_factory")
    work = _fresh_dir("p5_tc_24")
    out_dir = work / "shots"
    temp_dir = work / "temp"
    out_dir.mkdir()
    temp_dir.mkdir()

    src_mp4 = FIXTURES_DIR / "videos" / "vid_832x480_16fps_33f.mp4"
    wav_path = FIXTURES_DIR / "audios" / "wav_mono_1450ms.wav"
    audio_samples, sr = vf.read_wav_mono16(wav_path)
    audio_dur = len(audio_samples) / sr
    plan = vf.effective_frames_for_audio(audio_dur, 0.50, 16)
    if plan["effective_num_frames"] != 33:
        raise AssertionError(f"Expected effective_num_frames=33, got {plan}")

    proj = _sample_project(fps=16)
    shot = _sample_shot("shot01", 33, "雾林深处，微光引路。", tail_padding=0.50)
    prep = {"wav": str(wav_path), **plan, "requested_num_frames": 33, "tts_stdout": "fixture_1450ms"}

    res = vf.compose_shot(src_mp4, shot, proj, out_dir, temp_dir, prep)
    out_mp4 = Path(res["mp4"])
    audit = independent_media_audit(out_mp4, srt_path=Path(res["srt"]))
    front_win = extract_window_audio_rms(out_mp4, 0.10, 1.30)
    tail_win = extract_window_audio_rms(out_mp4, 1.55, 2.00)

    if audit["media_audit"]["video_frames"] != 33:
        raise AssertionError(f"Decoded frame count mismatch: {audit['media_audit']['video_frames']}")
    if abs(audit["media_audit"]["video_duration"] - 2.0625) > 0.05:
        raise AssertionError(f"Duration mismatch: {audit['media_audit']['video_duration']}")
    if audit["media_audit"]["audio_rms"] < 0.005 or audit["media_audit"]["audio_peak"] < 0.05:
        raise AssertionError(f"Audio stats too low: {audit['media_audit']}")
    if front_win["rms"] < 0.05:
        raise AssertionError(f"Active speech/tone window unexpectedly silent: {front_win}")
    if tail_win["rms"] > 0.002:
        raise AssertionError(f"Trailing padded silence window is noisy: {tail_win}")
    if audit["ffmpeg_null_rc"] != 0 or audit["ffmpeg_null_stderr"].strip():
        raise AssertionError(f"ffmpeg null audit failed: {audit['ffmpeg_null_stderr']}")

    return {
        "status": "PASS",
        "evidence": {
            "compose_result": {k: v for k, v in res.items() if k != "cues"},
            "front_window_rms": round(front_win["rms"], 6),
            "tail_silence_rms": round(tail_win["rms"], 6),
            "tail_silence_peak": round(tail_win["peak"], 6),
            "audit_media": audit["media_audit"],
            "ffmpeg_null_cmd": audit["ffmpeg_null_cmd"],
            "ffmpeg_null_rc": audit["ffmpeg_null_rc"],
        },
    }


def run_p5_tc_25() -> dict[str, Any]:
    """P5-TC-25: Long audio overflow rejection (no silent truncation) + 129f limit + stage5_build comparison."""
    vf = load_source_module("video_factory")
    work = _fresh_dir("p5_tc_25")

    # Case A: 2.80s WAV vs 33f (2.0625s) video in compose_shot -> must raise ValueError, no MP4
    out_a = work / "case_a_out"
    tmp_a = work / "case_a_tmp"
    out_a.mkdir()
    tmp_a.mkdir()
    src_mp4 = FIXTURES_DIR / "videos" / "vid_832x480_16fps_33f.mp4"
    wav_28 = FIXTURES_DIR / "audios" / "wav_mono_2800ms.wav"
    proj = _sample_project(fps=16)
    shot = _sample_shot("shot01", 33, "长音溢出测试台词。", tail_padding=0.25)
    prep_a = {
        "wav": str(wav_28),
        "audio_duration": 2.80,
        "requested_num_frames": 33,
        "effective_num_frames": 33,
    }
    err_a = None
    try:
        vf.compose_shot(src_mp4, shot, proj, out_a, tmp_a, prep_a)
    except ValueError as exc:
        err_a = str(exc)
    if err_a is None or "longer than" not in err_a:
        raise AssertionError(f"Expected longer-than ValueError, got: {err_a!r}")
    mp4_a = out_a / "shot_shot01" / "shot_with_voice_subs.mp4"
    if mp4_a.exists():
        raise AssertionError(f"Dirty output MP4 left on long audio rejection: {mp4_a}")

    # Case B: 10.50s WAV -> >129 frame limit in effective_frames_for_audio
    wav_105 = FIXTURES_DIR / "audios" / "wav_mono_10500ms.wav"
    samples_105, sr_105 = vf.read_wav_mono16(wav_105)
    dur_105 = len(samples_105) / sr_105
    err_b = None
    try:
        vf.effective_frames_for_audio(dur_105, 0.25, 16)
    except ValueError as exc:
        err_b = str(exc)
    if err_b is None or "129-frame limit" not in err_b:
        raise AssertionError(f"Expected 129-frame limit ValueError, got: {err_b!r}")

    # Case C: stage5_build.py contract contrast with 1.0s video + longer (~3s) real SAPI narration
    s5_out = work / "stage5_contrast_out"
    s5_tmp = work / "stage5_contrast_tmp"
    s5_out.mkdir()
    s5_tmp.mkdir()
    narration_file = work / "long_narration.txt"
    narration_file.write_text("在这座安静的钟楼深处，守夜人缓缓推开沉重的木门，微弱灯光映照着古老石阶。", encoding="utf-8")
    src_1s = FIXTURES_DIR / "videos" / "vid_832x480_16fps_16f.mp4"
    s5_res = run_subprocess_logged(
        [
            str(PYTHON_EXE),
            "-B",
            str(SCRIPTS_DIR / "stage5_build.py"),
            "--source",
            str(src_1s),
            "--narration",
            str(narration_file),
            "--out-dir",
            str(s5_out),
            "--temp-dir",
            str(s5_tmp),
            "--voice",
            "Microsoft Huihui Desktop",
        ],
        timeout=90,
    )
    if s5_res["returncode"] != 0:
        raise AssertionError(f"stage5_build contrast failed: {s5_res['stderr']}")
    s5_mp4 = s5_out / "final_with_voice_subs.mp4"
    s5_audit = independent_media_audit(s5_mp4, srt_path=s5_out / "final.srt")
    if s5_audit["media_audit"]["video_frames"] <= 16:
        raise AssertionError(f"stage5_build failed to freeze-extend video past 1s source: {s5_audit['media_audit']}")

    return {
        "status": "PASS",
        "evidence": {
            "case_a_compose_error": err_a,
            "case_a_mp4_exists": mp4_a.exists(),
            "case_b_10500ms_error": err_b,
            "stage5_build_contrast": {
                "cmd": s5_res["cmd"],
                "source_frames": 16,
                "output_frames": s5_audit["media_audit"]["video_frames"],
                "output_video_duration": s5_audit["media_audit"]["video_duration"],
                "output_audio_duration": s5_audit["media_audit"]["audio_duration"],
                "behavior": "stage5_build freezes last source frame to accommodate longer TTS audio instead of rejecting like video_factory",
            },
        },
    }


def run_p5_tc_26() -> dict[str, Any]:
    """P5-TC-26: read_wav_mono16() & compose_shot() reject 5 malformed/missing/short WAV cases cleanly."""
    vf = load_source_module("video_factory")
    work = _fresh_dir("p5_tc_26")
    src_mp4 = FIXTURES_DIR / "videos" / "vid_832x480_16fps_33f.mp4"
    proj = _sample_project(fps=16)

    cases = [
        ("missing_wav", work / "nonexistent_voice.wav"),
        ("empty_0byte_wav", FIXTURES_DIR / "audios" / "wav_bad_0bytes.wav"),
        ("corrupt_header_wav", FIXTURES_DIR / "audios" / "wav_bad_corrupt.wav"),
        ("stereo_2ch_wav", FIXTURES_DIR / "audios" / "wav_bad_stereo.wav"),
        ("too_short_50ms_wav", FIXTURES_DIR / "audios" / "wav_bad_short_50ms.wav"),
    ]
    records: dict[str, Any] = {}
    for label, wav_p in cases:
        sub_out = work / label / "out"
        sub_tmp = work / label / "tmp"
        sub_out.mkdir(parents=True)
        sub_tmp.mkdir(parents=True)
        read_err = None
        if label == "too_short_50ms_wav":
            samples, sr = vf.read_wav_mono16(wav_p)
            dur = len(samples) / sr
            eff_err = None
            try:
                vf.effective_frames_for_audio(dur, 0.25, 16)
            except Exception as exc:
                eff_err = f"{type(exc).__name__}: {exc}"
            prep = {"wav": str(wav_p), "audio_duration": dur, "requested_num_frames": 33, "effective_num_frames": 33}
            comp_err = None
            try:
                vf.compose_shot(src_mp4, _sample_shot("shot01", 33, "短音测试。"), proj, sub_out, sub_tmp, prep)
            except Exception as exc:
                comp_err = f"{type(exc).__name__}: {exc}"
            dirty = (sub_out / "shot_shot01" / "shot_with_voice_subs.mp4").exists()
            if eff_err is None or comp_err is None or dirty:
                raise AssertionError(f"50ms short WAV check failed: eff={eff_err}, comp={comp_err}, dirty={dirty}")
            records[label] = {"effective_frames_error": eff_err, "compose_error": comp_err, "dirty_mp4": dirty}
        else:
            try:
                vf.read_wav_mono16(wav_p)
            except Exception as exc:
                read_err = f"{type(exc).__name__}: {exc}"
            prep = {"wav": str(wav_p), "audio_duration": 1.0, "requested_num_frames": 33, "effective_num_frames": 33}
            comp_err = None
            try:
                vf.compose_shot(src_mp4, _sample_shot("shot01", 33, "坏音频测试。"), proj, sub_out, sub_tmp, prep)
            except Exception as exc:
                comp_err = f"{type(exc).__name__}: {exc}"
            dirty = (sub_out / "shot_shot01" / "shot_with_voice_subs.mp4").exists()
            if read_err is None or comp_err is None or dirty:
                raise AssertionError(f"Bad WAV {label} failed: read={read_err}, comp={comp_err}, dirty={dirty}")
            records[label] = {"read_error": read_err, "compose_error": comp_err, "dirty_mp4": dirty}

    return {"status": "PASS", "evidence": records}


def run_p5_tc_27() -> dict[str, Any]:
    """P5-TC-27: All-zero WAV, weak rms=0.001 WAV, and no-audio MP4 silence/stream detection."""
    vf = load_source_module("video_factory")
    work = _fresh_dir("p5_tc_27")
    src_mp4 = FIXTURES_DIR / "videos" / "vid_832x480_16fps_33f.mp4"
    proj = _sample_project(fps=16)

    results: dict[str, Any] = {}
    for label, wav_name in [("all_zero_wav", "wav_silent_zeros.wav"), ("weak_rms001_wav", "wav_weak_rms001.wav")]:
        wav_p = FIXTURES_DIR / "audios" / wav_name
        out_d = work / label / "out"
        tmp_d = work / label / "tmp"
        out_d.mkdir(parents=True)
        tmp_d.mkdir(parents=True)
        samples, sr = vf.read_wav_mono16(wav_p)
        dur = len(samples) / sr
        plan = vf.effective_frames_for_audio(dur, 0.50, 16)
        shot = _sample_shot("shot01", plan["effective_num_frames"], "静音检测。")
        prep = {"wav": str(wav_p), **plan, "requested_num_frames": plan["effective_num_frames"]}
        err = None
        try:
            vf.compose_shot(src_mp4, shot, proj, out_d, tmp_d, prep)
        except Exception as exc:
            err = f"{type(exc).__name__}: {exc}"
        if err is None or "looks silent" not in err:
            raise AssertionError(f"Silence check did not reject {label}: err={err!r}")
        leftover_mp4 = out_d / "shot_shot01" / "shot_with_voice_subs.mp4"
        leftover_result = out_d / "shot_shot01" / "result.json"
        results[label] = {
            "error": err,
            "leftover_silent_mp4_exists": leftover_mp4.exists(),
            "leftover_result_json_exists": leftover_result.exists(),
        }

    # No-audio MP4 in audio_stats & validate_final_timeline
    no_aud_stats_err = None
    try:
        vf.audio_stats(src_mp4)
    except Exception as exc:
        no_aud_stats_err = f"{type(exc).__name__}: {exc}"
    no_aud_tl_err = None
    try:
        vf.validate_final_timeline(src_mp4, 33, 33 / 16.0, 16)
    except Exception as exc:
        no_aud_tl_err = f"{type(exc).__name__}: {exc}"

    if no_aud_stats_err is None or no_aud_tl_err is None:
        raise AssertionError(f"No-audio MP4 not rejected cleanly: stats={no_aud_stats_err}, tl={no_aud_tl_err}")

    results["no_audio_mp4"] = {
        "audio_stats_error": no_aud_stats_err,
        "validate_final_timeline_error": no_aud_tl_err,
    }
    return {"status": "PASS", "evidence": results}

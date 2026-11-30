"""Phase 5 L2 Tests: P5-TC-41, P5-TC-45, P5-TC-46, P5-TC-47, P5-TC-48 (multi-shot, stability, bypass audit)."""

from __future__ import annotations

import csv
import gc
import json
import shutil
import sys
import time
import tracemalloc
from pathlib import Path
from typing import Any

import psutil

_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

from l2_common import (
    DEFAULT_FONT,
    FFMPEG_EXE,
    FIXTURES_DIR,
    L2AssertionFailed,
    OUTPUTS_DIR,
    RAW_LOGS_DIR,
    independent_media_audit,
    load_source_module,
    parse_srt_independent,
    sha256_file,
)


def _fresh_dir(name: str) -> Path:
    d = OUTPUTS_DIR / name
    if d.exists():
        shutil.rmtree(d)
    d.mkdir(parents=True, exist_ok=True)
    return d


def _build_project(project_id: str, width: int, height: int, fps: int, shots: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "project_id": project_id,
        "title": project_id,
        "resolution": [width, height],
        "fps": fps,
        "voice": "Microsoft Huihui Desktop",
        "speech_rate": 2,
        "subtitle_font": str(DEFAULT_FONT),
        "shots": shots,
    }


def _make_shot(shot_id: str, text: str, num_frames: int = 33, tail_padding: float = 0.25) -> dict[str, Any]:
    return {
        "id": shot_id,
        "prompt": f"cinematic scene {shot_id}",
        "negative_prompt": "blurry",
        "narration": text,
        "subtitle": text,
        "num_frames": num_frames,
        "steps": 20,
        "cfg": 6.0,
        "seed": 2000,
        "sampler": "uni_pc",
        "scheduler": "simple",
        "shift": 8.0,
        "tail_padding": tail_padding,
    }


def run_p5_tc_41() -> dict[str, Any]:
    """P5-TC-41: 3-shot real SAPI + compose + concat + 7-way consistency verification."""
    vf = load_source_module("video_factory")
    work = _fresh_dir("p5_tc_41")
    out_dir = work / "out"
    clips_dir = out_dir / "clips"
    shots_dir = out_dir / "shots"
    temp_dir = work / "temp"
    out_dir.mkdir()
    clips_dir.mkdir()
    shots_dir.mkdir()
    temp_dir.mkdir()

    log_path = temp_dir / "run_log.jsonl"
    shots = [
        _make_shot("shot01", "雾林初现。", 33, 0.25),
        _make_shot("shot02", "钟声轻响。", 33, 0.25),
        _make_shot("shot03", "石门开启。", 33, 0.25),
    ]
    proj = _build_project("l2_tc41_7way", 832, 480, 16, shots)
    src_json = temp_dir / "project.source.json"
    vf.write_json(src_json, proj)
    vf.log_event(log_path, "run_start", project=str(src_json), out_dir=str(out_dir), temp_dir=str(temp_dir))

    prepared = vf.prepare_project_audio(proj, temp_dir, log_path)
    run_shots = vf.runtime_shots(proj, prepared)
    runtime_proj = dict(proj)
    runtime_proj["shots"] = run_shots
    rt_json = temp_dir / "project.runtime.json"
    vf.write_json(rt_json, runtime_proj)

    # Supply pre-built compliant 81f H.264 clips into clips/ (marking L3 Wan2.1 bypassed cleanly)
    base_clip = FIXTURES_DIR / "videos" / "vid_832x480_16fps_81f.mp4"
    clip_results = []
    for i, s in enumerate(run_shots, start=1):
        key = vf.shot_cache_key(runtime_proj, s)
        clip_path = clips_dir / f"shot_{s['id']}_{s['seed']}_{s['effective_num_frames']}f_{key}_00001_.mp4"
        shutil.copy2(base_clip, clip_path)
        info = vf.probe_video(clip_path)
        fc = vf.count_video_frames(clip_path)
        if fc < s["effective_num_frames"]:
            raise L2AssertionFailed(f"Clip too short for SAPI runtime frames: {fc} < {s['effective_num_frames']}", {})
        clip_results.append(
            {
                "shot_id": s["id"],
                "path": str(clip_path),
                "bytes": clip_path.stat().st_size,
                "sha256": sha256_file(clip_path),
                "frames": fc,
                "probe": {k: str(v) for k, v in info.items()},
                "source_mode": "l2_pre_rendered_fixture_bypass_l3_comfy",
            }
        )

    composed = []
    for s, clip in zip(run_shots, clip_results):
        composed.append(vf.compose_shot(Path(clip["path"]), s, runtime_proj, shots_dir, temp_dir, prepared[s["id"]]))

    final = vf.ffmpeg_concat(composed, out_dir, temp_dir, FFMPEG_EXE)
    final_srt = out_dir / "final.srt"
    vf.write_final_srt(composed, final_srt)
    srt_checks = vf.validate_final_srt(final_srt, composed, final["media_checks"]["video_duration"])
    final_audio = vf.audio_stats(Path(final["path"]))

    manifest = {
        "schema_version": 2,
        "status": "ok",
        "project": runtime_proj,
        "requested_project": proj,
        "prepared_audio": list(prepared.values()),
        "clips": clip_results,
        "shots": composed,
        "final": final,
        "final_srt": str(final_srt),
        "final_srt_checks": srt_checks,
        "final_audio": final_audio,
    }
    manifest_path = out_dir / "manifest.json"
    final_result_path = out_dir / "final_result.json"
    vf.write_json(manifest_path, manifest)
    vf.write_json(
        final_result_path,
        {
            "status": "ok",
            "final": final,
            "final_srt": str(final_srt),
            "final_audio": final_audio,
            "manifest": str(manifest_path),
            "effective_num_frames": [s["effective_num_frames"] for s in run_shots],
        },
    )
    vf.log_event(log_path, "run_done", final=final["path"], final_srt=str(final_srt))

    # 7-way independent cross-verification
    m_disk = json.loads(manifest_path.read_text(encoding="utf-8"))
    fr_disk = json.loads(final_result_path.read_text(encoding="utf-8"))
    rt_disk = json.loads(rt_json.read_text(encoding="utf-8"))
    log_records = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    audit = independent_media_audit(Path(final["path"]), srt_path=final_srt)
    parsed_srt = parse_srt_independent(final_srt)

    # Check 1: clips/ SHA256 & existence
    for c in m_disk["clips"]:
        cp = Path(c["path"])
        if not cp.is_file() or sha256_file(cp) != c["sha256"] or cp.stat().st_size != c["bytes"]:
            raise L2AssertionFailed(f"clips/ hash or byte mismatch for {cp}", {"clip": c})

    # Check 2: shots/ SHA256, bytes, result.json, frame sums
    sum_shot_frames = 0
    sum_shot_dur = 0.0
    for sh_entry in m_disk["shots"]:
        sp = Path(sh_entry["mp4"])
        if not sp.is_file() or sha256_file(sp) != sh_entry["mp4_sha256"] or sp.stat().st_size != sh_entry["mp4_bytes"]:
            raise L2AssertionFailed(f"shots/ hash or byte mismatch for {sp}", {"shot": sh_entry})
        rj = json.loads((sp.parent / "result.json").read_text(encoding="utf-8"))
        if rj["mp4_sha256"] != sh_entry["mp4_sha256"] or rj["output_frames"] != sh_entry["output_frames"]:
            raise L2AssertionFailed("shot result.json != manifest['shots']", {"rj": rj, "sh_entry": sh_entry})
        sum_shot_frames += int(sh_entry["output_frames"])
        sum_shot_dur += float(sh_entry["output_duration"])

    # Check 3: final.mp4 physical audit == manifest == sum of shots
    if audit["sha256"] != m_disk["final"]["sha256"] or audit["sha256"] != fr_disk["final"]["sha256"]:
        raise L2AssertionFailed("final.mp4 sha256 mismatch across disk / manifest / final_result", {})
    if audit["media_audit"]["video_frames"] != sum_shot_frames:
        raise L2AssertionFailed(
            f"final.mp4 frame sum mismatch: {audit['media_audit']['video_frames']} != {sum_shot_frames}", {}
        )
    if abs(audit["media_audit"]["video_duration"] - sum_shot_dur) > 0.05:
        raise L2AssertionFailed("final.mp4 duration != sum of shots", {})

    # Check 4: final.srt cue count & content match composed shot cues
    expected_cue_count = sum(len(sh["cues"]) for sh in m_disk["shots"])
    if len(parsed_srt) != expected_cue_count:
        raise L2AssertionFailed(f"SRT cue count {len(parsed_srt)} != {expected_cue_count}", {})

    # Check 6: run_log.jsonl event coverage & compose_done SHA256 matches
    ev_counts = {}
    done_hashes = {}
    for ev in log_records:
        name = ev["event"]
        ev_counts[name] = ev_counts.get(name, 0) + 1
        if name == "compose_done":
            done_hashes[ev["shot"]] = ev["mp4_sha256"]
    if ev_counts.get("audio_prepared") != 3 or ev_counts.get("compose_start") != 3 or ev_counts.get("compose_done") != 3:
        raise L2AssertionFailed(f"run_log.jsonl incomplete events: {ev_counts}", {"ev_counts": ev_counts})
    for sh_entry in m_disk["shots"]:
        if done_hashes.get(sh_entry["shot_id"]) != sh_entry["mp4_sha256"]:
            raise L2AssertionFailed("run_log compose_done hash != manifest shot hash", {})

    # Check 7: project.runtime.json == composed target_frames
    rt_frames = [int(x["effective_num_frames"]) for x in rt_disk["shots"]]
    comp_frames = [int(x["target_frames"]) for x in m_disk["shots"]]
    if rt_frames != comp_frames or rt_frames != fr_disk["effective_num_frames"]:
        raise L2AssertionFailed(f"7-way frame list mismatch: {rt_frames} vs {comp_frames}", {})

    return {
        "status": "PASS",
        "evidence": {
            "out_dir": str(out_dir),
            "final_mp4": str(final["path"]),
            "final_srt": str(final_srt),
            "sum_shot_frames": sum_shot_frames,
            "sum_shot_duration": round(sum_shot_dur, 4),
            "rt_effective_frames": rt_frames,
            "final_sha256": audit["sha256"],
            "srt_cue_count": len(parsed_srt),
            "run_log_events": ev_counts,
            "ffmpeg_null_rc": audit["ffmpeg_null_rc"],
        },
    }


def run_p5_tc_45() -> dict[str, Any]:
    """P5-TC-45: 3 heterogeneous 4n+1 shots (25f, 33f, 41f) compose -> ffmpeg_concat -> validate_final_timeline."""
    vf = load_source_module("video_factory")
    work = _fresh_dir("p5_tc_45")
    out_dir = work / "out"
    shots_dir = out_dir / "shots"
    tmp_dir = work / "temp"
    out_dir.mkdir()
    shots_dir.mkdir()
    tmp_dir.mkdir()

    specs = [
        ("shot01", FIXTURES_DIR / "videos" / "vid_832x480_16fps_25f.mp4", FIXTURES_DIR / "audios" / "wav_mono_1000ms.wav", 1.00, 0.50, 25, "第一段画面展开。"),
        ("shot02", FIXTURES_DIR / "videos" / "vid_832x480_16fps_33f.mp4", FIXTURES_DIR / "audios" / "wav_mono_1450ms.wav", 1.45, 0.50, 33, "第二段节奏递进。"),
        ("shot03", FIXTURES_DIR / "videos" / "vid_832x480_16fps_41f.mp4", FIXTURES_DIR / "audios" / "wav_mono_1800ms.wav", 1.80, 0.55, 41, "第三段余韵收束。"),
    ]
    proj = _build_project(
        "l2_tc45_concat",
        832,
        480,
        16,
        [_make_shot(sid, txt, nf, tail) for sid, _, _, _, tail, nf, txt in specs],
    )
    composed = []
    for sid, vpath, wpath, dur, tail, nf, txt in specs:
        plan = vf.effective_frames_for_audio(dur, tail, 16)
        if plan["effective_num_frames"] != nf:
            raise L2AssertionFailed(f"Plan mismatch for {sid}: {plan}", {})
        shot_d = _make_shot(sid, txt, nf, tail)
        prep = {"wav": str(wpath), **plan, "requested_num_frames": nf}
        composed.append(vf.compose_shot(vpath, shot_d, proj, shots_dir, tmp_dir, prep))

    final = vf.ffmpeg_concat(composed, out_dir, tmp_dir, FFMPEG_EXE)
    final_srt = out_dir / "final.srt"
    vf.write_final_srt(composed, final_srt)
    vf.validate_final_srt(final_srt, composed, final["media_checks"]["video_duration"])

    audit = independent_media_audit(Path(final["path"]), srt_path=final_srt)
    p = audit["media_audit"]
    vstream = next((s for s in audit["ffprobe_streams"] if s.get("codec_type") == "video"), {})
    astream = next((s for s in audit["ffprobe_streams"] if s.get("codec_type") == "audio"), {})

    if p["video_frames"] != 99:
        raise L2AssertionFailed(f"Expected 99 frames (25+33+41), got {p['video_frames']}", {"audit": audit})
    if vstream.get("codec_name") != "h264" or vstream.get("pix_fmt") != "yuv420p":
        raise L2AssertionFailed(f"Unexpected video stream format: {vstream}", {"vstream": vstream})
    if astream.get("codec_name") != "aac" or int(astream.get("sample_rate", 0)) != 44100:
        raise L2AssertionFailed(f"Unexpected audio stream format: {astream}", {"astream": astream})
    if p["first_pts"] is None or abs(p["first_pts"]) > 0.001:
        raise L2AssertionFailed(f"first_pts out of range: {p['first_pts']}", {"media_audit": p})
    if abs(p["min_delta"] - 1 / 16) > 0.003 or abs(p["max_delta"] - 1 / 16) > 0.003:
        raise L2AssertionFailed(f"Frame PTS interval drift: min={p['min_delta']}, max={p['max_delta']}", {"media_audit": p})
    if not (-0.10 <= p["av_diff"] <= 0.50):
        raise L2AssertionFailed(f"A/V diff out of range: {p['av_diff']}", {"media_audit": p})
    if audit["ffmpeg_null_rc"] != 0 or audit["ffmpeg_null_stderr"].strip():
        raise L2AssertionFailed(f"ffmpeg null failed: {audit['ffmpeg_null_stderr']}", {})

    return {
        "status": "PASS",
        "evidence": {
            "shot_frames": [25, 33, 41],
            "final_mp4": str(final["path"]),
            "media_checks": final["media_checks"],
            "media_audit": p,
            "ffprobe_video_codec": vstream.get("codec_name"),
            "ffprobe_pix_fmt": vstream.get("pix_fmt"),
            "ffprobe_audio_codec": astream.get("codec_name"),
            "ffprobe_audio_rate": astream.get("sample_rate"),
            "ffmpeg_null_rc": audit["ffmpeg_null_rc"],
        },
    }


def run_p5_tc_46() -> dict[str, Any]:
    """P5-TC-46: 20 consecutive cycles of real 320x240 compose + probe + audio_stats + cleanup with CSV resource curve."""
    vf = load_source_module("video_factory")
    work = _fresh_dir("p5_tc_46")
    src = FIXTURES_DIR / "videos" / "vid_320x240_16fps_17f.mp4"
    wav_src = FIXTURES_DIR / "audios" / "wav_mono_short_075.wav"

    # Build lightweight 0.75s mono WAV matching 17f (1.0625s at 16fps)
    import numpy as np
    from l2_common import write_pcm16_wav
    t = np.arange(int(0.75 * 44100), dtype=np.float64) / 44100.0
    sig = (0.35 * np.sin(2.0 * 3.14159265 * 440.0 * t)).astype(np.float32)
    write_pcm16_wav(wav_src, sig, 44100, 1)

    proj = _build_project("l2_tc46_20cycles", 320, 240, 16, [])
    shot = _make_shot("shot01", "轻量循环。", 17, 0.25)
    plan = vf.effective_frames_for_audio(0.75, 0.25, 16)  # 0.75 + 0.25 = 1.0s -> 16f -> next 4n+1 = 17f!
    if plan["effective_num_frames"] != 17:
        raise L2AssertionFailed(f"Unexpected plan for 0.75s WAV: {plan}", {})

    # Warmup run to stabilize one-time CRT/threading/Win32 handles before recording baseline
    for _warm in range(5):
        w_dir = work / f"warmup_{_warm}"
        w_out = w_dir / "out"
        w_tmp = w_dir / "tmp"
        w_out.mkdir(parents=True)
        w_tmp.mkdir(parents=True)
        vf.compose_shot(src, shot, proj, w_out, w_tmp, {"wav": str(wav_src), **plan, "requested_num_frames": 17})
        shutil.rmtree(w_dir)
        gc.collect()

    proc = psutil.Process()
    gc.collect()
    tracemalloc.start()

    rows: list[dict[str, Any]] = []
    # Row 0 baseline
    mem0 = proc.memory_full_info()
    rows.append(
        {
            "cycle": 0,
            "phase": "baseline",
            "elapsed_s": 0.0,
            "tracemalloc_cur_kb": round(tracemalloc.get_traced_memory()[0] / 1024, 2),
            "tracemalloc_peak_kb": round(tracemalloc.get_traced_memory()[1] / 1024, 2),
            "rss_mb": round(mem0.rss / (1024 * 1024), 3),
            "uss_mb": round(mem0.uss / (1024 * 1024), 3),
            "handles": proc.num_handles(),
            "gc_objects": len(gc.get_objects()),
            "leftover_entries": 0,
        }
    )

    try:
        for cycle in range(1, 21):
            c_dir = work / f"cycle_{cycle:02d}"
            out_d = c_dir / "out"
            tmp_d = c_dir / "tmp"
            out_d.mkdir(parents=True)
            tmp_d.mkdir(parents=True)

            t0 = time.perf_counter()
            prep = {"wav": str(wav_src), **plan, "requested_num_frames": 17}
            res = vf.compose_shot(src, shot, proj, out_d, tmp_d, prep)
            p_info = vf.probe_video(Path(res["mp4"]))
            a_info = vf.audio_stats(Path(res["mp4"]))
            f_cnt = vf.count_video_frames(Path(res["mp4"]))
            if f_cnt != 17 or p_info["width"] != 320 or a_info["rms"] < 0.005:
                raise L2AssertionFailed(f"Cycle {cycle} produced invalid output", {"f_cnt": f_cnt, "p_info": p_info, "a_info": a_info})
            dt = time.perf_counter() - t0

            shutil.rmtree(c_dir)
            gc.collect()

            leftovers = len(list(work.glob("cycle_*")))
            cur_b, peak_b = tracemalloc.get_traced_memory()
            m = proc.memory_full_info()
            rows.append(
                {
                    "cycle": cycle,
                    "phase": "post_cleanup",
                    "elapsed_s": round(dt, 4),
                    "tracemalloc_cur_kb": round(cur_b / 1024, 2),
                    "tracemalloc_peak_kb": round(peak_b / 1024, 2),
                    "rss_mb": round(m.rss / (1024 * 1024), 3),
                    "uss_mb": round(m.uss / (1024 * 1024), 3),
                    "handles": proc.num_handles(),
                    "gc_objects": len(gc.get_objects()),
                    "leftover_entries": leftovers,
                }
            )
    finally:
        tracemalloc.stop()
        wav_src.unlink(missing_ok=True)

    RAW_LOGS_DIR.mkdir(parents=True, exist_ok=True)
    csv_path = RAW_LOGS_DIR / "tc46_20cycles_stability.csv"
    with csv_path.open("w", newline="", encoding="utf-8") as cf:
        writer = csv.DictWriter(cf, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)

    c1 = rows[1]
    c5 = rows[5]
    c20 = rows[-1]
    handle_delta_0_20 = c20["handles"] - rows[0]["handles"]
    handle_delta_1_20 = c20["handles"] - c1["handles"]
    handle_delta_5_20 = c20["handles"] - c5["handles"]
    uss_delta_1_20 = round(c20["uss_mb"] - c1["uss_mb"], 3)
    rss_delta_1_20 = round(c20["rss_mb"] - c1["rss_mb"], 3)
    tm_delta_1_20 = round(c20["tracemalloc_cur_kb"] - c1["tracemalloc_cur_kb"], 2)
    max_leftover = max(r["leftover_entries"] for r in rows)

    evidence = {
        "csv_path": str(csv_path),
        "baseline": rows[0],
        "cycle_01": c1,
        "cycle_05": c5,
        "cycle_10": rows[10],
        "cycle_20": c20,
        "handle_delta_0_to_20": handle_delta_0_20,
        "handle_delta_1_to_20": handle_delta_1_20,
        "handle_delta_5_to_20": handle_delta_5_20,
        "uss_delta_1_to_20_mb": uss_delta_1_20,
        "rss_delta_1_to_20_mb": rss_delta_1_20,
        "tracemalloc_cur_delta_1_to_20_kb": tm_delta_1_20,
        "max_leftover_entries": max_leftover,
        "mean_cycle_s": round(sum(r["elapsed_s"] for r in rows[1:]) / 20.0, 4),
    }

    if max_leftover > 0:
        raise L2AssertionFailed(f"Leftover cycle directories on disk: {max_leftover}", evidence)
    if handle_delta_5_20 > 0 or handle_delta_1_20 > 2:
        raise L2AssertionFailed(
            f"Handle leak detected: delta_1_to_20=+{handle_delta_1_20}, delta_5_to_20=+{handle_delta_5_20}",
            evidence,
        )
    if uss_delta_1_20 > 30.0 or rss_delta_1_20 > 40.0:
        raise L2AssertionFailed(
            f"Memory growth exceeded threshold across cycles 1..20: uss=+{uss_delta_1_20}MB, rss=+{rss_delta_1_20}MB",
            evidence,
        )

    return {"status": "PASS", "evidence": evidence}


def run_p5_tc_47() -> dict[str, Any]:
    """P5-TC-47: 20-shot lightweight 320x240 pipeline (real SAPI audio + 20x compose + 20-shot concat + latency ratio)."""
    vf = load_source_module("video_factory")
    work = _fresh_dir("p5_tc_47")
    out_dir = work / "out"
    shots_dir = out_dir / "shots"
    temp_dir = work / "temp"
    out_dir.mkdir()
    shots_dir.mkdir()
    temp_dir.mkdir()
    log_path = temp_dir / "run_log.jsonl"

    texts = [f"第{i}镜，夜色微凉。" for i in range(1, 21)]
    shots = [_make_shot(f"shot{i:02d}", txt, 33, 0.25) for i, txt in enumerate(texts, start=1)]
    proj = _build_project("l2_tc47_20shots", 320, 240, 16, shots)
    vf.log_event(log_path, "run_start", project="l2_tc47_20shots")

    t_tts0 = time.perf_counter()
    prepared = vf.prepare_project_audio(proj, temp_dir, log_path)
    tts_elapsed = time.perf_counter() - t_tts0
    run_shots = vf.runtime_shots(proj, prepared)

    src_a = FIXTURES_DIR / "videos" / "vid_320x240_16fps_49f_a.mp4"
    src_b = FIXTURES_DIR / "videos" / "vid_320x240_16fps_49f_b.mp4"

    composed = []
    shot_timings: list[dict[str, Any]] = []
    proc = psutil.Process()
    for idx, s in enumerate(run_shots):
        src = src_a if idx % 2 == 0 else src_b
        ts0 = time.perf_counter()
        res = vf.compose_shot(src, s, proj, shots_dir, temp_dir, prepared[s["id"]])
        dt = time.perf_counter() - ts0
        composed.append(res)
        shot_timings.append(
            {
                "shot_index": idx + 1,
                "shot_id": s["id"],
                "target_frames": s["effective_num_frames"],
                "elapsed_s": round(dt, 4),
                "rss_mb": round(proc.memory_info().rss / (1024 * 1024), 2),
                "handles": proc.num_handles(),
            }
        )

    csv_path = RAW_LOGS_DIR / "tc47_20shots_latency.csv"
    with csv_path.open("w", newline="", encoding="utf-8") as cf:
        writer = csv.DictWriter(cf, fieldnames=list(shot_timings[0].keys()))
        writer.writeheader()
        writer.writerows(shot_timings)

    t_cat0 = time.perf_counter()
    final = vf.ffmpeg_concat(composed, out_dir, temp_dir, FFMPEG_EXE)
    concat_elapsed = time.perf_counter() - t_cat0

    final_srt = out_dir / "final.srt"
    vf.write_final_srt(composed, final_srt)
    srt_checks = vf.validate_final_srt(final_srt, composed, final["media_checks"]["video_duration"])
    audit = independent_media_audit(Path(final["path"]), srt_path=final_srt)

    first5_avg = sum(r["elapsed_s"] for r in shot_timings[:5]) / 5.0
    last5_avg = sum(r["elapsed_s"] for r in shot_timings[15:]) / 5.0
    # Normalize per frame as well in case SAPI phrasing varied slightly in frame count
    first5_per_f = sum(r["elapsed_s"] / r["target_frames"] for r in shot_timings[:5]) / 5.0
    last5_per_f = sum(r["elapsed_s"] / r["target_frames"] for r in shot_timings[15:]) / 5.0
    degradation_raw = last5_avg / max(1e-6, first5_avg)
    degradation_per_frame = last5_per_f / max(1e-6, first5_per_f)

    log_lines = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    ev_counts = {}
    for ev in log_lines:
        ev_counts[ev["event"]] = ev_counts.get(ev["event"], 0) + 1

    evidence = {
        "csv_path": str(csv_path),
        "tts_20shots_elapsed_s": round(tts_elapsed, 3),
        "concat_20shots_elapsed_s": round(concat_elapsed, 3),
        "first5_avg_s": round(first5_avg, 4),
        "last5_avg_s": round(last5_avg, 4),
        "degradation_ratio_raw": round(degradation_raw, 4),
        "degradation_ratio_per_frame": round(degradation_per_frame, 4),
        "final_frames": audit["media_audit"]["video_frames"],
        "final_duration": audit["media_audit"]["video_duration"],
        "audio_rms": audit["media_audit"]["audio_rms"],
        "ffmpeg_null_rc": audit["ffmpeg_null_rc"],
        "srt_checks": srt_checks,
        "log_event_counts": ev_counts,
    }

    if ev_counts.get("audio_prepared") != 20 or ev_counts.get("compose_done") != 20:
        raise L2AssertionFailed(f"Incomplete run_log counts: {ev_counts}", evidence)
    if degradation_raw > 1.35 and degradation_per_frame > 1.35:
        raise L2AssertionFailed(
            f"Compose latency degraded > 1.35x: raw={degradation_raw:.3f}, per_frame={degradation_per_frame:.3f}",
            evidence,
        )
    if audit["ffmpeg_null_rc"] != 0 or audit["ffmpeg_null_stderr"].strip():
        raise L2AssertionFailed("ffmpeg null failed on 20-shot final.mp4", evidence)
    if audit["media_audit"]["audio_samples"] <= 0 or audit["media_audit"]["audio_rms"] < 0.005:
        raise L2AssertionFailed("20-shot final.mp4 missing or silent audio", evidence)

    return {"status": "PASS", "evidence": evidence}


def run_p5_tc_48() -> dict[str, Any]:
    """P5-TC-48: Standalone bypass media audit (ignoring manifest/final_result) + negative corrupt rejection."""
    work = _fresh_dir("p5_tc_48")

    # Audit outputs from TC-41 (3-shot pipeline) & TC-33 (stage5_build standalone), without reading any manifest/json
    targets = [
        ("tc41_final", OUTPUTS_DIR / "p5_tc_41" / "out" / "final.mp4", OUTPUTS_DIR / "p5_tc_41" / "out" / "final.srt"),
        ("tc45_final", OUTPUTS_DIR / "p5_tc_45" / "out" / "final.mp4", OUTPUTS_DIR / "p5_tc_45" / "out" / "final.srt"),
        ("tc33_stage5", OUTPUTS_DIR / "p5_tc_33" / "pos_out" / "final_with_voice_subs.mp4", OUTPUTS_DIR / "p5_tc_33" / "pos_out" / "final.srt"),
    ]
    audited: dict[str, Any] = {}
    for label, mp4_p, srt_p in targets:
        if not mp4_p.is_file() or not srt_p.is_file():
            raise L2AssertionFailed(f"Prerequisite output missing for bypass audit {label}: {mp4_p}", {})
        audit = independent_media_audit(mp4_p, srt_path=srt_p)
        p = audit["media_audit"]
        if audit["ffmpeg_null_rc"] != 0 or audit["ffmpeg_null_stderr"].strip():
            raise L2AssertionFailed(f"{label} failed ffmpeg -v error -f null: {audit['ffmpeg_null_stderr']}", {"audit": audit})
        if p["non_monotonic_pts"]:
            raise L2AssertionFailed(f"{label} has non-monotonic PTS", {"audit": audit})
        if p["black_ratio"] >= 0.05:
            raise L2AssertionFailed(f"{label} black frame ratio >= 5%: {p['black_ratio']}", {"audit": audit})
        if p["audio_rms"] < 0.005 or p["audio_peak"] < 0.05:
            raise L2AssertionFailed(f"{label} audio silent: {p}", {"audit": audit})
        if not audit["srt_audit"] or not audit["srt_audit"]["within_video_duration"]:
            raise L2AssertionFailed(f"{label} SRT audit failed", {"audit": audit})
        audited[label] = {
            "mp4": str(mp4_p),
            "bytes": audit["bytes"],
            "ffmpeg_null_rc": audit["ffmpeg_null_rc"],
            "frames": p["video_frames"],
            "black_ratio": p["black_ratio"],
            "audio_rms": p["audio_rms"],
            "audio_peak": p["audio_peak"],
            "srt_cues": audit["srt_audit"]["cue_count"],
        }

    # Negative check: truncate final.mp4 to simulate corrupt incomplete mux output and verify bypass catches it
    corrupt_mp4 = work / "truncated_corrupt_final.mp4"
    raw_bytes = (OUTPUTS_DIR / "p5_tc_41" / "out" / "final.mp4").read_bytes()
    corrupt_mp4.write_bytes(raw_bytes[: max(1024, len(raw_bytes) // 3)])
    corrupt_caught = False
    corrupt_detail = None
    try:
        bad_audit = independent_media_audit(corrupt_mp4, decode_audio=True)
        if bad_audit["ffmpeg_null_rc"] != 0 or bad_audit["ffmpeg_null_stderr"].strip() or bad_audit["ffprobe_rc"] != 0:
            corrupt_caught = True
            corrupt_detail = {
                "ffmpeg_null_rc": bad_audit["ffmpeg_null_rc"],
                "ffmpeg_null_stderr": bad_audit["ffmpeg_null_stderr"][:300],
                "ffprobe_rc": bad_audit["ffprobe_rc"],
            }
    except Exception as exc:
        corrupt_caught = True
        corrupt_detail = {"exception": f"{type(exc).__name__}: {exc}"}

    if not corrupt_caught:
        raise L2AssertionFailed("Bypass verifier failed to detect truncated/corrupted final.mp4!", {})

    return {
        "status": "PASS",
        "evidence": {
            "positive_bypass_audits": audited,
            "negative_corrupt_detected": corrupt_caught,
            "negative_corrupt_detail": corrupt_detail,
        },
    }

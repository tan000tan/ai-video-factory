"""Strictly serial Phase 5 L2 Baseline Runner (16 REV3 cases, zero Mock, full raw logs & hash/process integrity)."""

from __future__ import annotations

import json
import os
import sys
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

from l2_common import (
    L2AssertionFailed,
    OUTPUTS_DIR,
    RAW_LOGS_DIR,
    REPORTS_DIR,
    TEST_RESULTS_DIR,
    collect_protected_hashes,
    list_tracked_processes,
)
from make_l2_fixtures import generate_all_fixtures
import test_l2_audio_and_probe as mod_audio
import test_l2_subtitles_and_tts as mod_subs
import test_l2_pipeline_and_stability as mod_pipe


EXPECTED_L2_CASES: list[tuple[str, str, Callable[[], dict[str, Any]]]] = [
    ("P5-TC-23", "video_factory.probe_video & count_video_frames real MP4 + invalid/corrupt", mod_audio.run_p5_tc_23),
    ("P5-TC-24", "compose_shot 4n+1=33f alignment + trailing silence padding", mod_audio.run_p5_tc_24),
    ("P5-TC-25", "long audio overflow reject + 129f limit + stage5_build contract compare", mod_audio.run_p5_tc_25),
    ("P5-TC-26", "read_wav_mono16 & compose_shot 5 bad WAV rejections", mod_audio.run_p5_tc_26),
    ("P5-TC-27", "all-zero / weak rms=0.001 / no-audio silent media detection", mod_audio.run_p5_tc_27),
    ("P5-TC-28", "80-char CN/EN unsplit subtitle overflow boundary (known GAP-01)", mod_subs.run_p5_tc_28),
    ("P5-TC-29", "special punctuation/digits glyph check + font fallback + empty subtitle reject", mod_subs.run_p5_tc_29),
    ("P5-TC-30", "validate_final_srt & validate_cues 6 abnormal SRT rejections", mod_subs.run_p5_tc_30),
    ("P5-TC-31", "2-shot compose -> concat -> final.srt bottom/top ROI pixel diff", mod_subs.run_p5_tc_31),
    ("P5-TC-32", "non-integer broadcast FPS 24000/1001 & 30000/1001 across scripts", mod_subs.run_p5_tc_32),
    ("P5-TC-33", "stage5_build.py + stage5_synthesize.ps1 real SAPI E2E + bad voice reject", mod_subs.run_p5_tc_33),
    ("P5-TC-41", "3-shot real assembly 7-way consistency (clips/shots/final/srt/manifest/log/runtime)", mod_pipe.run_p5_tc_41),
    ("P5-TC-45", "heterogeneous 25f+33f+41f ffmpeg_concat & validate_final_timeline", mod_pipe.run_p5_tc_45),
    ("P5-TC-46", "20 consecutive real 320x240 compose+probe cycles leak & handle curve", mod_pipe.run_p5_tc_46),
    ("P5-TC-47", "20-shot lightweight 320x240 SAPI+compose+concat stability & latency ratio", mod_pipe.run_p5_tc_47),
    ("P5-TC-48", "standalone bypass media audit (ffmpeg/ffprobe, zero PyAV) + corrupt detect", mod_pipe.run_p5_tc_48),
]


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _compare_hash_dicts(pre: dict[str, Any], post: dict[str, Any]) -> dict[str, Any]:
    diffs: dict[str, Any] = {}
    for grp in set(pre) | set(post):
        p_grp = pre.get(grp, {})
        q_grp = post.get(grp, {})
        changed = []
        for k in sorted(set(p_grp) | set(q_grp)):
            if p_grp.get(k) != q_grp.get(k):
                changed.append({"file": k, "pre": p_grp.get(k), "post": q_grp.get(k)})
        diffs[grp] = {"unchanged": len(changed) == 0, "file_count_pre": len(p_grp), "file_count_post": len(q_grp), "diffs": changed}
    return diffs


def main() -> int:
    assert os.environ.get("PYTHONDONTWRITEBYTECODE") == "1" or sys.dont_write_bytecode, (
        "Must execute with python.exe -B or PYTHONDONTWRITEBYTECODE=1"
    )
    RAW_LOGS_DIR.mkdir(parents=True, exist_ok=True)
    TEST_RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    OUTPUTS_DIR.mkdir(parents=True, exist_ok=True)

    run_ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    raw_log_path = RAW_LOGS_DIR / f"l2_baseline_raw_{run_ts}.log"
    latest_log_path = RAW_LOGS_DIR / "l2_baseline_raw_latest.log"

    log_lines: list[str] = []

    def emit(msg: str) -> None:
        line = f"[{_now_iso()}] {msg}"
        print(line, flush=True)
        log_lines.append(line)

    emit(f"L2 Baseline Start (run_ts={run_ts}, pid={os.getpid()}, expected_cases={len(EXPECTED_L2_CASES)})")

    pre_hashes = collect_protected_hashes()
    pre_procs = list_tracked_processes()
    emit(f"Pre-run protected counts: { {k: len(v) for k, v in pre_hashes.items()} }; tracked_procs={len(pre_procs)}")

    emit("Ensuring deterministic L2 fixtures...")
    fixtures_inv = generate_all_fixtures(force=False)
    emit(f"Fixtures ready: videos={len(fixtures_inv['videos'])}, audios={len(fixtures_inv['audios'])}, total_bytes={fixtures_inv['total_bytes']}")

    suite_t0 = time.perf_counter()
    results: list[dict[str, Any]] = []
    counts = {"PASS": 0, "FAIL": 0, "BLOCKED": 0, "SKIP": 0, "INCONCLUSIVE": 0, "ERROR": 0}

    for test_id, desc, fn in EXPECTED_L2_CASES:
        emit(f"--- START {test_id}: {desc} ---")
        t0 = time.perf_counter()
        status = "ERROR"
        failure_msg = None
        tb_str = None
        evidence: dict[str, Any] = {}
        try:
            out = fn()
            status = out.get("status", "PASS")
            evidence = out.get("evidence", {})
            failure_msg = out.get("failure_message")
        except L2AssertionFailed as exc:
            status = "FAIL"
            failure_msg = str(exc)
            evidence = exc.evidence
            tb_str = traceback.format_exc()[-3000:]
        except AssertionError as exc:
            status = "FAIL"
            failure_msg = str(exc)
            tb_str = traceback.format_exc()[-3000:]
        except Exception as exc:
            status = "ERROR"
            failure_msg = f"{type(exc).__name__}: {exc}"
            tb_str = traceback.format_exc()[-4000:]

        dt = round(time.perf_counter() - t0, 4)
        counts[status] = counts.get(status, 0) + 1
        emit(f"--- END {test_id}: status={status} elapsed={dt}s msg={failure_msg or 'ok'} ---")
        results.append(
            {
                "test_id": test_id,
                "description": desc,
                "status": status,
                "elapsed_seconds": dt,
                "mock_count": 0,
                "failure_message": failure_msg,
                "traceback": tb_str,
                "evidence": evidence,
            }
        )

    suite_elapsed = round(time.perf_counter() - suite_t0, 4)
    post_hashes = collect_protected_hashes()
    hash_compare = _compare_hash_dicts(pre_hashes, post_hashes)
    post_procs = list_tracked_processes()

    # Check exact disk usage under tests/phase5/l2
    l2_total_bytes = sum(p.stat().st_size for p in _THIS_DIR.rglob("*") if p.is_file())
    outputs_bytes = sum(p.stat().st_size for p in OUTPUTS_DIR.rglob("*") if p.is_file())

    summary = {
        "schema_version": 1,
        "run_timestamp": run_ts,
        "started_finished_at": _now_iso(),
        "total_expected": len(EXPECTED_L2_CASES),
        "total_executed": len(results),
        "expected_ids": [x[0] for x in EXPECTED_L2_CASES],
        "executed_ids": [r["test_id"] for r in results],
        "counts": counts,
        "suite_elapsed_seconds": suite_elapsed,
        "disk_usage": {
            "fixtures_bytes": fixtures_inv["total_bytes"],
            "outputs_bytes": outputs_bytes,
            "l2_tree_total_bytes": l2_total_bytes,
        },
        "integrity_checks": {
            "hash_compare": hash_compare,
            "pre_tracked_processes": pre_procs,
            "post_tracked_processes": post_procs,
            "new_stray_processes": [
                p for p in post_procs if p["pid"] not in {x["pid"] for x in pre_procs} and p["pid"] != os.getpid()
            ],
        },
        "results": results,
    }

    json_ts_path = TEST_RESULTS_DIR / f"l2_baseline_{run_ts}.json"
    json_latest_path = TEST_RESULTS_DIR / "l2_baseline_results.json"
    payload = json.dumps(summary, ensure_ascii=False, indent=2)
    json_ts_path.write_text(payload, encoding="utf-8")
    json_latest_path.write_text(payload, encoding="utf-8")

    emit(f"L2 Baseline Complete: counts={counts}, total_elapsed={suite_elapsed}s, l2_bytes={l2_total_bytes}")
    emit(f"Integrity scripts unchanged={hash_compare['scripts']['unchanged']}, config unchanged={hash_compare['config']['unchanged']}")
    raw_text = "\n".join(log_lines) + "\n"
    raw_log_path.write_text(raw_text, encoding="utf-8")
    latest_log_path.write_text(raw_text, encoding="utf-8")
    return 1 if (counts.get("FAIL", 0) + counts.get("ERROR", 0)) > 0 else 0


if __name__ == "__main__":
    raise SystemExit(main())

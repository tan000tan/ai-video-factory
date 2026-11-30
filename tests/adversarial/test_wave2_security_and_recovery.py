# -*- coding: utf-8 -*-
"""Wave 2 对抗与集成测试 — UNC 字体拦截、开源字体优先、落盘死锁恢复、ComfyUI 隔离、YAML 保护、TTS 原子性及管道防阻塞。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import vf_ssot as ssot
import video_factory as vf


def _minimal_project_dict(project_id: str = "adv_proj") -> dict:
    return {
        "schema_version": 1,
        "project_id": project_id,
        "title": "对抗测试",
        "resolution": [832, 480],
        "fps": 16,
        "voice": "Microsoft Huihui Desktop",
        "speech_rate": 2,
        "shots": [
            {
                "id": "shot01",
                "prompt": "quiet misty forest",
                "negative_prompt": ssot.NEGATIVE_PROMPT,
                "narration": "雾林深处。",
                "subtitle": "雾林深处。",
                "num_frames": 33,
                "steps": 30,
                "cfg": 6.0,
                "seed": 12345,
                "sampler": "uni_pc",
                "scheduler": "simple",
                "shift": 8.0,
                "tail_padding": 0.25,
            }
        ],
    }


class TestWave2SecurityAndRecovery(unittest.TestCase):
    def test_unc_font_path_blocked_and_opensource_font_preferred(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pj = Path(td) / "project.json"
            bad = _minimal_project_dict()
            bad["subtitle_font"] = r"\\10.0.0.1\share\evil.ttf"
            pj.write_text(json.dumps(bad), encoding="utf-8")
            with self.assertRaises(ValueError) as ctx:
                vf.load_project(pj)
            self.assertIn("UNC", str(ctx.exception))

        with self.assertRaises(ValueError):
            vf.choose_font(Path(r"\\attacker\share\font.ttf"), 24)

        # 本机装有 Noto Sans SC Bold (TrueType).otf 时，即使传入 msyhbd.ttc 作为默认也应优先命中开源静态字体
        noto_candidates = [p for p in ssot.OPENSOURCE_STATIC_FONT_CANDIDATES if p.is_file()]
        if noto_candidates:
            font = vf.choose_font(Path(r"C:\Windows\Fonts\msyhbd.ttc"), 24)
            loaded_path = str(getattr(font, "path", ""))
            self.assertIn("Noto", loaded_path)

    def test_yaml_runtime_generation_preserves_prefix_and_never_touches_tools(self) -> None:
        raw_yaml = (
            "# User custom\n"
            "sd_extra:\n"
            "    extra_key: keep_me\n"
            "    base_path: D:/CustomModels\n\n"
            "comfyui:\n"
            "    is_default: true\n"
            "    base_path: D:/Old/models\n"
            "    diffusion_models: diffusion_models\n"
        )
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            portable = td_p / "tools" / "ComfyUI_windows_portable"
            comfy_dir = portable / "ComfyUI"
            py_dir = portable / "python_embeded"
            comfy_dir.mkdir(parents=True)
            py_dir.mkdir(parents=True)
            (py_dir / "python.exe").write_bytes(b"stub")
            (comfy_dir / "main.py").write_text("# stub", encoding="utf-8")
            orig_yaml = comfy_dir / "extra_model_paths.yaml"
            orig_yaml.write_text(raw_yaml, encoding="utf-8")
            clips_dir = td_p / "clips"
            temp_dir = td_p / "temp"
            clips_dir.mkdir()
            temp_dir.mkdir()

            old_root = vf.ROOT
            try:
                vf.setup_paths(str(td_p))
                mock_proc = mock.MagicMock()
                mock_proc.poll.return_value = None
                with mock.patch("subprocess.Popen", return_value=mock_proc) as popen_mock, \
                     mock.patch.object(vf, "server_health", return_value={"system": "ok"}):
                    proc, stdout, stderr = vf.start_comfy(8199, clips_dir, temp_dir)
                    try:
                        # 原 tools 下文件绝不被改写，也不产生 .yaml.bak
                        self.assertEqual(orig_yaml.read_text(encoding="utf-8"), raw_yaml)
                        self.assertFalse(orig_yaml.with_suffix(".yaml.bak").exists())

                        # runtime.yaml 生成在 temp_dir 下，仅改 comfyui.base_path，保留前置 sd_extra
                        rt_yaml = temp_dir / "extra_model_paths.runtime.yaml"
                        self.assertTrue(rt_yaml.is_file())
                        rt_text = rt_yaml.read_text(encoding="utf-8")
                        self.assertIn("D:/CustomModels", rt_text)
                        self.assertIn((td_p / "models").as_posix(), rt_text)
                        self.assertNotIn("D:/Old/models", rt_text)

                        cmd = popen_mock.call_args[0][0]
                        self.assertIn("--disable-assets", cmd)
                        self.assertIn("--user-directory", cmd)
                        self.assertIn("--temp-directory", cmd)
                        self.assertIn("--extra-model-paths-config", cmd)
                    finally:
                        vf.close_handles_independently(stdout, stderr)
            finally:
                vf.setup_paths(str(old_root))

    def test_port_lock_prevents_duplicate_allocation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            old_root = vf.ROOT
            try:
                vf.setup_paths(td)
                with mock.patch.object(vf, "port_free", return_value=True):
                    p1 = vf.find_port()
                    p2 = vf.find_port()
                    self.assertNotEqual(p1, p2)
                    vf._release_port_lock(p1)
                    vf._release_port_lock(p2)
                    p3 = vf.find_port()
                    self.assertEqual(p3, p1)
                    vf._release_port_lock(p3)
            finally:
                vf.setup_paths(str(old_root))

    def test_zero_byte_and_corrupt_sidecar_sha256_handled_safely(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            clips_dir = Path(td) / "clips"
            clips_dir.mkdir()
            proj = _minimal_project_dict()
            shot = proj["shots"][0]
            key = vf.shot_cache_key(proj, shot)
            clip_p = clips_dir / f"shot_{shot['id']}_{shot['seed']}_{shot['num_frames']}f_{key}_00001_.mp4"
            clip_p.write_bytes(b"fake_video_bytes")

            # 0B sidecar 不得抛 IndexError，应安全拒绝复用
            sidecar = clip_p.with_suffix(".sha256")
            sidecar.write_bytes(b"")
            self.assertIsNone(vf.find_reusable_clip(clips_dir, proj, shot))

            # 损坏 sidecar 同样拒绝绕过校验
            sidecar.write_text("CORRUPT_NOT_HEX", encoding="utf-8")
            self.assertIsNone(vf.find_reusable_clip(clips_dir, proj, shot))

    def test_resume_recovers_from_final_mp4_without_manifest_and_blocks_mismatched_assume_complete(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            pj = td_p / "project.json"
            proj = _minimal_project_dict("proj_a")
            pj.write_text(json.dumps(proj, ensure_ascii=False), encoding="utf-8")

            out_dir = td_p / "out"
            out_dir.mkdir()
            # 模拟写完 final.mp4 后崩溃，manifest.json 缺失
            (out_dir / "final.mp4").write_bytes(b"partial_final_mp4")
            (out_dir / "final.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nhi\n", encoding="utf-8")

            # 1) 不传 --rebuild-final 应返回 rc=2 (可恢复阻塞提示，非死锁异常)
            blocked_args = SimpleNamespace(
                root=None,
                project=str(pj),
                out_dir=str(out_dir),
                temp_dir=str(td_p / "tmp_blocked"),
                timeout=1800,
                rebuild_final=False,
                assume_complete=False,
            )
            rc_blocked = vf.cmd_resume(blocked_args)
            self.assertEqual(rc_blocked, 2)

            # 2) 无 manifest 的目录，传入 --rebuild-final 应能成功备份残片并推进恢复（测试 mock 掉 GPU/ffmpeg 后段）
            rebuild_args = SimpleNamespace(
                root=None,
                project=str(pj),
                out_dir=str(out_dir),
                temp_dir=str(td_p / "tmp_rebuild"),
                timeout=1800,
                rebuild_final=True,
                assume_complete=False,
            )

            fake_clip = out_dir / "clips" / "c.mp4"
            fake_clip.parent.mkdir(parents=True, exist_ok=True)
            fake_clip.write_bytes(b"clip")

            def fake_concat(composed, target_base, t_dir, ff):
                mp4 = target_base / "final.mp4"
                mp4.write_bytes(b"rebuilt_final_mp4")
                return {
                    "path": str(mp4),
                    "sha256": vf.sha256_file(mp4),
                    "bytes": mp4.stat().st_size,
                    "media_checks": {"video_duration": 2.0625},
                }

            with mock.patch.object(vf, "find_ffmpeg", return_value=Path("ffmpeg")), \
                 mock.patch.object(vf, "find_ffprobe", return_value=Path("ffprobe")), \
                 mock.patch("subprocess.run", return_value=mock.MagicMock(returncode=0, stdout="ffmpeg version test", stderr="")), \
                 mock.patch.object(vf, "prepare_project_audio", return_value={"shot01": {"wav": "a.wav", "audio_duration": 1.0, "target_duration": 2.0625, "effective_num_frames": 33, "requested_num_frames": 33}}), \
                 mock.patch.object(vf, "find_reusable_clip", return_value={"shot_id": "shot01", "path": str(fake_clip), "probe": {"frames": 33}, "reused": True}), \
                 mock.patch.object(vf, "compose_shot", return_value={"shot_id": "shot01", "output_duration": 2.0625, "cues": [{"start": 0.1, "end": 1.0, "text": "雾林深处。"}]}), \
                 mock.patch.object(vf, "ffmpeg_concat", side_effect=fake_concat), \
                 mock.patch.object(vf, "validate_final_srt", return_value={"ok": True}), \
                 mock.patch.object(vf, "audio_stats", return_value={"rms": 0.1, "peak": 0.5, "duration": 2.0}):
                rc_ok = vf.cmd_resume(rebuild_args)
            self.assertEqual(rc_ok, 0)
            self.assertTrue((out_dir / "manifest.json").is_file())
            self.assertTrue(list(out_dir.glob("final.mp4.bak.*")))

            # 3) --assume-complete 对无关 project.json 必须拒绝
            legacy_out = td_p / "legacy_out"
            legacy_out.mkdir()
            legacy_mp4 = legacy_out / "final.mp4"
            legacy_mp4.write_bytes(b"legacy_mp4")
            (legacy_out / "final.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nhi\n", encoding="utf-8")
            legacy_manifest = {
                "status": "ok",
                "final": {"sha256": vf.sha256_file(legacy_mp4)},
                "requested_project": _minimal_project_dict("proj_original"),
            }
            (legacy_out / "manifest.json").write_text(json.dumps(legacy_manifest), encoding="utf-8")

            pj_other = td_p / "other.json"
            pj_other.write_text(json.dumps(_minimal_project_dict("proj_other"), ensure_ascii=False), encoding="utf-8")

            legacy_args = SimpleNamespace(
                root=None,
                project=str(pj_other),
                out_dir=str(legacy_out),
                temp_dir=str(td_p / "tmp_legacy"),
                timeout=1800,
                rebuild_final=False,
                assume_complete=True,
            )

            rc_mismatch = vf.cmd_resume(legacy_args)
            self.assertEqual(rc_mismatch, 2, "无关 project.json 传入 --assume-complete 必须被拒绝")

            pj_same = td_p / "same.json"
            pj_same.write_text(json.dumps(_minimal_project_dict("proj_original"), ensure_ascii=False), encoding="utf-8")
            legacy_args.project = str(pj_same)
            rc_match = vf.cmd_resume(legacy_args)
            self.assertEqual(rc_match, 0)

    def test_diagnose_error_accuracy_and_no_161_false_match(self) -> None:
        hint1 = vf.diagnose_error(RuntimeError("port 16100 unreachable"))
        self.assertNotIn("project.json", hint1)
        hint2 = vf.diagnose_error(FileNotFoundError(r"C:\ComfyUI\projects\missing_project.json"))
        self.assertIn("找不到指定文件", hint2)
        self.assertIn('"python" "scripts/video_factory.py"', vf.diagnose_error(RuntimeError("out of memory")))

    def test_generate_clip_fast_fails_on_dead_comfy_proc(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            proj = _minimal_project_dict()
            dead_proc = mock.MagicMock()
            dead_proc.poll.side_effect = [None, -9]
            dead_proc.returncode = -9
            with mock.patch.object(vf, "http_json", side_effect=[{"prompt_id": "pid1"}, {}]):
                with self.assertRaises(RuntimeError) as ctx:
                    vf.generate_clip(8188, proj, proj["shots"][0], td_p / "clips", td_p / "tmp" if False else td_p, 60, comfy_proc=dead_proc)
                self.assertIn("exited unexpectedly", str(ctx.exception))

    def test_drain_pipes_prevents_large_stderr_deadlock(self) -> None:
        # 子进程向 stderr 打印 512KB 数据（远超 Windows 默认管道缓冲），验证 _drain_pipes_and_wait 不死锁
        p1 = subprocess.Popen(
            [sys.executable, "-B", "-c", "import sys; sys.stderr.write('E' * 524288)"],
            stderr=subprocess.PIPE,
        )
        p2 = subprocess.Popen(
            [sys.executable, "-B", "-c", "import sys; sys.stderr.write('D' * 524288)"],
            stderr=subprocess.PIPE,
        )
        try:
            s1, s2 = vf._drain_pipes_and_wait((p1, 10), (p2, 10))
            self.assertEqual(len(s1), 524288)
            self.assertEqual(len(s2), 524288)
            self.assertEqual(p1.returncode, 0)
            self.assertEqual(p2.returncode, 0)
        finally:
            vf.close_handles_independently(p1.stderr, p2.stderr)

    def test_ps1_tts_failure_leaves_no_partial_wav(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            txt = td_p / "say.txt"
            txt.write_text("你好世界。", encoding="utf-8")
            out_wav = td_p / "voice.wav"
            ps1 = SCRIPTS_DIR / "stage5_synthesize.ps1"
            res = subprocess.run(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(ps1),
                    "-TextFile",
                    str(txt),
                    "-OutputWav",
                    str(out_wav),
                    "-Voice",
                    "NonExistentVoice_ABC",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertFalse(out_wav.exists(), "TTS 失败后绝对不能残留 OutputWav")
            self.assertEqual(list(td_p.glob("voice.wav.tmp.*")), [], "临时 WAV 文件应被清理")

    def test_start_comfy_stderr_open_failure_closes_stdout_and_port_lock(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            portable = td_p / "tools" / "ComfyUI_windows_portable"
            (portable / "ComfyUI").mkdir(parents=True)
            (portable / "python_embeded").mkdir(parents=True)
            (portable / "python_embeded" / "python.exe").write_bytes(b"stub")
            (portable / "ComfyUI" / "main.py").write_text("# stub", encoding="utf-8")
            clips_dir = td_p / "clips"
            temp_dir = td_p / "temp"
            clips_dir.mkdir()
            temp_dir.mkdir()

            old_root = vf.ROOT
            orig_open = Path.open
            mock_stdout = mock.MagicMock()

            def selective_open(path_self, *args, **kwargs):
                name = path_self.name
                if name == "comfyui.stdout.log":
                    return mock_stdout
                if name == "comfyui.stderr.log":
                    raise PermissionError("Access denied on stderr.log")
                return orig_open(path_self, *args, **kwargs)

            try:
                vf.setup_paths(str(td_p))
                with mock.patch.object(vf, "port_free", return_value=True):
                    port = vf.find_port()
                with mock.patch.object(Path, "open", selective_open):
                    with self.assertRaises(PermissionError):
                        vf.start_comfy(port, clips_dir, temp_dir)
                self.assertTrue(mock_stdout.close.called, "打开 stderr.log 失败时已打开的 stdout.log 必须关闭")
                self.assertFalse((td_p / "temp" / ".port_locks" / f"port_{port}.lock").exists(), "端口锁必须释放")
            finally:
                vf.setup_paths(str(old_root))


if __name__ == "__main__":
    unittest.main()

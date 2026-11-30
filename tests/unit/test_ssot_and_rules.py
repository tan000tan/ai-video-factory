# -*- coding: utf-8 -*-
"""Wave 2 单元测试 — SSOT 常量统一、规则修复、--root 安全与 allow_nan=False 覆盖。"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import new_project as np_mod
import vf_ssot as ssot
import video_factory as vf


class TestSsotAndRules(unittest.TestCase):
    def test_ssot_cross_script_and_example_alignment(self) -> None:
        self.assertEqual(ssot.DEFAULT_RESOLUTION, (832, 480))
        self.assertEqual(ssot.DEFAULT_STEPS, 30)
        self.assertEqual(ssot.DEFAULT_TAIL_PADDING, 0.25)
        self.assertEqual(ssot.DEFAULT_TIMEOUT, 1800)
        self.assertEqual(ssot.SOFT_MAX_FRAMES, 81)
        self.assertEqual(ssot.HARD_MAX_FRAMES, 129)
        self.assertEqual(ssot.MAX_SHOTS, 20)

        self.assertEqual(np_mod.MAX_SHOTS, 20)
        self.assertEqual(np_mod.NEGATIVE_PROMPT, ssot.NEGATIVE_PROMPT)

        cfg = json.loads((ROOT / "config" / "settings.example.json").read_text(encoding="utf-8"))
        self.assertEqual(cfg["video"]["default_resolution"], "832x480")
        self.assertEqual(cfg["video"]["default_steps"], 30)
        self.assertEqual(cfg["video"]["hard_max_frames"], 129)
        self.assertEqual(cfg["video"]["max_shots"], 20)
        self.assertEqual(cfg["video"]["default_timeout"], 1800)
        self.assertNotIn("D:\\Agent工作区", json.dumps(cfg, ensure_ascii=False))

    def test_yunhai_not_mistranslated_as_sea(self) -> None:
        feats = np_mod._features("云海翻涌，旅人站在山顶。")
        self.assertNotIn("海", feats["locations"])
        self.assertIn("山顶", feats["locations"])
        units = np_mod._select_segments(np_mod._split_units("云海翻涌，旅人站在山顶。"), 4)
        proj = np_mod._build_project("yunhai_test", "云海测试", units)
        prompt = proj["shots"][0]["prompt"].lower()
        self.assertNotIn("the sea", prompt)
        self.assertIn("mountain summit", prompt)

    def test_new_project_rejects_nonexistent_root_without_creating_dir(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            missing_root = Path(td) / "nonexistent_root_dir"
            self.assertFalse(missing_root.exists())
            env = os.environ.copy()
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            res = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(SCRIPTS_DIR / "new_project.py"),
                    "--root",
                    str(missing_root),
                    "--name",
                    "test",
                    "--text",
                    "旅人走进森林。",
                ],
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertFalse(missing_root.exists(), "--root 不存在时绝对不能反向创建目录")

    def test_stage5_build_help_declares_dev_only(self) -> None:
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        res = subprocess.run(
            [sys.executable, "-B", str(SCRIPTS_DIR / "stage5_build.py"), "--help"],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        self.assertEqual(res.returncode, 0)
        self.assertIn("仅开发者调试使用", res.stdout)

    def test_video_factory_json_dumps_all_forbid_nan(self) -> None:
        src = (SCRIPTS_DIR / "video_factory.py").read_text(encoding="utf-8")
        total = len(re.findall(r"json\.dumps\(", src))
        with_nan = len(re.findall(r"allow_nan\s*=\s*False", src))
        self.assertGreater(total, 0)
        self.assertEqual(total, with_nan, f"video_factory.py 仍有 {total - with_nan} 处 json.dumps 缺 allow_nan=False")

    def test_validate_rejects_over_20_shots_and_over_129_frames(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "project.json"
            base_shot = {
                "id": "shot01",
                "prompt": "quiet misty forest",
                "negative_prompt": ssot.NEGATIVE_PROMPT,
                "narration": "测试。",
                "subtitle": "测试。",
                "num_frames": 33,
                "steps": 30,
                "cfg": 6.0,
                "seed": 12345,
                "sampler": "uni_pc",
                "scheduler": "simple",
                "shift": 8.0,
                "tail_padding": 0.25,
            }
            # 1) >129 frames rejected
            bad_frames = {
                "schema_version": 1,
                "project_id": "p_frames",
                "title": "test",
                "resolution": [832, 480],
                "fps": 16,
                "shots": [{**base_shot, "num_frames": 161}],
            }
            p.write_text(json.dumps(bad_frames), encoding="utf-8")
            with self.assertRaises(ValueError):
                vf.load_project(p)

            # 2) >20 shots rejected
            bad_shots = {
                "schema_version": 1,
                "project_id": "p_shots",
                "title": "test",
                "resolution": [832, 480],
                "fps": 16,
                "shots": [{**base_shot, "id": f"shot{i:02d}"} for i in range(1, 22)],
            }
            p.write_text(json.dumps(bad_shots), encoding="utf-8")
            with self.assertRaises(ValueError):
                vf.load_project(p)


if __name__ == "__main__":
    unittest.main()

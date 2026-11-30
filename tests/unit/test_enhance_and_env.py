# -*- coding: utf-8 -*-
"""Wave 2 单元测试 — enhance_final ffprobe=None 崩溃修复、PNG 清理、check_environment 脱敏与 --root。"""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import check_environment as ce
import enhance_final as ef


class TestEnhanceAndEnv(unittest.TestCase):
    def test_enhance_final_ffprobe_none_returns_rc2_without_attribute_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            ws = td_p / "ws"
            rife_dir = ws / "tools" / "enhance" / "rife-ncnn-vulkan-20221029-windows"
            (rife_dir / "rife-v4.6").mkdir(parents=True, exist_ok=True)
            (rife_dir / "rife-ncnn-vulkan.exe").write_bytes(b"stub")
            fake_ff = ws / "tools" / "ffmpeg" / "ffmpeg.exe"
            fake_ff.parent.mkdir(parents=True, exist_ok=True)
            fake_ff.write_bytes(b"stub")
            vid = td_p / "sample.mp4"
            vid.write_bytes(b"fake")

            # 真实返回 None（不再用 FileNotFoundError 掩盖）
            with mock.patch.object(ef, "find_ffprobe", return_value=None), \
                 mock.patch.object(
                     sys,
                     "argv",
                     [
                         "enhance_final.py",
                         "--root",
                         str(ws),
                         "--ffmpeg",
                         str(fake_ff),
                         "--final",
                         str(vid),
                         "--out-dir",
                         str(td_p / "out_none_fp"),
                     ],
                 ):
                buf = io.StringIO()
                with mock.patch("sys.stdout", buf):
                    rc = ef.main()
                self.assertEqual(rc, 2)
                self.assertIn("TOOL_MISSING ffprobe.exe", buf.getvalue())
                self.assertIn("HINT:", buf.getvalue())

    def test_enhance_final_cleans_intermediate_segment_png_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            ws = td_p / "ws"
            rife_dir = ws / "tools" / "enhance" / "rife-ncnn-vulkan-20221029-windows"
            (rife_dir / "rife-v4.6").mkdir(parents=True, exist_ok=True)
            (rife_dir / "rife-ncnn-vulkan.exe").write_bytes(b"stub")
            fake_ff = ws / "tools" / "ffmpeg" / "ffmpeg.exe"
            fake_ff.parent.mkdir(parents=True, exist_ok=True)
            fake_ff.write_bytes(b"stub")
            fake_fp = ws / "tools" / "ffmpeg" / "ffprobe.exe"
            fake_fp.write_bytes(b"stub")
            vid = td_p / "final.mp4"
            vid.write_bytes(b"fake")
            out_dir = td_p / "enhanced_out"

            def fake_run(cmd):
                c0 = str(cmd[0]).lower()
                if "ffmpeg" in c0:
                    # extract PNGs or assemble mp4
                    if any(str(a).endswith("%04d.png") for a in cmd) and "-i" in cmd and str(vid) not in cmd and str(cmd[-1]).endswith(".mp4"):
                        Path(cmd[-1]).write_bytes(b"enhanced")
                    elif any(str(a).endswith("%04d.png") for a in cmd):
                        png_pat = Path(str([a for a in cmd if str(a).endswith("%04d.png")][0]))
                        png_pat.parent.mkdir(parents=True, exist_ok=True)
                        for idx in range(4):
                            (png_pat.parent / f"{idx:04d}.png").write_bytes(b"png")
                    else:
                        Path(cmd[-1]).write_bytes(b"pre")
                elif "rife" in c0:
                    in_d = Path(cmd[cmd.index("-i") + 1])
                    out_d = Path(cmd[cmd.index("-o") + 1])
                    n_in = len(list(in_d.glob("*.png")))
                    for idx in range(1, n_in * 3 + 1):
                        (out_d / f"{idx:04d}.png").write_bytes(b"rife_png")
                return "", ""

            with mock.patch.object(ef, "find_ffmpeg", return_value=fake_ff), \
                 mock.patch.object(ef, "find_ffprobe", return_value=fake_fp), \
                 mock.patch.object(ef, "probe_video_fps", return_value=16.0), \
                 mock.patch.object(ef, "select_vulkan_gpu_id", return_value=(0, "mock")), \
                 mock.patch.object(ef, "detect_scene_segments", return_value=([(0, 2), (2, 4)], [2])), \
                 mock.patch.object(ef, "run", side_effect=fake_run), \
                 mock.patch.object(
                     sys,
                     "argv",
                     [
                         "enhance_final.py",
                         "--root",
                         str(ws),
                         "--final",
                         str(vid),
                         "--out-dir",
                         str(out_dir),
                     ],
                 ):
                buf = io.StringIO()
                with mock.patch("sys.stdout", buf):
                    rc = ef.main()
                self.assertEqual(rc, 0)
                self.assertFalse((out_dir / "segments").exists(), "分段临时目录应被清理")
                self.assertFalse((out_dir / "frames_in").exists(), "frames_in 临时目录应被清理")
                self.assertTrue((out_dir / "final_enhanced48fps.mp4").is_file())

    def test_check_environment_root_and_pii_redaction(self) -> None:
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            rc = ce.main(["--root", str(ROOT), "--json"])
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertNotIn("user", data)
        # 检查 docs/ 不再被强校验
        dir_paths = [d["path"] for d in data["project"]["dirs"]]
        self.assertFalse(any(p.endswith("docs") for p in dir_paths))
        # 确保系统用户名未泄露到输出 JSON
        uname = os.environ.get("USERNAME", "").strip()
        if uname and len(uname) >= 2:
            self.assertNotIn(uname.lower(), buf.getvalue().lower())


if __name__ == "__main__":
    unittest.main()

# -*- coding: utf-8 -*-
"""阶段26：分镜语义保留回归测试（不启动 ComfyUI，不生成视频）。"""
from __future__ import annotations

import os
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

SCRIPTS_DIR = Path(
    os.environ.get("AI_VIDEO_FACTORY_SCRIPTS_DIR")
    or (Path(__file__).resolve().parent.parent / "scripts")
)
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import new_project as np

CASES = {
    "A": "渔夫清早离开港口，沿着湿滑的堤岸走向灯塔。海雾越来越厚。他在灯塔门口停下，听见远处的钟声。",
    "B": "少年推开木门，走进雨后的庭院。院中积水映着月光。他抬头看见屋檐下的旧灯。",
    "C": "夜里的风声停了。",
    "D": "旅人停在溪边，俯身捧起清水。",
}


def build(text: str) -> list[dict]:
    units = np._select_segments(np._split_units(text), 4)
    project = np._build_project("probe", "probe", units)
    return project["shots"]


def joined(shots: list[dict]) -> str:
    return "".join(shot["narration"] for shot in shots)


def check(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def main() -> int:
    results: list[str] = []

    shots_a = build(CASES["A"])
    check(len(shots_a) >= 2, "A 应至少拆成 2 个镜头")
    check(joined(shots_a) == CASES["A"], "A 旁白拼接必须与原文逐字一致")
    a_prompts = [shot["prompt"] for shot in shots_a]
    check(any("walks along a slippery embankment toward a lighthouse" in p for p in a_prompts), "A 丢失堤岸→灯塔路线")
    check(any("stops and listens" in p and "lighthouse entrance" in p for p in a_prompts), "A 丢失门前停下/听见钟声")
    check(not any("a lighthouse, a lighthouse" in p for p in a_prompts), "A 出现重复灯塔")
    check(not any("The character" in p for p in a_prompts), "A 主体不应退化为 the character")
    results.append("A: 堤岸路线、灯塔门口、听见钟声、主体保持")

    shots_b = build(CASES["B"])
    check(len(shots_b) >= 2, "B 应至少拆成 2 个镜头")
    check(joined(shots_b) == CASES["B"], "B 旁白拼接必须与原文逐字一致")
    b_prompts = [shot["prompt"] for shot in shots_b]
    check(any("wooden door" in p and "courtyard" in p for p in b_prompts), "B 丢失木门/庭院")
    check(any("puddle" in p and "moonlight" in p for p in b_prompts), "B 丢失积水映月光")
    check(any("under the eaves" in p and "old lamp" in p for p in b_prompts), "B 丢失屋檐下/旧灯")
    results.append("B: 木门、雨后庭院、积水、屋檐旧灯")

    shots_c = build(CASES["C"])
    check(len(shots_c) == 1, "C 空镜应保持单镜头")
    check(joined(shots_c) == CASES["C"], "C 旁白拼接必须与原文逐字一致")
    check("at night" in shots_c[0]["prompt"], "C 丢失夜晚")
    check("wind" in shots_c[0]["prompt"], "C 丢失风声")
    check("The character" not in shots_c[0]["prompt"], "C 空镜不应虚构主体")
    results.append("C: 夜景空镜、风、未虚构主体")

    shots_d = build(CASES["D"])
    check(len(shots_d) == 1, "D 应保持单镜头")
    check(joined(shots_d) == CASES["D"], "D 旁白拼接必须与原文逐字一致")
    prompt_d = shots_d[0]["prompt"]
    check("stops" in prompt_d and "crouches" in prompt_d, "D 丢失停下/俯身")
    check("cups water" in prompt_d and "both hands" in prompt_d, "D 丢失捧水/双手")
    check("stream" in prompt_d, "D 丢失溪边")
    results.append("D: 停下、俯身、捧水、双手、溪边")

    print("阶段26 分镜语义测试: PASS (4/4)")
    for line in results:
        print(" -", line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
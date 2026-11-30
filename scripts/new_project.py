#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Create a new AI video factory project from a Chinese story script.

This helper is deliberately narrow and standard-library only:

  * it reads a UTF-8 script (``--script-file`` or ``--text``);
  * it saves the original text as ``script.md``;
  * it creates a schema-compatible ``project.json``;
  * it runs ONLY ``video_factory.py validate`` on the new project.

It never calls doctor/run/resume, never starts ComfyUI/SAPI/FFmpeg, never
downloads anything, and never overwrites an existing project.

Shot splitting and prompt generation are rule-based.  The generator preserves
the decoded source text exactly in the concatenated ``narration`` fields and
uses a small Chinese visual lexicon plus conservative English phrasing.  It is
NOT an LLM, does not translate freely, and does not claim semantic
understanding or production-quality storyboarding.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import math
import os
import re
import subprocess
import sys
import uuid
from pathlib import Path

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import vf_ssot as ssot

EXIT_USAGE = 2
EXIT_IO = 1
EXIT_VALIDATION = 3


class CreateError(Exception):
    def __init__(self, message: str, exit_code: int = EXIT_USAGE) -> None:
        super().__init__(message)
        self.exit_code = exit_code


def get_project_root(cli_root: str | None = None) -> Path:
    """动态解析项目根目录优先级：
    1. CLI 参数显式传入的 --root
    2. 环境变量 AI_VIDEO_FACTORY_ROOT
    3. 当前脚本所在目录的父目录 (Path(__file__).resolve().parent.parent)
    """
    if cli_root:
        p = Path(cli_root).expanduser().resolve()
        if not p.is_dir():
            raise CreateError(f"Specified --root does not exist: {cli_root}", EXIT_IO)
        return p
    env_val = os.environ.get("AI_VIDEO_FACTORY_ROOT")
    if env_val and env_val.strip():
        p = Path(env_val.strip()).expanduser().resolve()
        if not p.is_dir():
            raise CreateError(f"AI_VIDEO_FACTORY_ROOT directory does not exist: {env_val}", EXIT_IO)
        return p
    return Path(__file__).resolve().parent.parent


def setup_paths(cli_root: str | None = None) -> Path:
    global ROOT, PROJECTS, TEMP, VIDEO_FACTORY, EMBEDDED_PYTHON
    ROOT = get_project_root(cli_root)
    PROJECTS = ROOT / "projects"
    TEMP = ROOT / "temp"
    VIDEO_FACTORY = ROOT / "scripts" / "video_factory.py"
    EMBEDDED_PYTHON = ROOT / "tools" / "ComfyUI_windows_portable" / "python_embeded" / "python.exe"
    return ROOT


ROOT = setup_paths()
PROJECTS = ROOT / "projects"
TEMP = ROOT / "temp"
VIDEO_FACTORY = ROOT / "scripts" / "video_factory.py"
EMBEDDED_PYTHON = (
    ROOT / "tools" / "ComfyUI_windows_portable" / "python_embeded" / "python.exe"
)

ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
MAX_SCRIPT_BYTES = 64 * 1024
MAX_TEXT_CHARS = 8000
MAX_TITLE_CHARS = 120
DEFAULT_MAX_SHOTS = ssot.DEFAULT_MAX_SHOTS
MIN_SHOTS = ssot.MIN_SHOTS
MAX_SHOTS = ssot.MAX_SHOTS

# Span limits are measured on the stripped text, but the stored spans always
# cover the original decoded text exactly.
MAX_UNIT_CHARS = 60
MAX_SHOT_CHARS = 22
MIN_SHOT_CHARS = 6
BOUNDARY_THRESHOLD = 2

NEGATIVE_PROMPT = ssot.NEGATIVE_PROMPT


def resolve_default_font() -> str:
    for candidate in ssot.OPENSOURCE_STATIC_FONT_CANDIDATES:
        if candidate.is_file():
            return str(candidate)
    for fallback in ssot.FALLBACK_SYSTEM_FONT_CANDIDATES:
        if fallback.is_file():
            return str(fallback)
    return str(ssot.OPENSOURCE_STATIC_FONT_CANDIDATES[0])


DEFAULT_FONT = resolve_default_font()
DEFAULT_VOICE = ssot.DEFAULT_VOICE

# ---------------------------------------------------------------------------
# Small bilingual visual lexicon.  Keys are matched longest-first so that
# "雾林" wins over "雾" and "走过" wins over "走".

LOCATION_MAP = {
    "灯塔门口": ("the lighthouse entrance", "at"),
    "灯塔前": ("the lighthouse", "in front of"),
    "灯塔下": ("the lighthouse", "at the foot of"),
    "屋檐下": ("the eaves", "under"),
    "屋檐": ("the eaves", "under"),
    "庭院": ("a courtyard", "in"),
    "雾林": ("a misty forest", "in"),
    "森林": ("a forest", "in"),
    "溪边": ("a stream", "by"),
    "溪流": ("a stream", "by"),
    "溪": ("a stream", "by"),
    "水边": ("the water's edge", "at"),
    "河畔": ("a riverbank", "on"),
    "树林": ("the woods", "in"),
    "松林": ("a pine forest", "through"),
    "山顶": ("a mountain summit", "on"),
    "山径": ("a winding mountain trail", "up"),
    "山路": ("a mountain path", "on"),
    "山": ("a mountain", "on"),
    "河边": ("a riverbank", "on"),
    "河": ("a river", "by"),
    "海岸公路": ("a coastal road", "on"),
    "海岸": ("the coast", "along"),
    "海边": ("the seaside", "by"),
    "海": ("the sea", "by"),
    "街道": ("a quiet street", "on"),
    "街": ("a street", "on"),
    "集市": ("a busy market", "in"),
    "市场": ("a market", "in"),
    "房间": ("a dim room", "in"),
    "木屋": ("a wooden cabin", "in"),
    "屋": ("a house", "in"),
    "村庄": ("a village", "in"),
    "城市": ("a city", "in"),
    "石拱桥": ("a stone arch bridge", "across"),
    "桥": ("a bridge", "on"),
    "洞穴": ("a cave", "in"),
    "雪原": ("a snowfield", "on"),
    "海湾": ("a sunlit bay", "across"),
    "港湾": ("the harbor", "in"),
    "海港": ("a harbor", "in"),
    "港口": ("a harbor", "in"),
    "码头": ("a pier", "on"),
    "露台": ("the lighthouse terrace", "on"),
    "站台": ("a train platform", "on"),
    "小巷": ("a quiet alley", "in"),
    "巷子": ("a quiet alley", "in"),
    "书店": ("a small bookshop", "in"),
    "茶馆": ("a teahouse", "in"),
    "路边": ("the roadside", "by"),
    "窗边": ("a window", "by"),
}

INDOOR_LOCATIONS = {"a dim room", "a wooden cabin", "a house", "a cave", "a small bookshop", "a teahouse"}
COASTAL_LOCATIONS = {"the seaside", "the sea", "the coast", "a harbor", "the harbor", "a pier", "a sunlit bay", "the lighthouse entrance", "the lighthouse", "the lighthouse terrace"}

PATH_MAP = {
    "堤岸": ("an embankment", "along"),
    "防波堤": ("a stone breakwater", "along"),
    "石阶": ("stone steps", "up"),
    "小路": ("a narrow path", "on"),
    "小径": ("a narrow trail", "on"),
    "道路": ("a road", "on"),
}

ROUTE_RE = re.compile(
    r"沿着(?P<path>[^，。；、,!?;\r\n]{1,20}?)走向(?P<dest>[^，。；、,!?;\r\n]{1,20})"
)

TIME_MAP = {
    "第二天": "the next day",
    "次日": "the next day",
    "清晨": "at dawn",
    "黎明": "at dawn",
    "鱼肚白": "at dawn",
    "晨曦": "at dawn",
    "朝阳": "at sunrise",
    "早晨": "in the morning",
    "正午": "at noon",
    "午后": "in the afternoon",
    "夕阳": "at dusk",
    "黄昏": "at dusk",
    "傍晚": "at dusk",
    "暮色": "at dusk",
    "深夜": "late at night",
    "午夜": "at midnight",
    "夜色": "at night",
    "夜空": "at night",
    "入夜": "at night",
    "夜晚": "at night",
    "夜里": "at night",
    "白天": "in daylight",
}

WEATHER_MAP = {
    "大雨": "in heavy rain",
    "暴雨": "in a rainstorm",
    "小雨": "in light rain",
    "细雨": "in light rain",
    "雨": "in the rain",
    "大雪": "in heavy snow",
    "雪": "in the snow",
    "海雾": "in thick sea mist",
    "浓雾": "in thick fog",
    "雾": "in mist",
    "海风": "in the sea breeze",
    "晚风": "in the evening breeze",
    "风": "in the wind",
    "晴天": "under clear skies",
    "阴天": "under an overcast sky",
    "雨后": "after the rain",
}

SUBJECT_MAP = {
    "旅人": "a lone traveler",
    "行人": "a passerby",
    "少女": "a young woman",
    "女孩": "a young woman",
    "少年": "a young man",
    "男孩": "a boy",
    "女人": "a woman",
    "男人": "a man",
    "老妇": "an elderly woman",
    "老人": "an elderly man",
    "孩子": "a child",
    "母亲": "a mother",
    "父亲": "a father",
    "猎人": "a hunter",
    "骑士": "a knight",
    "机器人": "a robot",
    "渔夫": "a fisherman",
    "渔民": "a fisherman",
    "渔船": "a fishing boat",
}

PRONOUN_MAP = {
    "他们": "the group",
    "她们": "the group",
    "他": "the character",
    "她": "the character",
    "它": "the character",
}

OBJECT_MAP = {
    "灯笼": "a lantern",
    "炉火": "a fireplace",
    "灯火": "a distant light",
    "灯": "a lamp",
    "火": "a fire",
    "门": "a door",
    "窗": "a window",
    "雨衣": "a raincoat",
    "斗篷": "a cloak",
    "伞": "an umbrella",
    "剑": "a sword",
    "孩子": "a child",
    "书": "a book",
    "信": "a letter",
    "船": "a boat",
    "猫": "a cat",
    "狗": "a dog",
    "鸟": "a bird",
    "马": "a horse",
    "树枝": "branches",
    "树": "trees",
    "叶": "leaves",
    "花": "flowers",
    "水": "water",
    "石头": "stones",
    "树叶": "leaves",
    "露水": "dew",
    "露珠": "dew",
    "雨滴": "raindrops",
    "木门": "a wooden door",
    "蜡烛": "a candle",
    "墙壁": "the wall",
    "旧灯": "an old lamp",
    "积水": "a puddle",
    "桌": "a table",
    "桌上": "on a table",
    "渔船": "a fishing boat",
    "木船": "a wooden boat",
    "手提灯": "a warm handheld lantern",
    "油灯": "an oil lantern",
    "海图": "an old sea chart",
    "橘猫": "an orange cat",
    "海鸥": "seagulls",
    "弯月": "a bright crescent moon",
    "新月": "a crescent moon",
    "明月": "a bright moon",
    "月亮": "the moon",
    "松林": "tall pine trees",
    "灯塔": "a lighthouse",
    "帆布包": "a canvas backpack",
    "双肩包": "a backpack",
    "背包": "a backpack",
    "风衣": "a trench coat",
    "外套": "a jacket",
    "围巾": "a scarf",
    "路灯": "a streetlamp",
}

LIGHT_SOURCE_MAP = {
    "红色灯光": "red light",
    "金色阳光": "golden sunlight",
    "温暖阳光": "warm sunlight",
    "暖黄色": "warm amber glow",
    "阳光": "sunlight",
    "灯光": "light",
    "烛光": "candlelight",
    "蜡烛": "candlelight",
    "月光": "moonlight",
    "旧灯": "lamp light",
    "路灯": "streetlamp glow",
}

LIGHT_COLOR_MAP = {
    "金色": "golden",
    "红色": "red",
    "白色": "white",
    "蓝色": "blue",
    "橙色": "orange",
    "绿色": "green",
}

LIGHT_QUALITY_MAP = {
    "温暖": "warm",
    "明亮": "bright",
    "耀眼": "bright",
    "柔和": "soft",
}

ANIMAL_KEYS = {"猫", "狗", "鸟", "马"}
LIGHT_KEYS = {"灯笼", "灯", "火", "炉火", "旧灯", "蜡烛", "烛光", "灯光", "阳光", "路灯"}

APPEARANCE_MAP = {
    "帆布包": "carrying a weathered canvas backpack",
    "双肩包": "carrying a backpack",
    "背包": "carrying a backpack",
    "雨衣": "in a raincoat",
    "斗篷": "in a cloak",
    "风衣": "in a trench coat",
    "外套": "in a dark jacket",
    "围巾": "wearing a scarf",
    "伞": "holding an umbrella",
    "灯笼": "holding a lantern",
    "剑": "carrying a sword",
    "书": "holding a book",
    "信": "holding a letter",
}

ACTION_MAP = {
    "走过": "walks",
    "走进": "walks into",
    "走出": "steps out of",
    "走向": "walks toward",
    "走近": "approaches",
    "穿过": "crosses",
    "奔跑": "runs",
    "推门": "pushes open the door",
    "推开": "pushes open",
    "敲门": "knocks on the door",
    "回头": "looks back",
    "转身": "turns around",
    "抬头": "looks up",
    "低头": "looks down",
    "看见": "notices",
    "发现": "discovers",
    "听见": "listens",
    "坐下": "sits down",
    "站起": "stands up",
    "拿起": "picks up",
    "抱着": "holds",
    "放下": "sets down",
    "打开": "opens",
    "关上": "closes",
    "点亮": "lights",
    "吹灭": "blows out",
    "跟随": "follows",
    "追赶": "chases",
    "等待": "waits",
    "停下": "stops",
    "停在": "stops",
    "停步": "stops",
    "驻足": "pauses",
    "迈步": "steps forward",
    "调整肩带": "adjusts backpack straps",
    "调整": "adjusts backpack straps",
    "收紧": "tightens backpack straps",
    "翻看": "studies",
    "挥手": "waves warmly",
    "蹲下": "crouches gently",
    "轻抚": "gently pets",
    "点头": "nods",
    "叹息": "exhales softly",
    "环顾": "looks around",
    "张望": "looks around",
    "俯身": "crouches",
    "捧起": "cups",
    "继续前行": "continues forward",
    "消失在": "fades into the distance",
    "消失": "fades away",
    "凝视": "gazes",
    "凝望": "gazes out",
    "眺望": "gazes into the distance",
    "微笑": "smiles",
    "哭": "cries",
    "喊": "calls out",
    "跑": "runs",
    "走": "walks",
    "坐": "sits",
    "站": "stands",
    "望向": "looks toward",
    "看向": "looks toward",
    "望": "looks out",
    "来到": "arrives",
    "寻找": "searches",
    "照亮": "illuminates",
    "发出": "emits",
    "挂在": "hangs",
    "挂着": "hangs",
    "透过": "shines through",
    "透出": "shines through",
    "前行": "moves forward",
}

STOP_ACTIONS = {"停下", "停在", "停步", "驻足"}
GAZE_TARGET_ACTIONS = {"望向", "看向", "望", "眺望", "凝望", "凝视", "看见", "发现"}

SHOT_MAP = {
    "特写": "close-up",
    "近景": "medium close-up",
    "中景": "medium shot",
    "全景": "wide shot",
    "远景": "wide shot",
    "远处": "wide shot",
    "背影": "over-the-shoulder shot",
    "侧脸": "profile close-up",
    "手": "close-up on the hands",
    "眼睛": "close-up on the eyes",
    "脸": "close-up on the face",
    "缓慢推进": "slow push-in",
    "跟拍": "tracking shot",
    "俯拍": "high-angle shot",
    "仰拍": "low-angle shot",
}

TRANSITIONS = (
    "第二天",
    "次日",
    "与此同时",
    "片刻后",
    "不久后",
    "随后",
    "后来",
)

MOTION_ACTIONS = {
    "走过",
    "走进",
    "走出",
    "穿过",
    "奔跑",
    "跑",
    "走",
    "跟随",
    "追赶",
}
EMOTION_ACTIONS = {"回头", "转身", "抬头", "低头", "凝视", "望", "看见", "发现"}


class CreateError(Exception):
    def __init__(self, message: str, exit_code: int = EXIT_USAGE) -> None:
        super().__init__(message)
        self.exit_code = exit_code


def _same_path(a: Path, b: Path) -> bool:
    return os.path.normcase(os.path.abspath(str(a))) == os.path.normcase(
        os.path.abspath(str(b))
    )


def _checked_fixed_dir(path: Path, label: str) -> Path:
    """Return a resolved fixed directory, ensuring it exists and is safely contained within ROOT."""
    # 必须先执行规范化边界校验与根目录存在性校验，杜绝在校验前意外创建无效根目录或越界目录
    if not ROOT.is_dir():
        raise CreateError(f"ROOT directory does not exist: {ROOT}", EXIT_IO)
    root_resolved = ROOT.resolve()
    resolved_candidate = path.resolve()
    norm_resolved = os.path.normcase(str(resolved_candidate))
    norm_root = os.path.normcase(str(root_resolved))
    if not (norm_resolved == norm_root or norm_resolved.startswith(norm_root + os.sep)):
        raise CreateError(
            f"{label} escapes ROOT directory boundary: {path} -> {resolved_candidate}",
            EXIT_IO,
        )

    try:
        if not path.exists():
            path.mkdir(parents=True, exist_ok=True)
        resolved = path.resolve(strict=True)
    except OSError as exc:
        raise CreateError(f"{label} is not accessible: {path} ({exc})", EXIT_IO) from exc
    if not resolved.is_dir():
        raise CreateError(f"{label} is not a directory: {path}", EXIT_IO)
    return resolved


WINDOWS_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)


def _validate_id(project_id: str) -> str:
    if not ID_RE.fullmatch(project_id):
        raise CreateError(
            "invalid --id: use only ASCII letters, digits, underscore or hyphen, 1-64 chars"
        )
    if project_id.strip().split(".", 1)[0].upper() in WINDOWS_RESERVED_NAMES:
        raise CreateError(
            f"invalid --id: cannot use Windows reserved device name {project_id!r}"
        )
    return project_id


def _read_source(args: argparse.Namespace) -> tuple[bytes, str]:
    """Return (bytes to save as script.md, decoded text)."""
    if args.text is not None:
        if len(args.text) > MAX_TEXT_CHARS:
            raise CreateError(
                f"--text is too long ({len(args.text)} chars); limit is {MAX_TEXT_CHARS}"
            )
        text = args.text
        raw = text.encode("utf-8")
    else:
        source = Path(args.script_file)
        if not source.is_file():
            raise CreateError(f"--script-file is not a regular file: {source}")
        try:
            size = source.stat().st_size
        except OSError as exc:
            raise CreateError(f"cannot stat --script-file: {source} ({exc})", EXIT_IO) from exc
        if size > MAX_SCRIPT_BYTES:
            raise CreateError(
                f"--script-file is too large ({size} bytes); limit is {MAX_SCRIPT_BYTES}"
            )
        try:
            raw = source.read_bytes()
        except OSError as exc:
            raise CreateError(f"cannot read --script-file: {source} ({exc})", EXIT_IO) from exc
        try:
            # utf-8-sig drops a leading BOM from the decoded text; the original
            # bytes are still written unchanged to script.md.
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise CreateError(f"--script-file is not valid UTF-8: {source} ({exc})") from exc

    if not text.strip():
        raise CreateError("script text is empty")

    # Keep the original bytes for script.md (a BOM, if supplied, is preserved).
    return raw, text


def _meaningful(unit: str) -> bool:
    for ch in unit:
        if ch.isalnum() or "\u4e00" <= ch <= "\u9fff":
            return True
    return False


def _extract_keys(text: str, mapping: dict) -> list[str]:
    """Find dictionary keys in text, longest-first, without overlap."""
    keys = sorted(mapping, key=len, reverse=True)
    found: list[str] = []
    index = 0
    while index < len(text):
        matched = None
        for key in keys:
            if text.startswith(key, index):
                matched = key
                break
        if matched is None:
            index += 1
            continue
        found.append(matched)
        index += len(matched)
    return list(dict.fromkeys(found))


def _choose_light_source(sources: list[str]) -> str:
    """Prefer a visible light over a container such as a lighthouse."""
    for key in (
        "红色灯光",
        "金色阳光",
        "温暖阳光",
        "灯光",
        "烛光",
        "蜡烛",
        "阳光",
        "月光",
        "旧灯",
        "灯塔",
    ):
        if key in sources:
            return LIGHT_SOURCE_MAP[key]
    return ""


def _route_path(raw_path: str) -> str:
    if "堤岸" in raw_path:
        return "a slippery embankment" if any(mark in raw_path for mark in ("湿", "滑")) else "an embankment"
    for key in sorted(PATH_MAP, key=len, reverse=True):
        if key in raw_path:
            return PATH_MAP[key][0]
    return ""


def _route_dest(raw_dest: str) -> str:
    if "灯塔" in raw_dest:
        return "a lighthouse"
    for key in sorted(LOCATION_MAP, key=len, reverse=True):
        if key in raw_dest:
            return LOCATION_MAP[key][0]
    return ""


def _extract_route(clean: str) -> dict | None:
    match = ROUTE_RE.search(clean)
    if not match:
        return None
    path = _route_path(match.group("path"))
    dest = _route_dest(match.group("dest"))
    if path and dest:
        return {"path": path, "dest": dest}
    return None


def _features(clean: str) -> dict:
    subjects = _extract_keys(clean, SUBJECT_MAP)
    pronouns = _extract_keys(clean, PRONOUN_MAP)
    objects = _extract_keys(clean, OBJECT_MAP)
    actions = _extract_keys(clean, ACTION_MAP)
    # 避免“海图/海鸥/海风/海雾/海浪/海面/云海/雾海/花海/人海/星海/灯海”被位置词“海”误匹配导致室内或空中镜头站进海里
    loc_text = re.sub(
        r"云海|雾海|花海|人海|星海|灯海|海图|海鸥|海风|海雾|海浪|海面|风声|浪声",
        lambda m: " " * len(m.group(0)),
        clean,
    )
    locations = _extract_keys(loc_text, LOCATION_MAP)
    paths = _extract_keys(clean, PATH_MAP)
    times = _extract_keys(clean, TIME_MAP)
    weathers = _extract_keys(clean, WEATHER_MAP)
    shots = _extract_keys(clean, SHOT_MAP)
    light_sources = _extract_keys(clean, LIGHT_SOURCE_MAP)
    light_colors = _extract_keys(clean, LIGHT_COLOR_MAP)
    light_qualities = _extract_keys(clean, LIGHT_QUALITY_MAP)
    appearance = ""
    for key in objects:
        if key in APPEARANCE_MAP:
            appearance = APPEARANCE_MAP[key]
            break
    animal = next((key for key in objects if key in ANIMAL_KEYS), "")
    first_action = min(
        (clean.find(action) for action in actions if clean.find(action) >= 0),
        default=len(clean),
    )
    subject_preverbal = bool(
        subjects
        and min(clean.find(subject) for subject in subjects if clean.find(subject) >= 0)
        < first_action
    )
    # "雾林" / "海雾" 自身已含雾气或风雾描述，避免与“雾”“风”重复叠加
    if "雾" in weathers and any("雾" in location or location == "海雾" for location in [*locations, *weathers]):
        weathers = [weather for weather in weathers if weather != "雾"]
    if "风" in weathers and any(w in ("海风", "晚风") for w in weathers):
        weathers = [weather for weather in weathers if weather != "风"]
    return {
        "subjects": subjects,
        "pronouns": pronouns,
        "objects": objects,
        "actions": actions,
        "locations": locations,
        "paths": paths,
        "times": times,
        "weathers": weathers,
        "shots": shots,
        "appearance": appearance,
        "animal": animal,
        "has_light": any(key in LIGHT_KEYS for key in objects),
        "subject_preverbal": subject_preverbal,
        "light_source": _choose_light_source(light_sources),
        "light_color": LIGHT_COLOR_MAP[light_colors[0]] if light_colors else "",
        "light_quality": (
            LIGHT_QUALITY_MAP[light_qualities[0]] if light_qualities else ""
        ),
        "distant": "远处" in clean,
        "wall": "墙壁" in objects,
        "path_wet": any(marker in clean for marker in ("潮湿", "湿")),
        "route": _extract_route(clean),
        "leaves": "离开" in clean,
    }


def _make_segment(raw: str, start: int, end: int) -> dict:
    clean = raw.strip()
    return {
        "raw": raw,
        "start": start,
        "end": end,
        "clean": clean,
        "features": _features(clean),
    }


def _append_raw(segment: dict, raw: str, end: int) -> None:
    segment["raw"] += raw
    segment["end"] = end
    segment["clean"] = segment["raw"].strip()
    segment["features"] = _features(segment["clean"])


def _merge_at(units: list[dict], index: int) -> None:
    left = units[index]
    right = units[index + 1]
    raw = left["raw"] + right["raw"]
    units[index : index + 2] = [_make_segment(raw, left["start"], right["end"])]


def _ends_with_transition(text: str) -> bool:
    tail = text.rstrip()
    punctuation = "，,。！？；!?;"
    for marker in TRANSITIONS:
        candidate = tail
        if candidate.endswith(marker):
            return True
        for symbol in punctuation:
            if candidate.endswith(marker + symbol):
                return True
    return False


def _split_once(segment: dict, max_chars: int) -> list[dict] | None:
    """Split one span into two exact spans at a nearby punctuation boundary."""
    raw = segment["raw"]
    if len(segment["clean"]) <= max_chars:
        return None

    candidates: list[int] = []
    for match in re.finditer(r"[，、,。！？；!?;\r\n]", raw):
        point = match.end()
        left = raw[:point].strip()
        right = raw[point:].strip()
        if (
            len(left) >= MIN_SHOT_CHARS
            and len(right) >= MIN_SHOT_CHARS
            and _meaningful(left)
            and _meaningful(right)
            and not _ends_with_transition(left)
        ):
            candidates.append(point)

    if candidates:
        point = min(candidates, key=lambda value: abs(value - max_chars))
    else:
        point = max_chars
        while point < len(raw) and (
            not raw[:point].strip() or not raw[point:].strip()
        ):
            point += 1

    if point <= 0 or point >= len(raw):
        return None
    left_raw = raw[:point]
    right_raw = raw[point:]
    if not _meaningful(left_raw.strip()) or not _meaningful(right_raw.strip()):
        return None
    left = _make_segment(left_raw, segment["start"], segment["start"] + len(left_raw))
    right = _make_segment(
        right_raw, segment["start"] + len(left_raw), segment["end"]
    )
    return [left, right]


def _split_long_units(units: list[dict]) -> list[dict]:
    result: list[dict] = []
    queue = list(units)
    while queue:
        segment = queue.pop(0)
        if len(segment["clean"]) <= MAX_UNIT_CHARS:
            result.append(segment)
            continue
        pair = _split_once(segment, MAX_UNIT_CHARS)
        if pair is None:
            result.append(segment)
            continue
        queue[0:0] = pair
    return result


def _prepare_story_for_shots(text: str) -> str:
    """清理 Markdown 标题/分隔线/HTML 注释等非正文结构，同时对纯故事散文保持原样。"""
    cleaned = text.lstrip("\ufeff")
    # 剥离开头 YAML frontmatter
    cleaned = re.sub(r"\A---\r?\n.*?\r?\n---\r?\n?", "", cleaned, flags=re.DOTALL)
    # 剥离 HTML 注释
    cleaned = re.sub(r"<!--.*?-->", "", cleaned, flags=re.DOTALL)

    kept_lines: list[str] = []
    for line in cleaned.splitlines(keepends=True):
        stripped = line.strip()
        # 过滤 ATX Markdown 标题 (# 标题)、水平分隔线 (--- / ***)
        if re.match(r"^#{1,6}\s+.+$", stripped) or re.match(r"^[-*_]{3,}$", stripped):
            continue
        # 去除行首引用符与常见粗体标记，保留正文标点
        if stripped.startswith(">"):
            line = re.sub(r"^(\s*)>\s?", r"\1", line)
        if "**" in line or "__" in line:
            line = line.replace("**", "").replace("__", "")
        kept_lines.append(line)

    result = "".join(kept_lines).strip("\r\n")
    return result


def _split_units(text: str) -> list[dict]:
    """Partition decoded text into exact spans; no character is discarded."""
    if not _meaningful(text):
        raise CreateError("script text contains no usable sentence or clause")

    boundaries: set[int] = set()
    # 允许中文/英文闭合引号紧随句末标点，防止下个镜头出现孤立后引号
    for match in re.finditer(r'[。！？；!?;][”’"\'」』）】]*', text):
        boundaries.add(match.end())
    for match in re.finditer(r"[\r\n]", text):
        boundaries.add(match.end())

    pieces: list[str] = []
    start = 0
    for end in sorted(point for point in boundaries if 0 < point < len(text)):
        pieces.append(text[start:end])
        start = end
    pieces.append(text[start:])

    segments: list[dict] = []
    pending = ""
    position = 0
    for raw in pieces:
        end = position + len(raw)
        if raw:
            clean = raw.strip()
            if not _meaningful(clean):
                if segments:
                    _append_raw(segments[-1], raw, end)
                else:
                    pending += raw
            else:
                if pending:
                    raw = pending + raw
                    pending = ""
                segments.append(_make_segment(raw, end - len(raw), end))
        position = end

    if pending:
        if segments:
            _append_raw(segments[-1], pending, len(text))
        else:
            raise CreateError("script text contains no usable sentence or clause")
    if not segments:
        raise CreateError("script text contains no usable sentence or clause")
    return _split_long_units(segments)


def _different(left: list[str], right: list[str]) -> bool:
    return bool(left and right and set(left).isdisjoint(set(right)))


def _boundary_score(previous: dict, current: dict) -> int:
    left = previous["features"]
    right = current["features"]
    score = 0

    transition = any(current["clean"].startswith(marker) for marker in TRANSITIONS)
    if transition:
        score += 3
    if _different(left["locations"], right["locations"]):
        score += 2
    if _different(left["times"], right["times"]):
        score += 2
    if _different(left["subjects"], right["subjects"]):
        # A new subject inside the same place and time is usually a new camera
        # subject, not a new scene; keep the established environment.
        score += 1

    same_location = not left["locations"] or not right["locations"] or bool(
        set(left["locations"]).intersection(right["locations"])
    )
    same_time = not left["times"] or not right["times"] or bool(
        set(left["times"]).intersection(right["times"])
    )
    same_subject = not left["subjects"] or not right["subjects"] or bool(
        set(left["subjects"]).intersection(right["subjects"])
    )
    same_weather = not left["weathers"] or not right["weathers"] or bool(
        set(left["weathers"]).intersection(right["weathers"])
    )
    # An explicit time/scene transition must start a new scene even when the
    # extractor sees no location or time difference.
    if same_location and same_time and same_subject and same_weather and not transition:
        score -= 2

    if len(previous["clean"]) + len(current["clean"]) < 12:
        score -= 1
    if "\n\n" in previous["raw"] or "\r\n\r\n" in previous["raw"]:
        # 显式空行分段代表作者意图独立分镜，抵消同环境 -2 罚分并达到 BOUNDARY_THRESHOLD
        score += 4
    return score


def _select_segments(units: list[dict], max_shots: int) -> list[dict]:
    units = list(units)
    if len(units) <= 1:
        return units

    # Respect the hard maximum first; merge the least scene-changing gap.
    while len(units) > max_shots:
        scores = [
            _boundary_score(units[i], units[i + 1]) for i in range(len(units) - 1)
        ]
        _merge_at(units, min(range(len(scores)), key=scores.__getitem__))

    # Merge low-information boundaries; never force a split to fill max_shots.
    while len(units) > 1:
        scores = [
            _boundary_score(units[i], units[i + 1]) for i in range(len(units) - 1)
        ]
        lowest = min(range(len(scores)), key=scores.__getitem__)
        if scores[lowest] >= BOUNDARY_THRESHOLD:
            break
        _merge_at(units, lowest)

    # Long stories need readable shot lengths even when the scene is continuous.
    while len(units) < max_shots:
        longest = max(
            (i for i, unit in enumerate(units) if len(unit["clean"]) > MAX_SHOT_CHARS),
            key=lambda i: len(units[i]["clean"]),
            default=None,
        )
        if longest is None:
            break
        pair = _split_once(units[longest], MAX_SHOT_CHARS)
        if pair is None:
            break
        units[longest : longest + 1] = pair

    # Do not leave a one-word fragment as its own shot.
    while len(units) > 1:
        candidates = [
            i
            for i in range(len(units) - 1)
            if len(units[i]["clean"]) < MIN_SHOT_CHARS
            or len(units[i + 1]["clean"]) < MIN_SHOT_CHARS
        ]
        if not candidates:
            break
        scores = [
            _boundary_score(units[i], units[i + 1]) for i in range(len(units) - 1)
        ]
        _merge_at(units, min(candidates, key=lambda i: scores[i]))
    return units


def _update_context(context: dict, features: dict) -> dict:
    updated = dict(context)
    if features["subjects"] and features["subject_preverbal"]:
        updated["subject"] = SUBJECT_MAP[features["subjects"][0]]
    elif features["animal"]:
        updated["subject"] = OBJECT_MAP[features["animal"]]
    elif features["pronouns"]:
        pronoun = PRONOUN_MAP[features["pronouns"][0]]
        if pronoun == "the group" or "subject" not in updated:
            updated["subject"] = pronoun
    elif features["actions"] and "subject" not in updated:
        updated["subject"] = "a solitary figure"

    if features["locations"]:
        location_keys = features["locations"]
        if len(location_keys) > 1 and set(features["actions"]).intersection(
            {"来到", "到达"}
        ):
            location_key = location_keys[-1]
        else:
            location_key = location_keys[0]
        updated["location"] = LOCATION_MAP[location_key]
        if not features["route"]:
            updated.pop("route", None)
            if not features["paths"]:
                updated.pop("path", None)
    if features["paths"]:
        updated["path"] = PATH_MAP[features["paths"][0]]
    if features["route"]:
        updated["route"] = features["route"]
    if features["path_wet"]:
        updated["path_wet"] = True
    if features["times"]:
        updated["time"] = TIME_MAP[features["times"][0]]
    if features["weathers"]:
        updated["weather"] = WEATHER_MAP[features["weathers"][0]]
    if features["light_source"]:
        updated["light_source"] = features["light_source"]
    if features["light_color"]:
        updated["light_color"] = features["light_color"]
    if features["light_quality"]:
        updated["light_quality"] = features["light_quality"]
    if features["wall"]:
        updated["wall"] = True
    if features["appearance"] and (features["subjects"] or features["pronouns"]):
        updated["appearance"] = features["appearance"]
    if features["has_light"]:
        updated["has_light"] = True
    return updated


def _subject_phrase(context: dict) -> tuple[str, bool]:
    subject = context.get("subject")
    if subject:
        phrase = subject
        appearance = context.get("appearance")
        if appearance:
            phrase = f"{phrase} {appearance}"
        return phrase, False
    if context.get("location"):
        return context["location"][0], True
    return "the scene", True


def _environment_phrase(context: dict, omit_location: bool) -> str:
    parts: list[str] = []
    if context.get("path") and not context.get("route"):
        path, preposition = context["path"]
        if context.get("path_wet"):
            if path.startswith("a "):
                path = "a wet " + path[2:]
            elif path.startswith("an "):
                path = "a wet " + path[3:]
            elif path.startswith("the "):
                path = "the wet " + path[4:]
            else:
                path = "wet " + path
        parts.append(f"{preposition} {path}")
    if (
        not omit_location
        and not context.get("route")
        and context.get("location")
    ):
        location, preposition = context["location"]
        parts.append(f"{preposition} {location}")
    if context.get("time"):
        parts.append(context["time"])
    if context.get("weather"):
        parts.append(context["weather"])
    return " ".join(parts)


def _choose_shot(features: dict, context: dict, index: int, scene_start: bool) -> str:
    if features["shots"]:
        return SHOT_MAP[features["shots"][0]]
    actions = set(features["actions"])
    if scene_start:
        return "wide establishing shot"
    if actions.intersection(MOTION_ACTIONS):
        return "tracking shot"
    if actions.intersection(EMOTION_ACTIONS):
        return "medium close-up"
    if index % 3 == 1:
        return "wide shot"
    if index % 3 == 2:
        return "medium close-up"
    return "medium shot"


def _lighting_phrase(context: dict) -> str:
    source = context.get("light_source", "")
    color = context.get("light_color", "")
    quality = context.get("light_quality", "")
    if source:
        if source == "candlelight":
            phrase = "warm candlelight"
            if context.get("wall"):
                phrase += " on the wall"
            return phrase
        if source == "lamp light":
            phrase = "warm lamp light"
            if context.get("wall"):
                phrase += " on the wall"
            return phrase
        parts: list[str] = []
        if quality and quality not in source:
            parts.append(quality)
        if color and color not in source:
            parts.append(color)
        parts.append(source)
        phrase = " ".join(parts)
        if context.get("wall") and "wall" not in phrase:
            phrase += " on the wall"
        return phrase

    weather = context.get("weather", "")
    time = context.get("time", "")
    has_light = bool(context.get("has_light"))
    if ("rain" in weather and "after" not in weather) or "storm" in weather:
        return "warm lantern glow in cool rain" if has_light else "cool diffused rainy light"
    if "snow" in weather:
        return "cold blue-white light"
    if "fog" in weather or "mist" in weather:
        return "soft diffused misty light"
    if "night" in time:
        return "warm lantern glow against deep shadows" if has_light else "soft moonlight and deep shadows"
    if "dawn" in time:
        return "soft dawn light"
    if "sunrise" in time:
        return "warm golden sunrise light"
    if "dusk" in time:
        return "warm golden dusk light"
    if "noon" in time:
        return "clear natural daylight"
    if has_light:
        return "warm lantern glow"
    return "soft natural light"


def _resolve_gaze_target(features: dict) -> tuple[str, str] | None:
    """Resolve visible direct object for gaze verbs so we never emit bare 'looks toward by the sea'."""
    for key in features["objects"]:
        if key == "灯塔":
            return key, ("a distant lighthouse" if features.get("distant") else "a lighthouse")
        if key in ("渔船", "船", "灯火", "灯笼", "旧灯", "路灯", "门", "木门", "窗"):
            return key, OBJECT_MAP[key]
    for loc_key in features["locations"]:
        if loc_key in ("海港", "港口", "灯塔前", "灯塔门口", "海边", "山", "山顶"):
            return "", LOCATION_MAP[loc_key][0]
    return None


def _action_phrase_with_consumed(features: dict) -> tuple[str, set[str]]:
    """Choose natural English action phrase and return any consumed object keys."""
    if not features["actions"]:
        return "", set()
    actions = features["actions"]
    route = features.get("route")
    if route:
        phrase = f"walks along {route['path']} toward {route['dest']}"
        if features.get("leaves") and "港口" in features["locations"]:
            phrase = f"leaves the harbor, {phrase}"
        return phrase, set()
    if "来到" in actions:
        return ACTION_MAP["来到"], set()
    if "到达" in actions:
        return ACTION_MAP["到达"], set()
    if any(s in actions for s in STOP_ACTIONS) and "听见" in actions:
        return "stops and listens", set()

    gaze_key = next((a for a in actions if a in ("望向", "看向", "望", "眺望", "凝望")), None)
    stop_prefix = "stops and " if any(s in actions for s in STOP_ACTIONS) else ""
    if gaze_key:
        target = _resolve_gaze_target(features)
        verb = ACTION_MAP[gaze_key]
        if target:
            consumed_key, target_phrase = target
            if verb in ("looks toward", "looks out"):
                phrase = f"{stop_prefix}looks toward {target_phrase}"
            else:
                phrase = f"{stop_prefix}{verb} at {target_phrase}"
            return phrase, ({consumed_key} if consumed_key else set())
        if verb == "looks toward":
            return f"{stop_prefix}looks out", set()
        return f"{stop_prefix}{verb}", set()

    if "俯身" in actions and "捧起" in actions:
        prefix = "stops, " if any(s in actions for s in STOP_ACTIONS) else ""
        return prefix + "crouches and cups water in both hands", set()
    if any(s in actions for s in STOP_ACTIONS) and "俯身" in actions:
        return "stops and crouches", set()
    if "消失在" in actions:
        return ("continues forward and fades into the distance" if "继续前行" in actions else "fades into the distance"), set()
    if "走向" in actions or "走近" in actions:
        walk_key = "走向" if "走向" in actions else "走近"
        target = _resolve_gaze_target(features)
        prefix = "adjusts backpack straps and " if any(a in actions for a in ("调整肩带", "调整", "收紧")) else ""
        if target:
            consumed_key, target_phrase = target
            return f"{prefix}{ACTION_MAP[walk_key]} {target_phrase}", ({consumed_key} if consumed_key else set())
        return f"{prefix}moves forward", set()
    key = actions[0]
    objects = features["objects"]
    if key in {"看见", "发现"}:
        return ("notices" if key == "看见" else "discovers"), set()
    if key == "推开":
        if any(obj.endswith("门") for obj in objects):
            door = OBJECT_MAP.get("木门") if "木门" in objects else "the door"
            return f"pushes open {door}", set()
        if "树枝" in objects or "叶" in objects or "树叶" in objects:
            return "pushes aside the branches", set()
        return "pushes forward", set()
    if key in {"点亮", "打开", "关上", "拿起", "翻看", "轻抚"}:
        target_objs = [o for o in objects if o not in {"桌上", "墙壁"}]
        if target_objs:
            verb = {"点亮": "lights", "打开": "opens", "关上": "closes", "拿起": "picks up", "翻看": "studies", "轻抚": "gently pets"}[key]
            return f"{verb} {OBJECT_MAP[target_objs[0]]}", {target_objs[0]}
    return ACTION_MAP[key], set()


def _action_phrase(features: dict) -> str:
    """Choose a short English action phrase without duplicating prepositions."""
    phrase, _ = _action_phrase_with_consumed(features)
    return phrase


def _object_phrase(features: dict, context: dict, consumed: set[str] | None = None) -> str:
    """Describe visible objects without repeating the subject, action target, or light source."""
    keys = list(features["objects"])
    skip = set(consumed or set())
    skip.update({
        "灯光",
        "红色灯光",
        "阳光",
        "金色阳光",
        "烛光",
        "月光",
        "灯",
        "桌上",
        "墙壁",
    })
    for app_key in APPEARANCE_MAP:
        if context.get("appearance") == APPEARANCE_MAP[app_key]:
            skip.add(app_key)
    subject = context.get("subject", "")
    if subject:
        for key in ("渔船", "灯塔", "船", "鸟", "猫", "狗", "马"):
            if OBJECT_MAP.get(key) == subject:
                skip.add(key)
    location = context.get("location")
    if location and location[0] == "a window":
        skip.add("窗")
    if "推开" in features["actions"]:
        skip.update({"木门", "门"})
    if features.get("route"):
        skip.add("灯塔")
    if "捧起" in features["actions"]:
        skip.add("水")
    if location:
        if "lighthouse" in location[0]:
            skip.add("灯塔")
        if "lighthouse entrance" in location[0]:
            skip.update({"门", "木门"})

    parts: list[str] = []
    leaf = next((key for key in ("树叶", "树枝", "叶") if key in keys), "")
    dew = next((key for key in ("露水", "露珠") if key in keys), "")
    if leaf and dew:
        if leaf == "树枝":
            parts.append("branches covered in dew")
        else:
            parts.append("leaves covered in dew")
        skip.update({leaf, dew})
    elif leaf:
        parts.append(OBJECT_MAP[leaf])
        skip.add(leaf)
    elif dew:
        parts.append(OBJECT_MAP[dew])
        skip.add(dew)

    if "蜡烛" in keys:
        candle = "a candle"
        if "桌上" in keys:
            candle += " on a table"
        parts.append(candle)
        skip.update({"蜡烛", "桌上"})

    if "旧灯" in keys:
        parts.append(OBJECT_MAP["旧灯"])
        skip.add("旧灯")

    if "灯塔" in keys and "lighthouse" not in subject and not (
        context.get("route")
        or (location and "lighthouse" in location[0])
    ):
        lighthouse = "a lighthouse"
        if features.get("distant"):
            lighthouse = "a distant lighthouse"
        parts.append(lighthouse)
        skip.add("灯塔")

    for key in keys:
        if key in skip:
            continue
        value = OBJECT_MAP.get(key)
        if not value or value in parts:
            continue
        parts.append(value)
    return ", ".join(parts)


def _aspect_label(resolution: list[int] | None) -> str:
    if not resolution or len(resolution) != 2 or resolution[0] <= 0 or resolution[1] <= 0:
        return "16:9"
    w, h = int(resolution[0]), int(resolution[1])
    if w == h:
        return "1:1"
    ratio = w / h
    for target, label in ((16 / 9, "16:9"), (9 / 16, "9:16"), (4 / 3, "4:3"), (3 / 4, "3:4")):
        if abs(ratio - target) <= 0.06:
            return label
    g = math.gcd(w, h)
    return f"{w // g}:{h // g}"


def _compose_prompt(
    context: dict,
    features: dict,
    index: int,
    scene_start: bool,
    shot: str,
    resolution: list[int] | None = None,
) -> str:
    subject, omit_location = _subject_phrase(context)
    action, consumed = _action_phrase_with_consumed(features)
    environment = _environment_phrase(context, omit_location)
    objects = _object_phrase(features, context, consumed)

    if action and environment:
        if action.endswith((" out of", " into")) and environment.startswith(("in ", "into ")):
            environment = environment.split(" ", 1)[1]
        elif action == "crosses" and environment.startswith("across "):
            action = "walks"

    phrase = subject
    if action:
        phrase = f"{phrase} {action}"
    if environment:
        phrase = f"{phrase} {environment}" if phrase else environment
    if phrase and phrase[0].islower():
        phrase = phrase[0].upper() + phrase[1:]

    parts = [phrase]
    if objects:
        parts.append(objects)
    parts.extend([shot, _lighting_phrase(context)])
    parts.extend(["cinematic", "realistic", "detailed", _aspect_label(resolution)])
    return ", ".join(part for part in parts if part)


def _build_project(
    project_id: str,
    title: str,
    units: list[dict],
    resolution: list[int] | None = None,
    steps: int = 30,
    num_frames: int = 33,
) -> dict:
    if resolution is None:
        resolution = [832, 480]
    shots = []
    context: dict = {}
    previous: dict | None = None
    last_subject = None
    subject_appearances: dict[str, str] = {}
    story_time = None
    story_weather = None
    last_outdoor_location = None
    last_indoor_location = None
    seen_prompts: set[str] = set()

    for index, unit in enumerate(units, start=1):
        features = unit["features"]
        scene_start = (
            previous is None
            or _boundary_score(previous, unit) >= BOUNDARY_THRESHOLD
        )
        time_jump = any(unit["clean"].startswith(m) for m in ("第二天", "次日", "许久后", "后来"))
        exits_indoors = any(a in features["actions"] for a in ("走出", "离开"))
        if scene_start:
            previous_subject = context.get("subject") or last_subject
            context = {}
            # 跨镜头保持连续时间与天气，除非新镜头显式发生时间跳跃或身处室内
            if not time_jump and not features["times"] and story_time:
                if not ("moonlight" in features["light_source"] and "dusk" in story_time):
                    context["time"] = story_time
            new_loc = LOCATION_MAP[features["locations"][0]][0] if features["locations"] else ""
            if not features["locations"] and not features["paths"] and not features["route"]:
                if last_indoor_location and not exits_indoors and not features["weathers"] and (features["subjects"] or features["pronouns"]):
                    context["location"] = last_indoor_location
                elif last_outdoor_location and (features["subjects"] or features["pronouns"]):
                    context["location"] = last_outdoor_location
            effective_loc = context.get("location", ("", ""))[0] or new_loc
            if not time_jump and story_weather and effective_loc not in INDOOR_LOCATIONS:
                context["weather"] = story_weather
            if (
                previous_subject
                and features["pronouns"]
                and not (features["subjects"] and features["subject_preverbal"])
            ):
                context["subject"] = previous_subject
        context = _update_context(context, features)
        cur_subject = context.get("subject")
        if cur_subject:
            last_subject = cur_subject
            if context.get("appearance"):
                subject_appearances[cur_subject] = context["appearance"]
            elif cur_subject in subject_appearances:
                context["appearance"] = subject_appearances[cur_subject]
        if context.get("time"):
            story_time = context["time"]
        elif time_jump:
            story_time = None
        if features["weathers"]:
            story_weather = context.get("weather")
        elif time_jump:
            story_weather = None
        if context.get("location"):
            if context["location"][0] in INDOOR_LOCATIONS and not exits_indoors:
                last_indoor_location = context["location"]
            else:
                last_indoor_location = None
                if context["location"][0] not in INDOOR_LOCATIONS:
                    last_outdoor_location = context["location"]
        elif exits_indoors:
            last_indoor_location = None

        shot = _choose_shot(features, context, index - 1, scene_start)
        prompt = _compose_prompt(context, features, index - 1, scene_start, shot, resolution)
        if prompt in seen_prompts:
            for alternative in (
                "wide shot",
                "medium shot",
                "medium close-up",
                "close-up",
                "tracking shot",
                "over-the-shoulder shot",
            ):
                candidate = _compose_prompt(
                    context, features, index - 1, scene_start, alternative, resolution
                )
                if candidate not in seen_prompts:
                    prompt = candidate
                    break
        seen_prompts.add(prompt)

        shots.append(
            {
                "id": f"shot{index:02d}",
                "prompt": prompt,
                "negative_prompt": NEGATIVE_PROMPT,
                # narration is the exact source span, including boundary
                # whitespace and punctuation.  subtitle is display-cleaned.
                "narration": unit["raw"],
                "subtitle": unit["clean"],
                "num_frames": num_frames,
                "steps": steps,
                "cfg": 6.0,
                "seed": 12345 + (index - 1),
                "sampler": "uni_pc",
                "scheduler": "simple",
                "shift": 8.0,
                "tail_padding": ssot.DEFAULT_TAIL_PADDING,
            }
        )
        previous = unit

    return {
        "schema_version": 1,
        "project_id": project_id,
        "title": title,
        "resolution": resolution,
        "fps": ssot.DEFAULT_FPS,
        "voice": DEFAULT_VOICE,
        "speech_rate": 2,
        "subtitle_font": resolve_default_font(),
        "shots": shots,
    }


def _write_new(path: Path, data: bytes) -> None:
    """Create a file exclusively; refuse to truncate or overwrite."""
    try:
        with path.open("xb") as handle:
            handle.write(data)
    except FileExistsError as exc:
        raise CreateError(f"refusing to overwrite existing file: {path}") from exc
    except OSError as exc:
        raise CreateError(f"cannot create file: {path} ({exc})", EXIT_IO) from exc


def _project_python() -> Path:
    if EMBEDDED_PYTHON.is_file():
        return EMBEDDED_PYTHON
    # Fallback is only for local diagnostics; the embedded runtime is expected.
    print(
        f"NOTE: embedded Python not found at {EMBEDDED_PYTHON}; using {sys.executable}",
        file=sys.stderr,
    )
    return Path(sys.executable)


def _validate_project(project_python: Path, project_json: Path) -> None:
    if not VIDEO_FACTORY.is_file():
        raise CreateError(f"video_factory.py not found: {VIDEO_FACTORY}", EXIT_IO)
    command = [
        str(project_python),
        "-B",
        str(VIDEO_FACTORY),
        "validate",
        "--root",
        str(ROOT),
        "--project",
        str(project_json),
    ]
    try:
        result = subprocess.run(
            command,
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
    except subprocess.TimeoutExpired as exc:
        raise CreateError(
            "video_factory.py validate timed out after 120 seconds; staging kept",
            EXIT_VALIDATION,
        ) from exc
    except OSError as exc:
        raise CreateError(f"cannot run video_factory.py validate: {exc}", EXIT_IO) from exc

    if result.returncode != 0:
        details = (result.stdout or "") + (result.stderr or "")
        details = details.strip()
        if len(details) > 4000:
            details = details[-4000:]
        raise CreateError(
            "video_factory.py validate failed with exit code "
            f"{result.returncode}; staging kept. Output:\n{details}",
            EXIT_VALIDATION,
        )


def _create(args: argparse.Namespace) -> int:
    if hasattr(args, "root") and args.root:
        setup_paths(args.root)

    # Validate all inputs before creating anything.
    title = args.name.strip()
    if not title:
        raise CreateError("--name must not be empty")
    if len(title) > MAX_TITLE_CHARS:
        raise CreateError(
            f"--name is too long ({len(title)} chars); limit is {MAX_TITLE_CHARS}"
        )
    if any(ord(ch) < 0x20 for ch in title):
        raise CreateError("--name must not contain control characters")

    if args.max_shots < MIN_SHOTS or args.max_shots > MAX_SHOTS:
        raise CreateError(
            f"--max-shots must be between {MIN_SHOTS} and {MAX_SHOTS}"
        )

    if args.id is not None:
        project_id = _validate_id(args.id)
    else:
        project_id = "film_" + _dt.datetime.now().strftime("%Y%m%d_%H%M%S")

    res = list(ssot.DEFAULT_RESOLUTION)
    if hasattr(args, "resolution") and args.resolution is not None:
        raw_res = str(args.resolution).strip()
        match = re.fullmatch(r"(\d+)\s*[xX×]\s*(\d+)", raw_res)
        if not match:
            raise CreateError(
                f"invalid --resolution {args.resolution!r}: expected WxH positive integers (e.g. 832x480)"
            )
        w, h = int(match.group(1)), int(match.group(2))
        if w <= 0 or h <= 0 or (w % 16) or (h % 16):
            raise CreateError(
                f"invalid --resolution {args.resolution!r}: width/height must be positive multiples of 16"
            )
        res = [w, h]

    steps = getattr(args, "steps", ssot.DEFAULT_STEPS)
    if isinstance(steps, bool) or not isinstance(steps, int) or not 1 <= steps <= 60:
        raise CreateError(f"invalid --steps {steps!r}: must be integer 1..60")

    num_frames = getattr(args, "num_frames", ssot.DEFAULT_NUM_FRAMES)
    if (
        isinstance(num_frames, bool)
        or not isinstance(num_frames, int)
        or num_frames < ssot.MIN_NUM_FRAMES
        or num_frames > ssot.HARD_MAX_FRAMES
        or num_frames % 4 != 1
    ):
        raise CreateError(
            f"invalid --num-frames {num_frames!r}: must be 4n+1 in {ssot.MIN_NUM_FRAMES}..{ssot.HARD_MAX_FRAMES}"
        )

    projects_dir = _checked_fixed_dir(PROJECTS, "projects directory")
    temp_dir = _checked_fixed_dir(TEMP, "temp directory")
    target = projects_dir / project_id
    if not _same_path(target.parent, projects_dir):
        raise CreateError(f"unsafe target path: {target}", EXIT_IO)
    if target.exists():
        raise CreateError(
            f"target project already exists; refusing to overwrite: {target}"
        )

    raw, text = _read_source(args)
    story_text = _prepare_story_for_shots(text)
    if not _meaningful(story_text):
        raise CreateError("script text contains no usable sentence or clause after removing Markdown headings/markup")
    units = _select_segments(_split_units(story_text), args.max_shots)
    project = _build_project(project_id, title, units, resolution=res, steps=steps, num_frames=num_frames)

    staging = temp_dir / (
        f"new_project_{project_id}_{os.getpid()}_{uuid.uuid4().hex[:8]}"
    )
    if staging.exists():
        raise CreateError(f"staging path collision; refusing to reuse: {staging}", EXIT_IO)
    try:
        staging.mkdir(mode=0o700)
    except OSError as exc:
        raise CreateError(f"cannot create staging directory: {staging} ({exc})", EXIT_IO) from exc

    try:
        _write_new(staging / "script.md", raw)
        project_bytes = (
            json.dumps(project, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
        ).encode("utf-8")
        _write_new(staging / "project.json", project_bytes)
        _validate_project(_project_python(), staging / "project.json")
    except CreateError:
        # Keep the staging directory for inspection; never delete uncertain files.
        raise

    # Re-check immediately before the atomic move.  os.rename fails on Windows
    # when the destination exists; the explicit check makes the intent clear.
    if target.exists():
        raise CreateError(
            f"target appeared during creation; refusing to overwrite: {target}. "
            f"Staging kept at {staging}"
        )
    try:
        os.rename(str(staging), str(target))
    except FileExistsError as exc:
        raise CreateError(
            f"target appeared during creation; refusing to overwrite: {target}. "
            f"Staging kept at {staging}"
        ) from exc
    except OSError as exc:
        raise CreateError(
            f"cannot move staging to target: {target} ({exc}); staging kept at {staging}",
            EXIT_IO,
        ) from exc

    print("PROJECT_CREATED")
    print(f"project_id={project_id}")
    print(f"title={title}")
    print(f"project_dir={target}")
    print(f"script={target / 'script.md'}")
    print(f"project_json={target / 'project.json'}")
    print(f"shots={len(units)}")
    fps = int(project["fps"])
    print(f"fps={fps}")
    for shot in project["shots"]:
        narration = str(shot["narration"]).replace("\n", " ")
        prompt = str(shot["prompt"]).replace("\n", " ")
        frames = int(shot["num_frames"])
        print(f"shot={shot['id']}")
        print(f"narration={narration}")
        print(f"prompt={prompt}")
        print(f"frames={frames} min_video_seconds={frames / fps:.4f}")
        print(
            "estimated_gpu_seconds_range="
            f"{frames * 6.0:.0f}-{frames * 7.9:.0f}"
        )
        sub_len = len(str(shot["subtitle"]).strip())
        if sub_len > MAX_SHOT_CHARS or frames > ssot.SOFT_MAX_FRAMES:
            print(
                f"shot_length_warning={shot['id']} has {sub_len} chars (>{MAX_SHOT_CHARS}) / {frames} frames (soft limit {ssot.SOFT_MAX_FRAMES}); "
                "long SAPI narration (>81 frames / ~5s) may risk Wan2.1 1.3B texture degradation"
            )
    print(
        "estimated_gpu_note=measured 6.0-7.9 s/frame at 832x480/30steps; actual varies; "
        "TTS narration may extend the effective frame count"
    )
    print(
        "review_note=rule-based split/prompt; review narration, prompt and "
        "continuity; no LLM, no translation"
    )
    python_exe = _project_python()
    print(f'next_validate="{python_exe}" "{VIDEO_FACTORY}" validate --root "{ROOT}" --project "{target / "project.json"}"')
    print(
        f'next_run="{python_exe}" "{VIDEO_FACTORY}" run --root "{ROOT}" --project "{target / "project.json"}" '
        f'--out-dir "{ROOT / "output" / (project_id + "_out")}" '
        f'--temp-dir "{ROOT / "temp" / (project_id + "_tmp")}" --timeout {ssot.DEFAULT_TIMEOUT}'
    )
    print("validate_exit=0")
    print(
        "prompt_note=rule-based visual prompt; no LLM, no translation; "
        "unknown terms use conservative generic wording"
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Create a new AI video factory project from a Chinese script. "
            "Only video_factory.py validate is called."
        )
    )
    parser.add_argument("--name", required=True, help="project title (Chinese allowed)")
    parser.add_argument(
        "--id",
        default=None,
        help="ASCII project id; default film_YYYYMMDD_HHMMSS",
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--script-file", help="UTF-8 script file, max 64 KiB")
    source.add_argument("--text", help="UTF-8 script text, max 8000 chars")
    parser.add_argument(
        "--max-shots",
        type=int,
        default=DEFAULT_MAX_SHOTS,
        help=f"maximum shot count ({MIN_SHOTS}-{MAX_SHOTS}, default {DEFAULT_MAX_SHOTS})",
    )
    parser.add_argument("--root", default=None, help="Root directory of ai-video-factory (overrides AI_VIDEO_FACTORY_ROOT)")
    parser.add_argument(
        "--resolution",
        default=f"{ssot.DEFAULT_RESOLUTION[0]}x{ssot.DEFAULT_RESOLUTION[1]}",
        help=f"Video resolution WxH (default {ssot.DEFAULT_RESOLUTION[0]}x{ssot.DEFAULT_RESOLUTION[1]}, optional 640x368)",
    )
    parser.add_argument("--steps", type=int, default=ssot.DEFAULT_STEPS, help=f"Sampling steps (default {ssot.DEFAULT_STEPS})")
    parser.add_argument("--num-frames", type=int, default=ssot.DEFAULT_NUM_FRAMES, help=f"Base frames per shot (default {ssot.DEFAULT_NUM_FRAMES}, hard max {ssot.HARD_MAX_FRAMES})")
    return parser


def _configure_utf8_stdio() -> None:
    """在未设置 PYTHONUTF8=1 的 Windows 管道模式下强制标准流使用 UTF-8。"""
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(encoding="utf-8", errors="replace")
            except Exception:
                pass


def main(argv: list[str] | None = None) -> int:
    _configure_utf8_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return _create(args)
    except CreateError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return exc.exit_code
    except KeyboardInterrupt:
        print("ERROR: interrupted", file=sys.stderr)
        return 130
    except Exception as exc:  # noqa: BLE001 - keep CLI failures concise
        print(f"ERROR: unexpected {type(exc).__name__}: {exc}", file=sys.stderr)
        return EXIT_IO


if __name__ == "__main__":
    raise SystemExit(main())
#!/usr/bin/env python3
"""Single Source of Truth (SSOT) stateless constants for AI Video Factory V0.1."""

from __future__ import annotations

from pathlib import Path

DEFAULT_RESOLUTION: tuple[int, int] = (832, 480)
DEFAULT_FPS: int = 16
DEFAULT_STEPS: int = 30
DEFAULT_CFG: float = 6.0
DEFAULT_SAMPLER: str = "uni_pc"
DEFAULT_SCHEDULER: str = "simple"
DEFAULT_SHIFT: float = 8.0
DEFAULT_TAIL_PADDING: float = 0.25
DEFAULT_TIMEOUT: int = 1800

DEFAULT_NUM_FRAMES: int = 33
MIN_NUM_FRAMES: int = 9
SOFT_MAX_FRAMES: int = 81
HARD_MAX_FRAMES: int = 129

MIN_SHOTS: int = 1
DEFAULT_MAX_SHOTS: int = 4
MAX_SHOTS: int = 20

NEGATIVE_PROMPT: str = (
    "blurry, low quality, distorted, extra limbs, flickering, watermark, text"
)
DEFAULT_VOICE: str = "Microsoft Huihui Desktop"

OPENSOURCE_STATIC_FONT_CANDIDATES: tuple[Path, ...] = (
    Path(r"C:\Windows\Fonts\Noto Sans SC Bold (TrueType).otf"),
    Path(r"C:\Windows\Fonts\NotoSansSC-Bold.otf"),
    Path(r"C:\Windows\Fonts\Noto Sans SC (TrueType).otf"),
    Path(r"C:\Windows\Fonts\NotoSansSC-Regular.otf"),
)

FALLBACK_SYSTEM_FONT_CANDIDATES: tuple[Path, ...] = (
    Path(r"C:\Windows\Fonts\msyhbd.ttc"),
    Path(r"C:\Windows\Fonts\msyh.ttc"),
    Path(r"C:\Windows\Fonts\simhei.ttf"),
)

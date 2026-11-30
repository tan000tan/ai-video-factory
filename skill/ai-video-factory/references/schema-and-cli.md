# project.json Schema 与 CLI 接口规范

## 一、`project.json` 规范定义（SSOT 统一基线）

项目通过位于 `<ROOT>/projects/<slug>/project.json` 的单文件声明全片与镜头配置。V0.1 默认参数由 `scripts/vf_ssot.py` 统一收敛，所有脚本与模板完全对齐。

### 示例配置模板
```json
{
  "schema_version": 1,
  "project_id": "dusk_journey_20261112",
  "title": "黄昏赶路",
  "resolution": [832, 480],
  "fps": 16,
  "voice": "Microsoft Huihui Desktop",
  "speech_rate": 2,
  "shots": [
    {
      "id": "shot01",
      "prompt": "a weary young Chinese male traveler in dark travel clothes, walks slowly along a winding mountain trail, wide shot, warm dusk light, cinematic, realistic, 16:9",
      "negative_prompt": "blurry, low quality, distorted, extra limbs, flickering, watermark, text",
      "narration": "黄昏时分，年轻的旅人背着行囊，沿着蜿蜒的山道慢慢向前走去。",
      "num_frames": 33,
      "steps": 30,
      "cfg": 6.0,
      "seed": 20261001,
      "sampler": "uni_pc",
      "scheduler": "simple",
      "shift": 8.0,
      "tail_padding": 0.25
    }
  ]
}
```

### 字段字典与约束规则

| 字段路径 | 类型 | 约束要求 | V0.1 统一默认值（SSOT） |
| :--- | :--- | :--- | :--- |
| `schema_version` | int | 可选，若提供必须恒为 `1`（非 `bool`） | `1` |
| `project_id` | str | `[A-Za-z0-9_-]{1,64}`，禁 Windows 22 个保留设备名 | 必填 |
| `title` | str | 非空字符串（`--name` 最长 120 字符） | 必填 |
| `resolution` | [int, int] | **正整数且宽/高均必须为 16 的倍数** | **`[832, 480]`** |
| `fps` | int | 严格整数 `1..60` | `16` |
| `voice` | str | 非空字符串 | `"Microsoft Huihui Desktop"` |
| `speech_rate` | int | 严格整数 `-10..10` | `2` |
| `subtitle_font` | str | `.ttf`/`.ttc`/`.otf` 本地文件路径，**严禁 UNC `\\...` 网络路径** | **优先探测开源静态 `Noto Sans SC Bold` (`OFL-1.1`)**，缺失则回退系统字体并提示 |
| `shots` | list | 非空数组，**V0.1 上限 `20` 镜**（`MAX_SHOTS=20`） | 默认拆 4 镜 |
| `shots[].id` | str | `[A-Za-z0-9_-]{1,64}`，同片唯一且禁保留名 | 必填 |
| `shots[].prompt` | str | 非空英文描述字符串 | 必填 |
| `shots[].negative_prompt` | str | 字符串（允许显式置空） | `"blurry, low quality, distorted, extra limbs, flickering, watermark, text"` |
| `shots[].narration` | str | 非空中文旁白文本（建议 **≤ 22 字**，以控制帧数 ≤ `81f`） | 必填 |
| `shots[].subtitle` | str | 若存在必须非空；缺失时继承 `narration` | 继承 `narration` |
| `shots[].num_frames` | int | 严格整数，`4n+1` 且在 **`9..129`**（软告警 `81f`，硬上限 `129f`） | `33` |
| `shots[].steps` | int | 严格整数 `1..60` | **`30`** |
| `shots[].cfg` | float | 有限数值 `0..30` | `6.0` |
| `shots[].seed` | int | 严格整数 uint32 | `12345 + index` |
| `shots[].sampler` / `scheduler` | str | 非空字符串 | `"uni_pc"` / `"simple"` |
| `shots[].shift` | float | 有限数值 `0 < shift <= 20` | `8.0` |
| `shots[].tail_padding` | float | 有限数值 `0..3` 秒 | **`0.25`** |

---

## 二、统一 CLI 命令行调用接口

### 0. 从中文剧本建项 (`new_project.py`)
```powershell
& "<ROOT>/tools/ComfyUI_windows_portable/python_embeded/python.exe" -B "<ROOT>/scripts/new_project.py" --root "<ROOT>" --name "<项目标题>" (--script-file "<path>" | --text "<剧本文本>") [--id "<project_id>"] [--max-shots 4] [--resolution 832x480] [--steps 30] [--num-frames 33]
```

### 1. 环境体检 (`doctor` 与 `check_environment.py`)
```powershell
& "<ROOT>/tools/ComfyUI_windows_portable/python_embeded/python.exe" -B "<ROOT>/scripts/check_environment.py" --root "<ROOT>" --json
& "<ROOT>/tools/ComfyUI_windows_portable/python_embeded/python.exe" -B "<ROOT>/scripts/video_factory.py" doctor --root "<ROOT>" [--project "<path>"]
```

### 2. 配置校验 (`validate`)、主渲染 (`run`)、断点续跑 (`resume`)
```powershell
& "<ROOT>/tools/ComfyUI_windows_portable/python_embeded/python.exe" -B "<ROOT>/scripts/video_factory.py" validate --root "<ROOT>" --project "<ROOT>/projects/<slug>/project.json"
& "<ROOT>/tools/ComfyUI_windows_portable/python_embeded/python.exe" -B "<ROOT>/scripts/video_factory.py" run --root "<ROOT>" --project "<ROOT>/projects/<slug>/project.json" --out-dir "<ROOT>/output/<slug>_out" --temp-dir "<ROOT>/temp/<slug>_tmp" [--timeout 1800]
& "<ROOT>/tools/ComfyUI_windows_portable/python_embeded/python.exe" -B "<ROOT>/scripts/video_factory.py" resume --root "<ROOT>" --project "<ROOT>/projects/<slug>/project.json" --out-dir "<ROOT>/output/<slug>_out" --temp-dir "<ROOT>/temp/<slug>_tmp_resume" [--timeout 1800] [--rebuild-final | --assume-complete]
```

### 3. 后处理插帧与画质增强 (`enhance_final.py`)
```powershell
& "<ROOT>/tools/ComfyUI_windows_portable/python_embeded/python.exe" -B "<ROOT>/scripts/enhance_final.py" --root "<ROOT>" --final "<ROOT>/output/<slug>_out/final.mp4" [--out-dir "<path>"] [--fps-mult 3] [--crf 18] [--gpu <id>]
```
> 注：`scripts/stage5_build.py` 仅限开发者调试使用，不推荐普通用户调用。

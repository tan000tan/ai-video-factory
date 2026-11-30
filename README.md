# Agensi AI 视频工厂 V0.1（ai-video-factory）

![Python](https://img.shields.io/badge/Python-3.13-blue?logo=python)
![Model](https://img.shields.io/badge/Model-Wan2.1%20T2V%201.3B-orange)
![ComfyUI](https://img.shields.io/badge/ComfyUI-0.42.1%20Portable-yellow)
![FFmpeg](https://img.shields.io/badge/FFmpeg-9.0.2-green)
![License](https://img.shields.io/badge/License-MIT-brightgreen)
![ReleaseTier](https://img.shields.io/badge/Status-V0.1%20Level%202%20Community%20Beta-yellow)

> **版本定位声明（`OD-R2-09`）**：当前 V0.1 为 **Level 2 社区测试版**——已完成多轮内部交叉审计、全量离线单测/对抗测试及基于 FFmpeg/FFprobe 的真实媒体基准测试（零 PyAV），尚未经过外部独立第三方 Level 3 审计，亦待冻结后在真机 GPU 上执行最终端到端回归。

**从中文小故事到成片 MP4 的全本地流水线**：剧本 → 规则分镜 → Wan2.1 逐镜头生成 → SAPI 配音 → 字幕烧录 → FFmpeg 拼接 → 自动技术检查 → 可选 RIFE 48fps 增强。

```text
剧本 (script.md) ──► new_project.py (正则+词表规则分镜，非 LLM) ──► project.json (+ validate)
                                                                          │
                                                                          ▼
video_factory.py（SAPI TTS 预检 → ComfyUI + Wan2.1 逐镜头生成 → 字幕烧录 → FFmpeg CFR 拼接）
                                                                          │
                                                                          ▼
                   final.mp4 + final.srt + manifest.json（时间轴与音画门禁）
                                                                          │
                                                                          ▼
                 enhance_final.py（推荐可选后处理：hqdn3d/unsharp + RIFE 16→48fps 插帧）

  注：scripts/stage5_build.py 仅保留用于开发者单镜头独立调试，不作为普通用户正式主流程。
```

**全程本地运行：不联网、不付费、无云端 API、不自动下载任何大型模型或软件；生产脚本仅通过外部 `ffmpeg.exe` / `ffprobe.exe` 子进程处理媒体，绝不在 Python 进程内导入 PyAV (`av`)。**

---

## 🚀 快速开始

> 完整零基础安装、依赖下载校验、国内镜像与故障排查见 **[使用说明.md](使用说明.md)**。以下命令中的 `$py` 均指向 `tools\ComfyUI_windows_portable\python_embeded\python.exe`（建议加 `-B` 禁止写入 `.pyc`）。

```powershell
# 1) 只读环境自检（标准库实现，输出默认自动脱敏用户目录）
& $py -B scripts\check_environment.py --root . --json

# 2) 运行时体检（检查模型、GPU CUDA、FFmpeg 与字体）
& $py -B scripts\video_factory.py doctor --root .

# 3) 新建项目（规则驱动分镜：默认 832x480 / 30 步 / 33 帧 / 最大 20 镜）
& $py -B scripts\new_project.py --root . --name "项目标题" --script-file path\to\story.md --id <你的项目>

# 4) 校验任务定义
& $py -B scripts\video_factory.py validate --root . --project projects\<你的项目>\project.json

# 5) 端到端生成（默认 --timeout 1800；--out-dir 与 --temp-dir 均必须为全新目录）
& $py -B scripts\video_factory.py run --root . --project projects\<你的项目>\project.json --out-dir output\<你的项目>_out --temp-dir temp\<你的项目>_tmp

# 6) 断点续跑（复用已校验缓存片段；若改过 project.json 或上次落盘中断，传 --rebuild-final 归档重编）
& $py -B scripts\video_factory.py resume --root . --project projects\<你的项目>\project.json --out-dir output\<你的项目>_out --temp-dir temp\<你的项目>_tmp2

# 7) 画质增强（可选）：降噪锐化 + RIFE 光流插帧（16fps → 48fps）
& $py -B scripts\enhance_final.py --root . --final output\<你的项目>_out\final.mp4 --out-dir output\<你的项目>_enhanced48fps
```

---

## ⚙️ V0.1 统一默认参数基准（SSOT）

所有默认参数由 `scripts/vf_ssot.py` 统一收敛（`new_project.py`、`video_factory.py`、`config/settings.example.json` 保持完全一致）：

- **默认分辨率**：`832x480`（8GB 显存吃紧时可手动降为 `640x368`）
- **默认扩散步数 / CFG / 尾留白**：`30` 步 / `cfg=6.0` / `tail_padding=0.25s`
- **默认超时期限**：`--timeout 1800` 秒（实测 `832x480 / 30 步` 下约 **`6.0–7.9 秒/帧`**，单镜头 65 帧约 6.5–8.5 分钟）
- **单镜头帧数约束**：满足 `4n+1`（`9..129`），**软告警 `81f`**，V0.1 **硬上限 `129f`**
- **单项目最大镜头数**：**`20` 镜**（默认拆分为 `4` 镜）
- **分镜机制说明**：`new_project.py` 采用**纯规则与词表匹配**实现中文句段切分与保守英文视觉提示词生成，**不是本地大语言模型（No LLM）**；请用户在运行前审阅生成的 `project.json`。
- **字幕字体策略**：优先探测系统已安装的开源静态字体 `Noto Sans SC Bold`（`SIL OFL-1.1`），若缺失则回退至系统字体（如 `msyhbd.ttc`）并打印提示；严格拦截 UNC 网络路径。

---

## 📁 仓库内容

```text
ai-video-factory/
├─ scripts/
│  ├─ vf_ssot.py                单一可信参数常量 (SSOT)
│  ├─ video_factory.py          主流水线（run / resume / doctor / validate）
│  ├─ new_project.py            规则分镜建项脚手架（非 LLM）
│  ├─ enhance_final.py          画质增强链（降噪锐化 + RIFE 16→48fps）
│  ├─ check_environment.py      只读环境检查（纯标准库，默认路径脱敏）
│  ├─ stage5_synthesize.ps1     Windows SAPI 原子配音脚本
│  └─ stage5_build.py           [仅开发者调试] 单镜头后制脚本
├─ config/                      settings.example.json + 提示词模板
├─ samples/                     任务定义示例
├─ tests/                       离线单测、对抗测试与 L2 真实媒体基准测试
├─ LICENSE                      MIT 开源协议（Copyright (c) 2026 tan000tan）
├─ THIRD_PARTY_NOTICES.md       第三方组件许可证与免责声明
├─ 使用说明.md                  完整普通用户安装、配置与排障手册
└─ README.md
```

---

## 🧰 未入库部分（需按手册自备）

本仓遵循**双轨分离原则**，不包含外部大型工具与模型权重。请按 [使用说明.md](使用说明.md) 自行下载放置：

- `models/` — Wan2.1 T2V 1.3B 扩散模型、UMT5-XXL 文本编码器、Wan VAE（共约 9.83 GB）
- `tools/` — ComfyUI 0.42.1 便携版、FFmpeg 9.0.2 便携版、可选 RIFE `rife-ncnn-vulkan-20221029-windows`
- `output/`、`temp/`、`logs/`、`backups/` 及本地密钥配置 `config/settings.json`

---

## 📄 许可与声明

- **本项目源码**：采用 **[MIT License](LICENSE)**（Copyright © 2026 tan000tan）。
- **第三方依赖与模型**：ComfyUI（GPL-3.0）、FFmpeg（GPL-3.0 外部子进程）、RIFE（MIT）、PyTorch/CUDA、Noto Sans SC（OFL-1.1）及 Wan2.1 权重各自遵循其原始许可证，详情必读 **[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)**。

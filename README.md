# AI 视频工厂

![Python](https://img.shields.io/badge/Python-3.13-blue?logo=python)
![Model](https://img.shields.io/badge/Model-Wan2.1%20T2V%201.3B-orange)
![ComfyUI](https://img.shields.io/badge/ComfyUI-0.42.1%20Portable-yellow)
![FFmpeg](https://img.shields.io/badge/FFmpeg-9.0.2-green)
![GPU](https://img.shields.io/badge/Tested%20on-RTX%205060%20Laptop%208GB-red?logo=nvidia)
![Status](https://img.shields.io/badge/阶段-1~27%20完成%20%2B%20用户手册%20v1.0-success)

**从中文小故事到成片 MP4 的全本地流水线**：剧本 → 分镜 → Wan2.1 逐镜头生成 → SAPI 配音 → 字幕烧录 → FFmpeg 拼接 → 自动技术检查 → 画质增强。

```text
project.json
   │
   ▼
video_factory.py（分镜拆分 → ComfyUI + Wan2.1 逐镜头生成）
   │
   ▼
stage5_build.py（SAPI 中文旁白 + 字幕）
   │
   ▼
FFmpeg 拼接 ──► final.mp4 ──► 自动技术检查（doctor / 回归）
   │
   ▼
enhance_final.py（降噪锐化 + RIFE 补帧 48fps 增强链）
```

**全程本地运行：不联网、不付费、无云端 API、不自动下载任何东西。**

---

## 🚀 快速开始

> 详细分步教程（面向不写代码的用户）见 **[docs/用户使用说明.md](docs/用户使用说明.md)**——七章 + 速查表，所有命令均经实跑验证。

```powershell
# 1) 环境体检（只读，不启动生成）
& $py -B scripts\video_factory.py doctor --project projects\<你的项目>\project.json

# 2) 新建项目（生成 project.json 骨架）
& $py -B scripts\new_project.py

# 3) 校验任务定义
& $py -B scripts\video_factory.py validate --project projects\<你的项目>\project.json

# 4) 端到端生成（支持失败恢复）
& $py -B scripts\video_factory.py run --project projects\<你的项目>\project.json

# 5) 画质增强：降噪锐化 + RIFE 补帧至 48fps
& $py -B scripts\enhance_final.py --input output\<项目>\final.mp4
```

失败后重跑 `run` 即可 `resume`：复用已校验镜头，只补缺失镜头，绝不覆盖已完成的 `final.mp4`。

## ✨ 核心特性

- **多镜头流水线**：project.json 声明分镜，逐镜头生成后自动拼接
- **失败恢复（resume）**：全缓存命中时秒级恢复（实测 2.8s）
- **本地中文配音**：Windows SAPI 合成旁白，字幕烧录
- **画质增强链**：降噪 + 锐化 + RIFE 插帧（24→48fps），一条命令完成
- **自动化验收**：doctor 环境体检、validate 任务校验、成片技术检查
- **安全规则**：默认不覆盖/不删除已有文件；API Key 永不入库

## 🔬 实验结论（同轴 A/B 六轮实测，seed 12345）

| 实验 | 结论 |
|---|---|
| fix1 | 修好画风连续性与人物动作稳定性 |
| fix2 | "水保持手中"属于模型自身行为，提示词只能引导 |
| **fix3** | **832×480 / 30 步 = 当前最佳画质基准**（已固化为默认参数） |
| fix5 | 光线措辞极其敏感："filtering through trees" 会导致整体暗调崩坏 |
| fix6 | "托水至胸"会被 1.3B 模型渲染成起身+构图丢失——部分目标在提示词空间**不可达** |

性能实测：边际约 6.0–6.7 s/帧，单镜头 61 帧全程 375–405 s，显存峰值全程未溢出（8 GB）。

## 📁 仓库内容

```text
ai-video-factory/
├─ scripts/            流水线核心
│  ├─ video_factory.py    主流水线（run / resume / doctor / validate）
│  ├─ new_project.py      新项目脚手架
│  ├─ enhance_final.py    增强链（降噪锐化 + RIFE 48fps）
│  ├─ check_environment.py 环境检查（纯标准库）
│  └─ stage5_build.py / stage5_synthesize.ps1  配音字幕
├─ config/             settings.example.json + 提示词模板（剧情拆分/分镜生成）
├─ docs/               全部阶段报告（阶段1~27）+ 用户使用说明.md + 运行指南.md
├─ samples/            3 个 project.json 任务定义示例
├─ tests/              测试
└─ README.md
```

## 🧰 未入库部分（需自备）

本仓库是本机工作副本导出的**代码与文档子集**，因此**不能直接开跑**，需按 [docs/运行指南.md](docs/运行指南.md) 自备：

- `models/` — Wan2.1 T2V-1.3B 三模型（diffusion_models / text_encoders / vae）
- `tools/` — ComfyUI 0.42.1 便携版 与 FFmpeg 9.0.2 便携版
- `output/`、`temp/`、`logs/`、运行期 `projects/` 产物目录

`docs/` 中的报告保留本机绝对路径与原始验收数据，未做改写。

## 📄 许可与声明

- 代码与文档保留所有权利，供学习交流。
- Wan2.1 / ComfyUI / FFmpeg 各自遵循其原始许可证；商用前请逐个核实。

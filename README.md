# AI 视频工厂

面向原创剧情脚本的本地 AI 视频生产项目：剧本 → 分镜 → 动态镜头 → 配音/字幕 → MP4。

## 项目状态（2026-10-20）

阶段 1–7 已完成，并跑通双镜头端到端演示：

```text
project.json → Wan2.1 多镜头生成 → SAPI 配音 → 字幕 → FFmpeg 拼接 → final.mp4
```

- ComfyUI `0.42.1` 便携版：`tools\ComfyUI_windows_portable`
- Wan2.1 T2V-1.3B 三模型：`models\`
- FFmpeg `9.0.2` 便携版：`tools\ffmpeg`
- 流水线：`scripts\video_factory.py`（支持 `run` 与失败恢复 `resume`）
- 演示成片：`output\stage7_demo_20261020_1221\final.mp4`

完整验收证据见 [全阶段验收报告](docs/全阶段验收报告.md)，运行方法见 [运行指南](docs/运行指南.md)。`resume` 会复用已校验的原始镜头，只补缺失镜头，且不会覆盖已完成的 `final.mp4`。

本机运行使用项目内 Python 和项目内 FFmpeg，不依赖系统 PATH；未接入 LLM API，未安装自定义节点。

## 目录结构

```text
D:\AI视频工厂\
├─ README.md
├─ config\
│  ├─ settings.example.json
│  └─ prompts\
│     ├─ 剧情拆分模板.md
│     └─ 分镜生成模板.md
├─ scripts\
│  ├─ check_environment.py
│  ├─ stage5_build.py
│  ├─ stage5_synthesize.ps1
│  └─ video_factory.py
├─ projects\
│  └─ demo_multishot_20261020_1215\
├─ models\
│  ├─ diffusion_models\
│  ├─ text_encoders\
│  └─ vae\
├─ output\              成片、字幕、运行清单
├─ logs\                日志
├─ temp\                下载分块、TTS、测试临时文件
├─ tools\
│  ├─ ComfyUI_windows_portable\
│  └─ ffmpeg\
└─ docs\
   ├─ 环境检查报告.md
   ├─ 第二阶段安装报告.md
   ├─ 第三阶段模型下载报告.md
   ├─ 阶段4_最小视频生成测试报告.md
   ├─ 阶段5_配音字幕合成报告.md
   ├─ 阶段5_只读复核报告.md
   ├─ 阶段6_FFmpeg安装报告.md
   ├─ 阶段7_多镜头流水线报告.md
   ├─ 全阶段验收报告.md
   └─ 运行指南.md
```

## 环境检查脚本

`scripts\check_environment.py` 只使用 Python 标准库，不联网、不写文件、不安装依赖、不读取密钥。系统 Python 仍未安装；当前使用 ComfyUI 自带 Python：

```powershell
D:\AI视频工厂\tools\ComfyUI_windows_portable\python_embeded\python.exe -B D:\AI视频工厂\scripts\check_environment.py
```

可选 JSON 输出（仍只打印到终端）：

```powershell
D:\AI视频工厂\tools\ComfyUI_windows_portable\python_embeded\python.exe -B D:\AI视频工厂\scripts\check_environment.py --json
```

端到端流水线的环境检查：

```powershell
D:\AI视频工厂\tools\ComfyUI_windows_portable\python_embeded\python.exe -B `
  D:\AI视频工厂\scripts\video_factory.py doctor `
  --project D:\AI视频工厂\projects\demo_multishot_20261020_1215\project.json
```

## 安全规则

- 默认不覆盖、不删除、不移动已有文件；`run` 拒绝已存在输出目录，`resume` 只复用已有输出并拒绝覆盖 `final.mp4`、manifest 和原始 clip。
- 不把 API Key、Token、密码写入文件或日志；示例配置只使用环境变量名和占位符。
- 所有项目文件必须位于 `D:\AI视频工厂\` 内。
- 不下载额外模型、不克隆大型仓库、不启动视频生成服务，除非明确需要并已评估。
- 模型与自定义节点的许可证需逐个核实后再用于商业用途。
- 运行结束后应确认 ComfyUI 已停止、8188/8189 无监听。

## 下一步

阶段 1–7 已完成。可选增强包括 LLM 剧本/分镜接入、人工听音与播放器兼容性验收、更高分辨率/更多镜头测试、Wan2.2 或自定义节点评估。详见 [全阶段验收报告](docs/全阶段验收报告.md) 和 [运行指南](docs/运行指南.md)。

## 仓库说明（GitHub 版）

本仓库是从本机工作副本导出的**代码与文档子集**，用于公开分享流水线实现与验收记录：

- 保留：`scripts/`（`video_factory.py` 等流水线）、`config/`（`settings.example.json` 与提示词模板）、`docs/`（各阶段报告与验收证据）、`tests/`、`samples/`（3 个 `project.json` 任务定义示例）。
- 未入库：`models/`（Wan2.1 权重）、`tools/`（ComfyUI 与 FFmpeg 便携版）、`output/`、`temp/`、`logs/`、`backups/`、运行期 `projects/` 产物目录，以及本地 `config/settings.json`。
- 因此本仓库**不能直接开跑**：需自备模型与工具目录，并按 `docs/运行指南.md` 放置到对应位置。

`docs/` 中的报告包含本机绝对路径与阶段验收数据，属于原始记录，未做路径改写。

---
name: ai-video-factory
description: 驱动本地 ai-video-factory 引擎制作 AI 视频的 Agensi Agent 技能。支持规则分镜、环境就绪检查、异步长任务监控与断点恢复（Level 2 社区测试版）。
version: 0.1.0
author: Agensi Ecosystem Contributors (Upstream MIT by tan000tan)
license: MIT
---

# AI 视频制作技能 (ai-video-factory)

本 Skill 让 AI Agent 能够安全、规范地调度用户本地已就绪的 `ai-video-factory` 执行引擎，完成从中文剧本到最终成片（含画面、配音、字幕）的制作全流程。

> **定位声明**：V0.1 当前为 **Level 2 社区测试版**。`new_project.py` 采用确定性正则与中文视觉词表实现规则分镜（**非本地 LLM**）；`stage5_build.py` 仅限开发者单镜头调试，正式后处理增强请用 `enhance_final.py`。

## 🚨 核心安全底线（必须始终遵守）

1. **先检查、后执行**：在执行任何命令前，优先使用文件检查工具验证引擎与 Python 路径。
2. **缺失即停**：若引擎未就绪，停止并引导用户配置，严禁盲目运行系统命令。
3. **确认门机制**：分镜表必须经用户明确审阅同意后方可启动渲染。
4. **禁止覆盖破坏**：绝不删除、覆盖用户现有工程与输出产物。
5. **严禁越权**：不联网下载大型依赖、不调用付费 API、不上传用户隐私数据。

---

## 依赖要求 (Requires)

- **本地项目根目录**：用户机器上的 `ai-video-factory` 目录（或通过 `--root` / `AI_VIDEO_FACTORY_ROOT` 指定）。
- **执行环境**：内置便携 Python（`tools/ComfyUI_windows_portable/python_embeded/python.exe`）。
- **硬件基准**：NVIDIA GPU（推荐 ≥ 8GB 显存，如 RTX 4060/5060）。
- **模型文件**：`models/diffusion_models/`、`models/text_encoders/`、`models/vae/`。

---

## 🛠️ 标准工作流 (Standard 6-Step Workflow)

### 步骤 1：本地引擎与资源检查 (Pre-flight Inspection)
Agent 先检查项目关键路径是否存在。若存在，执行只读环境自检：
```powershell
& "<ROOT>\tools\ComfyUI_windows_portable\python_embeded\python.exe" -B "<ROOT>\scripts\video_factory.py" doctor --root "<ROOT>"
```
检查输出的 JSON 报告（且 `doctor` 命令返回退出码 `0`）：
- `ready`: 必须为 `true`（任一必需项失败时退码为 `2`，原因列于 `missing_required`）；
- `gpu_ready` / `cuda_available`: 均必须为 `true`（`gpu_status` 为 `READY` 或 `LOW_VRAM`；无驱动或 CUDA 不可用时禁止继续）；
- `models_ready`: 必须为 `true`；
- `gpu_vram_free_mb`: 确认剩余显存；若低于 7500MB，后续分镜分辨率建议降为 `640x368`。

### 步骤 2：剧情构思与分镜规划 (Script Planning)
依据用户需求，参考 [references/storyboard-guide.md](references/storyboard-guide.md) 进行剧情切分与分镜设计：
- 严格遵循**主体一致性**与**负面词纪律**；
- 默认采用 SSOT 基准参数：`832x480` 分辨率，`30` 扩散步数，单镜头 `33` 帧（~2秒），尾留白 `0.25s`，软告警 `81f`，硬上限 `129f`，单项目最多 `20` 镜。

### 步骤 3：分镜确认门 (Confirmation Gate)
向用户展示分镜明细表：
```markdown
| 镜头编号 | 视觉画面描述 (Prompt) | 配音字幕台词 | 时长/帧数 | 分辨率/步数 |
| :--- | :--- | :--- | :--- | :--- |
| shot01 | ... | ... | 33帧 (~2s) | 832x480 / 30步 |
```
**明确提问**：“以上分镜与参数规划是否符合您的预期？确认后将开始在本地 GPU 渲染（按实测 6.0–7.9 秒/帧估算，预计耗时 X 分钟）。”
**等待用户确认**。未获确认绝不进入下一步。

### 步骤 4：生成任务工程 (Create Project)
调用 `new_project.py`（规则分镜脚手架）生成标准任务目录（`--name` 与 `--script-file` / `--text` 互斥源均为必填）：
```powershell
& "<ROOT>\tools\ComfyUI_windows_portable\python_embeded\python.exe" -B "<ROOT>\scripts\new_project.py" --root "<ROOT>" --id "<project_id>" --name "<项目中文标题>" --script-file "<path_to_script.md>" --resolution "832x480" --steps 30
```

### 步骤 5：启动长任务并监控进度 (Run & Poll)
执行生成任务（`--out-dir` 与 `--temp-dir` 均需指定为尚不存在的新目录，默认 `--timeout 1800`）：
```powershell
& "<ROOT>\tools\ComfyUI_windows_portable\python_embeded\python.exe" -B "<ROOT>\scripts\video_factory.py" run --root "<ROOT>" --project "<ROOT>\projects\<project_id>\project.json" --out-dir "<ROOT>\output\<project_id>_out" --temp-dir "<ROOT>\temp\<project_id>_tmp"
```
Agent 定期轮询 `temp/<project_id>_tmp/run_log.jsonl`，向用户更新完成镜头数。

### 步骤 6：成片交付与断点续跑 (Delivery & Resume)
- **成功完成**：通知用户成片路径 `output/<project_id>_out/final.mp4`，汇报时长、分辨率与总耗时；可选推荐运行 `enhance_final.py` 升级至 `48fps`。
- **意外中断**：指导用户使用 `resume` 子命令配合全新的 `--temp-dir` 增量恢复；若已完成成片且修改了 `project.json`（或遇到无 `manifest.json` 残缺输出），默认会安全拦截并返回退出码 `2`（需确认后传入 `--rebuild-final` 流式备份 `.bak` 重编，或改用新的 `--out-dir`）：
  ```powershell
  & "<ROOT>\tools\ComfyUI_windows_portable\python_embeded\python.exe" -B "<ROOT>\scripts\video_factory.py" resume --root "<ROOT>" --project "<ROOT>\projects\<project_id>\project.json" --out-dir "<ROOT>\output\<project_id>_out" --temp-dir "<ROOT>\temp\<project_id>_tmp2"
  ```

---

## 📚 详细参考文档清单

- [references/storyboard-guide.md](references/storyboard-guide.md)：分镜规划、提示词规则与黄金准则。
- [references/runtime-and-safety.md](references/runtime-and-safety.md)：九大安全法则、确认门与平台兼容性矩阵。
- [references/setup-and-troubleshooting.md](references/setup-and-troubleshooting.md)：用户环境搭建、依赖校验与故障排除手册。
- [references/schema-and-cli.md](references/schema-and-cli.md)：CLI 接口参数规范与 `project.json` 数据模式。
- [references/prompt-rules.md](references/prompt-rules.md)：负面词模板与镜头描述词典。

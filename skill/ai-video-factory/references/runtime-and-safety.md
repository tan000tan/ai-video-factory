# 运行期规范与安全约束手册 (Runtime and Safety Manual)

本手册定义 Agent 执行 `ai-video-factory` 工作流时必须遵守的 9 大安全与运行时规则。

## 一、九大运行时安全法则

1. **先探测、后执行**：先检查项目根目录及 `python_embeded/python.exe` 是否存在。
2. **缺失即停，禁止盲目调用**：缺少工具或模型时立刻引导至 `setup-and-troubleshooting.md`，不得猜测全局 Python。
3. **用户确认门**：呈现分镜表与按 **6.0–7.9 秒/帧** 测算的耗时估算，获用户明确同意后方可提交 GPU 渲染。
4. **保护既有项目，禁止无感覆盖**：绝不删除或静默覆盖已有输出目录。
5. **配置只读与进程隔离**：绝不原地修改 `tools/ComfyUI` 下的 `extra_model_paths.yaml`；运行时在 `--temp-dir` 生成 `extra_model_paths.runtime.yaml` 并透传 `--disable-assets`、`--user-directory`、`--temp-directory`；音视频处理完全通过外部 `ffmpeg.exe` / `ffprobe.exe` 子进程，绝不在 Python 进程内导入 PyAV (`av`)。
6. **禁止越权安装与计费调用**：不私自 `pip install` 或调用付费在线 API。
7. **数据本地化与隐私保护**：禁止上传用户剧本与音视频资产；`check_environment.py` 默认对输出路径脱敏系统用户名。
8. **长任务状态轮询与断点恢复**：支持按 `run_log.jsonl` 汇报进度；意外中断或修改配置时使用 `resume` 配合 `--temp-dir`（必要时传 `--rebuild-final` 流式备份重编）。
9. **Agent 平台兼容性真实边界**：
   - **Claude Code / Antigravity IDE Agent**：已通过实际工具链契约验证。
   - **OpenAI Codex / 其他 Agent**：理论规格兼容（未实测）。

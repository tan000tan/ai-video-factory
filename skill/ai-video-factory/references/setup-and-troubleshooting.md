# 本地运行环境搭建与故障排查手册

本技能通过宿主 Agent 驱动您本地的硬件进行离线渲染。**首次使用前，需在本地准备好代码仓与外部工具/模型资源**（双轨分离分发：纯文本 Skill 包与源码均不捆绑第三方二进制或模型）。

---

## 📥 步骤一：获取 MIT 开源源码仓

在您的电脑本地磁盘（建议选择剩余空间 ≥ 30 GB 的 SSD 分区）克隆主仓库并查阅 `LICENSE` 与 `THIRD_PARTY_NOTICES.md`：

```bash
git clone https://github.com/tan000tan/ai-video-factory.git
```
*目录记为 `<ROOT>`（例如放在某个英文/无空格路径下）。*

---

## 🧰 步骤二：准备模型权重与便携工具链

将以下组件放置于 `<ROOT>` 对应子目录下：

### 1. Wan2.1 T2V 1.3B 扩散模型（共 3 个文件，约 9.83 GB）
下载自 HuggingFace 官方重封装仓库（`Comfy-Org/Wan_2.1_ComfyUI_repackaged`，国内网络可使用 `hf-mirror.com` 配合断点续传工具）：
- `models/diffusion_models/wan2.1_t2v_1.3B_fp16.safetensors`（约 2.84 GB，阈值 `>= 2.5 GB`）
- `models/text_encoders/umt5_xxl_fp8_e4m3fn_scaled.safetensors`（约 6.74 GB，阈值 `>= 6.0 GB`）
- `models/vae/wan_2.1_vae.safetensors`（约 254 MB，阈值 `>= 200 MB`）

下载后请使用 `Get-FileHash <文件路径> -Algorithm SHA256` 与 HuggingFace 页面核对校验和。

### 2. ComfyUI Windows 便携版（v0.42.1）
- 从 GitHub `comfyanonymous/ComfyUI` Releases 下载 `ComfyUI_windows_portable_nvidia.7z`，核对 SHA256 后使用 7-Zip 解压至 `<ROOT>/tools/ComfyUI_windows_portable/`；
- 无需手工修改 `extra_model_paths.yaml`：运行时 `video_factory.py` 会在 `--temp-dir` 下自动生成隔离配置 `extra_model_paths.runtime.yaml` 并透传 `--extra-model-paths-config`、`--disable-assets`、`--user-directory`、`--temp-directory`，**绝不改写原包文件**；
- 确保包含 `python_embeded/python.exe`，且内置 `Pillow` 与 `numpy` 就绪；**生产脚本与测试集均已彻底剥离 PyAV (`av`) 依赖**。

### 3. FFmpeg 便携版（9.0.2 Essentials）
- 从 Gyan.dev 或 `GyanD/codexffmpeg` 下载 Windows essentials 压缩包，核对 SHA256 后解压至 `<ROOT>/tools/ffmpeg/`，确保包含 `bin/ffmpeg.exe` 与 `bin/ffprobe.exe`。

### 4. RIFE Vulkan 补帧工具（可选，用于 `enhance_final.py` 48fps 增强）
- 从 GitHub `nihui/rife-ncnn-vulkan` Releases 下载 `rife-ncnn-vulkan-20221029-windows.zip`；
- 解压至 `<ROOT>/tools/enhance/rife-ncnn-vulkan-20221029-windows/`，确保同时包含 `rife-ncnn-vulkan.exe` 与 `rife-v4.6/` 模型目录。

### 5. 开源中文字幕字体（推荐）
- 引擎优先探测本机静态开源字体 **`Noto Sans SC Bold`（`SIL OFL-1.1`）**；若未安装将回退系统字体并打印提示。

---

## 🚨 常见故障排查与快速自愈指南

### 1. “Python 命令未找到”或系统弹出微软应用商店
- **原因**：Windows 系统 PATH 中的 `python.exe` 只是 0 字节假桩。
- **解决**：统一使用 `<ROOT>/tools/ComfyUI_windows_portable/python_embeded/python.exe -B`。

### 2. `doctor` 报告 `models_ready: false` 或截断报错
- **原因**：模型下载中断，文件体积低于最低阈值。
- **解决**：核对 SHA256 后重新下载未完全下载的 `.safetensors` 文件。

### 3. 错误提示 `above the 129-frame limit`（超长镜头上限）
- **原因**：单镜头中文旁白折算音频时长 + `tail_padding`（默认 `0.25s`）后超过 V0.1 硬上限 **`129` 帧**（约 8.06 秒，规则 `4n+1`；软告警阈值 **`81` 帧** / ~5 秒）。
- **解决**：将该镜头旁白精简至 **22 字以内**或拆分为两个短镜头。

### 4. 显存溢出报错（`CUDA out of memory`）或耗时过长
- **原因**：`832x480 / 30 步` 下实测耗时约 **`6.0–7.9 秒/帧`**，8GB 显存需避免后台占用。
- **解决**：关闭高占显存程序；或在建项时降级为 `--resolution 640x368 --steps 20`，后接 `resume` 恢复。

### 5. 提示 `ComfyUI did not become ready within 180 seconds` 或权限冲突
- **解决**：引擎会自动加锁分配 `8188~8209` 空闲端口并传入独立目录隔离运行；如仍有残留进程冲突，请在任务管理器结束残留 `python.exe` 后重试。

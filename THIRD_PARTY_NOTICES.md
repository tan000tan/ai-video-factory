# 第三方组件许可证与合规声明（Third-Party Notices）

本项目（**ai-video-factory V0.1**）自身源码与纯文本 Skill 规格文件采用 **MIT License**（详见根目录 [LICENSE](LICENSE)）。

根据 **双轨分离分发原则（`OD-R2-02 = A`）**，本源码仓与纯 Markdown Skill 发行包**不捆绑、不再分发**任何第三方二进制可执行文件、嵌入式 Python 环境、GPL/LGPL 动态库、商业字体或模型权重。用户在本地自行部署运行时，各外部依赖组件均各自遵循其原始许可证：

---

## 一、外部运行引擎与媒体子进程（独立部署，非本仓捆绑）

| 组件 | 版本 | 许可证 | 使用与隔离方式及合规说明 |
| :--- | :--- | :--- | :--- |
| **ComfyUI** | 0.42.1 Portable | **GPL-3.0** | 作为本地独立 HTTP 服务（`127.0.0.1` 回环）运行，通过标准 REST API 通信，不与本仓代码静态/动态链接。 |
| **FFmpeg / FFprobe** | 9.0.2 Essentials | **GPL-3.0** | 仅通过外部独立 CLI 子进程（`subprocess`）调用 `ffmpeg.exe` / `ffprobe.exe` 处理音视频；已彻底移除 Python 进程内 PyAV (`av`) 依赖。 |
| **RIFE (`rife-ncnn-vulkan`)** | 20221029 | **MIT** | 可选独立光流插帧工具（`enhance_final.py` 子进程调用）；其随附 `ncnn`、`libwebp`、`stb`、`dirent`、`vcomp140.dll` 及 `rife-v4.6` 权重遵循各自原协议。 |

---

## 二、本地便携 Python 环境与第三方库（随 ComfyUI 便携包提供）

若您在本地使用 `tools/ComfyUI_windows_portable/python_embeded`，其内嵌组件许可及特别义务如下：

| 组件 | 版本示例 | 许可证与强制声明义务 |
| :--- | :--- | :--- |
| **Python 便携版** | 3.13.14 | PSF License + Microsoft Distributable Code 附加条款。 |
| **Pillow** | 12.3.0 | HPND License；内嵌 **FreeType 2.14.3**（适用 **FTL.TXT**，需保留致谢：*Portions of this software are copyright © 2024 The FreeType Project (www.freetype.org). All rights reserved.*）及 **IJG** JPEG 声明。 |
| **NumPy / SciPy** | 2.5.3 / 1.18.1 | BSD-3-Clause / CC0-1.0；Windows wheel 静态链接 OpenBLAS / `libgfortran`（**GPL-3.0-or-later WITH GCC-exception-3.1**）。 |
| **PyTorch & TorchVision** | 2.14.0+cu130 | BSD-3-Clause / LLVM-exception / BSL-1.0 / BSD-2-Clause；`torch/lib/` 内含 30+ 个 NVIDIA CUDA / cuDNN 专有二进制 DLL（受 NVIDIA EULA 约束，严禁随本仓再分发）。 |
| **pygit2** | 1.20.1 | **GPLv2 with linking exception**（存在于 ComfyUI 便携环境内，本仓脚本不直接导入或再分发）。 |
| **comfyui_frontend_package** | 1.55.18 | **METADATA 缺失 `License` 字段**（其分发包 `METADATA` 仅含 `Name`/`Version`，未声明许可；由 ComfyUI 官方便携包自带，本仓不导入亦不再分发）。 |
| **comfy_aimdo / embedded_docs** | — | GPL-3.0；`certifi` / `tqdm`：MPL-2.0。 |
| **历史遗留未接线目录 `tools/tts_kokoro/`** | — | 本机早期实验残留（**生产流程未接线使用**），内含 `phonemizer 3.4.0`（**GPL-3.0**）、`espeak-ng.dll`（上游 GPL-3.0+）及 `soundfile`（捆绑 **LGPL-2.1** `libsndfile` 等）。任何对外发行包均严禁包含该目录。 |

---

## 三、AI 模型权重与字体、语音组件

| 资源 | 来源与参考协议 | 说明 |
| :--- | :--- | :--- |
| **Wan2.1 T2V 1.3B & VAE** | Alibaba Wan / `Comfy-Org/Wan_2.1_ComfyUI_repackaged` | 参考 **Apache-2.0**；注：本地 `.safetensors` 文件头 `__metadata__` 未内嵌 `license` 字段，请以 HuggingFace 官方模型卡最新声明为准。 |
| **UMT5-XXL FP8 文本编码器** | Google Research (`google/umt5-xxl`) 量化重封装 | 参考 **Apache-2.0**；请保留 Google 原始模型溯源说明。 |
| **Noto Sans SC Bold（推荐开源字幕字体）** | Google / Adobe | **SIL Open Font License 1.1 (OFL-1.1)**。`video_factory.py` 与 `new_project.py` 优先探测本机静态 `Noto Sans SC` 字体以规避商业字体烧录风险。 |
| **微软雅黑 / 系统语音（Windows SAPI）** | Microsoft Windows OS | 当本机未安装开源静态字体时，脚本将回退使用系统字体（如 `msyhbd.ttc`）并打印提示；配音默认调用系统内置 `Microsoft Huihui Desktop`。字形像素硬烧录及系统 TTS 音频用于商业用途时，请用户自行核实 Microsoft Windows EULA 限制。 |

# 阶段 6：FFmpeg 便携安装报告

- 执行日期：2026-10-20
- 执行范围：仅项目目录内的便携安装与验证
- 状态：**已完成**
- 安装根目录：`D:\AI视频工厂\tools\ffmpeg`
- 本阶段未修改系统 PATH、注册表、驱动、页面文件或系统级软件。

## 1. 为什么需要 FFmpeg

阶段 5 已能使用 PyAV 完成配音、字幕绘制和 MP4 封装，但项目仍然缺少一个可直接调用、可独立验证的 FFmpeg/ffprobe 工具链。阶段 6 为后续多镜头拼接、媒体探测、兼容性检查和故障排查补齐这一基础工具。

## 2. 来源与完整性

| 项目 | 值 |
|---|---|
| 提供方 | Gyan.dev（Windows FFmpeg 常用构建） |
| 下载地址 | `https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip` |
| 下载文件 | `D:\AI视频工厂\temp\stage6_ffmpeg_20261020_1215\ffmpeg-release-essentials.zip` |
| 文件大小 | `114,768,076` 字节 |
| SHA-256 | `60f4679a927f4a50ac1a08da847b64b7fcb448a4d3a2131c8906d1c353a3413f` |
| 校验结果 | 下载后与提供方公布的 SHA-256 一致，校验通过后才解压 |

下载由本机 Python 3.13 标准库脚本完成；未使用第三方下载器。脚本位置：

`D:\AI视频工厂\temp\stage6_ffmpeg_20261020_1215\download_ffmpeg.py`

## 3. 解压与安装位置

- 解压工具：`C:\Windows\System32\tar.exe`（bsdtar/libarchive）。
- 未安装 7-Zip 或其他解压软件。
- 解压目标：`D:\AI视频工厂\tools\ffmpeg\ffmpeg-9.0.2-essentials_build`
- 可执行文件：
  - `D:\AI视频工厂\tools\ffmpeg\ffmpeg-9.0.2-essentials_build\bin\ffmpeg.exe`（`105,423,872` 字节）
  - `D:\AI视频工厂\tools\ffmpeg\ffmpeg-9.0.2-essentials_build\bin\ffprobe.exe`（`105,221,120` 字节）
- 许可证：GPLv3；随包 `LICENSE`（`35,147` 字节）保留在原目录。
- 安装清单：`D:\AI视频工厂\tools\ffmpeg\INSTALL_MANIFEST.json`

## 4. 验证结果

### 4.1 版本

```text
ffmpeg version 9.0.2-essentials_build-www.gyan.dev
ffprobe version 9.0.2-essentials_build-www.gyan.dev
```

### 4.2 编码器

已确认存在：

- `libx264`（H.264 软件编码）
- `aac`（AAC 音频编码）

本阶段没有测试 NVENC 或其他硬件编码路径，因此不能宣称硬件编码可用。

### 4.3 媒体解码

使用 FFmpeg 对阶段 5 成片和阶段 7 双镜头成片执行完整解码：

```text
ffmpeg -v error -i <final.mp4> -f null -
```

退出码为 `0`，未产生解码错误。该检查证明文件可被 FFmpeg 完整读取，不等同于对所有播放器的兼容性测试。

### 4.4 探测

`ffprobe` 可正常读取阶段 7 成片的视频流、音频流、时长、帧数和时间基；详细数据见阶段 7 报告。

## 5. 边界与风险

- 未把 FFmpeg 加入系统 PATH；流水线通过绝对路径或项目内自动发现来调用。
- 未修改注册表、环境变量、驱动或页面文件。
- 使用的是 Gyan.dev 的第三方 Windows 构建，不是 FFmpeg 官方直接发布的二进制；构建来源、版本和 SHA-256 已记录。
- GPLv3 构建在再分发或商业分发时可能带来许可证义务；本阶段仅在本机项目内使用，未作法律结论。
- 未删除下载压缩包和临时文件；保留用于审计，后续可在明确批准后清理。

## 6. 结论

FFmpeg 9.0.2 已以**项目内便携方式**安装并通过版本、编码器、解码和探测验证。阶段 6 完成；未发生系统级安装或配置修改。

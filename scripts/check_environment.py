#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""AI 视频工厂 — 第一阶段只读环境检查。

约束：
- 仅使用 Python 标准库；
- 不访问互联网；
- 不安装/升级/卸载任何软件或包；
- 不创建、修改、删除、移动任何文件；
- 不修改注册表、系统环境变量、PATH、驱动或页面文件；
- 不读取、输出或记录 API Key、Token、密码等凭据；
- 默认只把结果打印到终端，可选 --json 仍只打印到终端。

本脚本会调用本机只读命令（如 nvidia-smi、git --version、ffmpeg -version）
来读取环境信息；这些命令不会安装软件或下载文件。
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import shutil
import struct
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any


def get_project_root(cli_root: str | None = None) -> Path:
    if cli_root:
        p = Path(cli_root).expanduser().resolve()
        if not p.is_dir():
            raise FileNotFoundError(f"指定的 --root 目录不存在: {cli_root}")
        return p
    env_val = os.environ.get("AI_VIDEO_FACTORY_ROOT")
    if env_val and env_val.strip():
        p = Path(env_val.strip()).expanduser().resolve()
        if not p.is_dir():
            raise FileNotFoundError(f"AI_VIDEO_FACTORY_ROOT 目录不存在: {env_val}")
        return p
    return Path(__file__).resolve().parent.parent


def setup_paths(cli_root: str | None = None) -> Path:
    global PROJECT_ROOT, EXPECTED_DIRS, EXPECTED_FILES
    PROJECT_ROOT = get_project_root(cli_root)
    EXPECTED_DIRS = [
        PROJECT_ROOT,
        PROJECT_ROOT / "config",
        PROJECT_ROOT / "config" / "prompts",
        PROJECT_ROOT / "scripts",
        PROJECT_ROOT / "projects",
        PROJECT_ROOT / "models",
        PROJECT_ROOT / "output",
        PROJECT_ROOT / "logs",
        PROJECT_ROOT / "temp",
    ]
    EXPECTED_FILES = [
        PROJECT_ROOT / "README.md",
        PROJECT_ROOT / "config" / "settings.example.json",
        PROJECT_ROOT / "config" / "prompts" / "剧情拆分模板.md",
        PROJECT_ROOT / "config" / "prompts" / "分镜生成模板.md",
        PROJECT_ROOT / "scripts" / "check_environment.py",
    ]
    return PROJECT_ROOT


PROJECT_ROOT = get_project_root()
TIMEOUT_SECONDS = 10
EXPECTED_DIRS: list[Path] = []
EXPECTED_FILES: list[Path] = []
setup_paths()


def _resolve_command(command: list[str]) -> list[str] | None:
    """把命令解析为可执行路径；.cmd/.bat 通过 cmd.exe 调用。"""
    if not command:
        return None
    first = command[0]
    if os.path.isabs(first):
        path = first
    else:
        path = shutil.which(first)
    if not path:
        return None
    suffix = Path(path).suffix.lower()
    if suffix in {".cmd", ".bat"}:
        return ["cmd.exe", "/c", path, *command[1:]]
    return [path, *command[1:]]


def run_cmd(command: list[str], timeout: int = TIMEOUT_SECONDS) -> dict[str, Any]:
    """执行只读命令，返回 ok/output/error；不抛异常给调用方。"""
    resolved = _resolve_command(command)
    if resolved is None:
        return {"ok": False, "output": "", "error": f"未找到命令: {command[0]}"}
    try:
        proc = subprocess.run(
            resolved,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            shell=False,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "output": "", "error": f"超时 {timeout}s"}
    except OSError as exc:
        return {"ok": False, "output": "", "error": str(exc)}
    output = ((proc.stdout or "") + (proc.stderr or "")).strip()
    if proc.returncode == 0:
        return {"ok": True, "output": output, "error": None}
    return {"ok": False, "output": output, "error": f"退出码 {proc.returncode}"}


def _first_line(text: str) -> str | None:
    for line in text.splitlines():
        line = line.strip()
        if line:
            return line
    return None


def _fmt_bytes(value: int | None) -> str:
    if value is None:
        return "未知"
    units = ["B", "KiB", "MiB", "GiB", "TiB"]
    size = float(value)
    for unit in units:
        if size < 1024 or unit == units[-1]:
            return f"{size:.2f} {unit}"
        size /= 1024
    return f"{value} B"


def check_os() -> dict[str, Any]:
    info: dict[str, Any] = {
        "system": platform.system(),
        "release": platform.release(),
        "version": platform.version(),
        "machine": platform.machine(),
        "platform": platform.platform(),
        "product_name": None,
        "display_version": None,
        "current_build": None,
        "ubr": None,
    }
    if platform.system() != "Windows":
        return info
    try:
        import winreg  # type: ignore

        key_path = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion"
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key_path) as key:
            for value_name, field in (
                ("ProductName", "product_name"),
                ("DisplayVersion", "display_version"),
                ("CurrentBuild", "current_build"),
                ("UBR", "ubr"),
            ):
                try:
                    value, _ = winreg.QueryValueEx(key, value_name)
                    info[field] = str(value)
                except OSError:
                    pass
    except (ImportError, OSError):
        pass
    return info


def check_python() -> dict[str, Any]:
    path_python = None
    path_note = ""
    path_usable = False
    for name in ("python", "python3"):
        candidate = shutil.which(name)
        if not candidate:
            continue
        path_python = candidate
        try:
            size = Path(candidate).stat().st_size
        except OSError:
            size = -1
        if "windowsapps" in candidate.lower() and size == 0:
            path_note = "PATH 中为 WindowsApps 0 字节 reparse stub，不可用"
        elif size == 0:
            path_note = "PATH 中为 0 字节文件，不可用"
        else:
            path_usable = True
            path_note = "PATH 中存在解释器；本脚本未执行它"
        break
    if not path_python:
        path_note = "PATH 中未找到 python/python3"
    return {
        "running_executable": sys.executable,
        "running_version": platform.python_version(),
        "implementation": platform.python_implementation(),
        "bits": struct.calcsize("P") * 8,
        "in_virtualenv": sys.prefix != sys.base_prefix,
        "path_python": path_python,
        "path_python_usable": path_usable,
        "path_python_note": path_note,
    }


def check_project() -> dict[str, Any]:
    root_exists = PROJECT_ROOT.exists()
    dirs = []
    for path in EXPECTED_DIRS:
        dirs.append({"path": str(path), "exists": path.is_dir()})
    files = []
    for path in EXPECTED_FILES:
        entry: dict[str, Any] = {
            "path": str(path),
            "exists": path.is_file(),
            "size_bytes": None,
        }
        if path.is_file():
            try:
                entry["size_bytes"] = path.stat().st_size
            except OSError:
                pass
        files.append(entry)
    anchor_path = Path(PROJECT_ROOT.drive + "\\") if PROJECT_ROOT.drive else Path(PROJECT_ROOT.anchor or "/")
    try:
        writable = os.access(PROJECT_ROOT if root_exists else anchor_path, os.W_OK)
    except OSError:
        writable = None
    return {
        "root": str(PROJECT_ROOT),
        "root_exists": root_exists,
        "writable_advisory": writable,
        "dirs": dirs,
        "files": files,
    }


def check_disk() -> dict[str, Any]:
    disk_target = Path(PROJECT_ROOT.drive + "\\") if PROJECT_ROOT.drive else PROJECT_ROOT
    try:
        usage = shutil.disk_usage(disk_target)
        return {
            "drive": str(disk_target),
            "total_bytes": usage.total,
            "used_bytes": usage.used,
            "free_bytes": usage.free,
            "error": None,
        }
    except OSError as exc:
        return {
            "drive": str(disk_target),
            "total_bytes": None,
            "used_bytes": None,
            "free_bytes": None,
            "error": str(exc),
        }


def check_gpu() -> dict[str, Any]:
    info: dict[str, Any] = {
        "available": False,
        "nvidia_smi_ok": False,
        "path": None,
        "gpus": [],
        "cuda_version": None,
        "torch_cuda_available": False,
        "torch_version": None,
        "torch_cuda_build": None,
        "torch_device_count": 0,
        "torch_device_name": None,
        "torch_error": None,
        "error": None,
    }
    path = shutil.which("nvidia-smi")
    if not path:
        candidate = Path(r"C:\Windows\System32\nvidia-smi.exe")
        if candidate.exists():
            path = str(candidate)
    info["path"] = path
    if not path:
        info["error"] = "未找到 nvidia-smi"
    else:
        query = [
            path,
            "--query-gpu=name,memory.total,memory.used,driver_version,temperature.gpu",
            "--format=csv,noheader,nounits",
        ]
        result = run_cmd(query)
        if result["ok"]:
            info["nvidia_smi_ok"] = True
            for line in result["output"].splitlines():
                parts = [part.strip() for part in line.split(",")]
                if len(parts) >= 5:
                    info["gpus"].append(
                        {
                            "name": parts[0],
                            "memory_total_mib": parts[1],
                            "memory_used_mib": parts[2],
                            "driver_version": parts[3],
                            "temperature_c": parts[4],
                        }
                    )
        else:
            info["error"] = result["error"]

        full = run_cmd([path])
        if full["ok"]:
            match = re.search(r"CUDA Version:\s*([0-9.]+)", full["output"])
            if match:
                info["cuda_version"] = match.group(1)

    emb_py = PROJECT_ROOT / "tools" / "ComfyUI_windows_portable" / "python_embeded" / "python.exe"
    probe_py = emb_py if (emb_py.is_file() and emb_py.stat().st_size > 1024) else Path(sys.executable)
    cuda_code = (
        "import json, torch; "
        "ok = bool(torch.cuda.is_available()); "
        "cnt = int(torch.cuda.device_count()) if ok else 0; "
        "print(json.dumps({'torch_version': getattr(torch, '__version__', None), "
        "'cuda_build': getattr(getattr(torch, 'version', None), 'cuda', None), "
        "'cuda_available': ok, 'device_count': cnt, "
        "'device_name': torch.cuda.get_device_name(0) if (ok and cnt > 0) else None}))"
    )
    cuda_res = run_cmd([str(probe_py), "-B", "-c", cuda_code], timeout=20)
    if cuda_res["ok"]:
        try:
            parsed = json.loads((cuda_res["output"] or "").splitlines()[-1])
            info["torch_cuda_available"] = bool(parsed.get("cuda_available"))
            info["torch_version"] = parsed.get("torch_version")
            info["torch_cuda_build"] = parsed.get("cuda_build")
            info["torch_device_count"] = int(parsed.get("device_count") or 0)
            info["torch_device_name"] = parsed.get("device_name")
        except (ValueError, IndexError) as exc:
            info["torch_error"] = f"CUDA 探测解析失败: {exc}"
    else:
        info["torch_error"] = cuda_res["error"]

    info["available"] = bool(info["nvidia_smi_ok"] and info["torch_cuda_available"] and info["torch_device_count"] > 0)
    if info["nvidia_smi_ok"] and not info["torch_cuda_available"] and not info["error"]:
        info["error"] = "nvidia-smi 正常，但 PyTorch CUDA 不可用"
    return info


def read_json_object(path: Path) -> dict[str, Any] | None:
    try:
        with path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def check_vscode() -> dict[str, Any]:
    candidates = [
        Path.home()
        / "AppData"
        / "Local"
        / "Programs"
        / "Microsoft VS Code"
        / "resources"
        / "app"
        / "product.json",
        Path(r"C:\Program Files\Microsoft VS Code\resources\app\product.json"),
        Path(r"C:\Program Files (x86)\Microsoft VS Code\resources\app\product.json"),
    ]
    for path in candidates:
        if path.is_file():
            data = read_json_object(path) or {}
            install_dir = path.parent.parent.parent
            return {
                "available": True,
                "path": str(install_dir),
                "version": data.get("version"),
                "note": "从 product.json 读取，未启动 VS Code",
            }
    code_cmd = shutil.which("code")
    if code_cmd:
        result = run_cmd(["code", "--version"])
        version = _first_line(result["output"]) if result["ok"] else None
        note = "通过 code --version 读取，未启动 GUI"
        if not result["ok"]:
            note = f"找到 code 命令，但读取版本失败: {result['error']}"
        return {
            "available": True,
            "path": code_cmd,
            "version": version,
            "note": note,
        }
    return {"available": False, "path": None, "version": None, "note": "未找到"}


def check_idea() -> dict[str, Any]:
    candidates: list[Path] = []
    drive_root = Path(PROJECT_ROOT.drive + "\\") if PROJECT_ROOT.drive else Path(PROJECT_ROOT.anchor or "/")
    idea_base = drive_root / "IDEA"
    if idea_base.is_dir():
        try:
            candidates.extend(sorted(idea_base.glob("*/product-info.json")))
        except OSError:
            pass
    program_files = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
    candidates.append(program_files / "JetBrains" / "IntelliJ IDEA" / "product-info.json")
    for path in candidates:
        if path.is_file():
            data = read_json_object(path) or {}
            return {
                "available": True,
                "path": str(path.parent),
                "version": data.get("version"),
                "build": data.get("buildNumber"),
                "note": "从 product-info.json 读取，未启动 IDEA",
            }
    return {
        "available": False,
        "path": None,
        "version": None,
        "build": None,
        "note": "未找到",
    }


def check_comfyui() -> dict[str, Any]:
    drive_root = Path(PROJECT_ROOT.drive + "\\") if PROJECT_ROOT.drive else Path(PROJECT_ROOT.anchor or "/")
    candidates = [
        PROJECT_ROOT / "ComfyUI",
        PROJECT_ROOT / "tools" / "ComfyUI_windows_portable" / "ComfyUI",
        drive_root / "ComfyUI",
        drive_root / "AI" / "ComfyUI",
        Path.home() / "ComfyUI",
    ]
    found: list[str] = []
    for path in candidates:
        if path.is_dir() and str(path) not in found:
            found.append(str(path))
    for base in (PROJECT_ROOT, drive_root):
        try:
            if base.is_dir():
                for child in base.iterdir():
                    if (
                        child.is_dir()
                        and "comfyui" in child.name.lower()
                        and str(child) not in found
                    ):
                        found.append(str(child))
        except OSError:
            pass
    return {
        "available": bool(found),
        "paths": found,
        "note": "仅检查项目目录与当前磁盘顶层，未做全盘扫描",
    }


def check_tools(python_info: dict[str, Any]) -> list[dict[str, Any]]:
    tools: list[dict[str, Any]] = [
        {
            "name": "Python (PATH)",
            "available": python_info["path_python_usable"],
            "path": python_info["path_python"],
            "version": None,
            "note": python_info["path_python_note"],
        }
    ]
    commands = [
        ("Git", "git", ["git", "--version"]),
        ("FFmpeg", "ffmpeg", ["ffmpeg", "-version"]),
        ("ffprobe", "ffprobe", ["ffprobe", "-version"]),
        ("Node.js", "node", ["node", "--version"]),
        ("pnpm", "pnpm", ["pnpm", "--version"]),
    ]
    for display_name, executable, command in commands:
        path = None
        note = ""
        resolved_cmd = command
        if executable in ("ffmpeg", "ffprobe"):
            tools_ffmpeg = PROJECT_ROOT / "tools" / "ffmpeg"
            local_bins = sorted(tools_ffmpeg.glob(f"**/{executable}.exe")) if tools_ffmpeg.is_dir() else []
            if local_bins:
                path = str(local_bins[0])
                resolved_cmd = [path, *command[1:]]
                note = "使用项目便携工具目录"
        if not path:
            path = shutil.which(executable)
        entry: dict[str, Any] = {
            "name": display_name,
            "available": bool(path),
            "path": path,
            "version": None,
            "note": note,
        }
        if path:
            result = run_cmd(resolved_cmd)
            if result["ok"]:
                entry["version"] = _first_line(result["output"])
            else:
                entry["note"] = f"无法读取版本: {result['error']}"
        tools.append(entry)

    vscode = check_vscode()
    tools.append(
        {
            "name": "VS Code",
            "available": vscode["available"],
            "path": vscode["path"],
            "version": vscode["version"],
            "note": vscode["note"],
        }
    )

    idea = check_idea()
    tools.append(
        {
            "name": "IntelliJ IDEA",
            "available": idea["available"],
            "path": idea["path"],
            "version": idea["version"],
            "note": idea["note"],
        }
    )

    comfyui = check_comfyui()
    tools.append(
        {
            "name": "ComfyUI",
            "available": comfyui["available"],
            "path": ", ".join(comfyui["paths"]) if comfyui["paths"] else None,
            "version": None,
            "note": comfyui["note"],
        }
    )
    return tools


def _status(available: bool) -> str:
    return "OK" if available else "MISSING"


def _redact_string(text: str) -> str:
    home = str(Path.home())
    if home:
        text = re.sub(re.escape(home), "<USER_HOME>", text, flags=re.IGNORECASE)
    for env_name in ("USERNAME", "USER"):
        uname = os.environ.get(env_name, "").strip()
        if uname and len(uname) >= 2:
            text = re.sub(
                rf"([\\/]){re.escape(uname)}([\\/]|$)",
                r"\g<1><USER>\g<2>",
                text,
                flags=re.IGNORECASE,
            )
    return text


def _redact_value(val: Any) -> Any:
    if isinstance(val, str):
        return _redact_string(val)
    if isinstance(val, list):
        return [_redact_value(v) for v in val]
    if isinstance(val, dict):
        return {k: _redact_value(v) for k, v in val.items()}
    return val


def print_human(result: dict[str, Any]) -> None:
    os_info = result["os"]
    python_info = result["python"]
    project = result["project"]
    disk = result["disk"]
    gpu = result["gpu"]

    print("=" * 72)
    print("AI 视频工厂 — 第一阶段只读环境检查")
    print("=" * 72)
    print(f"生成时间: {result['generated_at']}")
    print()

    print("[系统]")
    print(
        f"  {os_info['system']} {os_info['release']} "
        f"build={os_info['version']} arch={os_info['machine']}"
    )
    if os_info.get("product_name"):
        print(f"  产品名: {os_info['product_name']}")
    if os_info.get("display_version"):
        print(f"  显示版本: {os_info['display_version']}")
    if os_info.get("current_build"):
        ubr = f".{os_info['ubr']}" if os_info.get("ubr") else ""
        print(f"  当前构建: {os_info['current_build']}{ubr}")
    print(f"  Python（运行本脚本）: {python_info['running_version']} "
          f"{python_info['bits']}-bit ({python_info['running_executable']})")
    print(f"  虚拟环境: {'是' if python_info['in_virtualenv'] else '否'}")
    print(f"  PATH Python: {python_info['path_python'] or '未找到'} "
          f"({python_info['path_python_note']})")
    print()

    print("[项目目录]")
    print(f"  根目录: {project['root']} 存在={project['root_exists']}")
    print(f"  可写性（建议性，未实际写测试）: {project['writable_advisory']}")
    for item in project["dirs"]:
        print(f"  {'OK' if item['exists'] else 'MISSING':7} {item['path']}")
    for item in project["files"]:
        size = f" ({item['size_bytes']} bytes)" if item["size_bytes"] is not None else ""
        print(f"  {'OK' if item['exists'] else 'MISSING':7} {item['path']}{size}")
    print()

    print(f"[磁盘 {disk.get('drive') or '当前盘'}]")
    if disk["error"]:
        print(f"  读取失败: {disk['error']}")
    else:
        print(f"  总空间: {_fmt_bytes(disk['total_bytes'])}")
        print(f"  已用:   {_fmt_bytes(disk['used_bytes'])}")
        print(f"  剩余:   {_fmt_bytes(disk['free_bytes'])}")
    print()

    print("[GPU]")
    print(f"  nvidia-smi: {gpu['path'] or '未找到'}")
    if gpu["error"]:
        print(f"  状态: {gpu['error']}")
    for gpu_info in gpu["gpus"]:
        print(f"  型号: {gpu_info['name']}")
        print(f"  显存: {gpu_info['memory_total_mib']} MiB "
              f"(已用 {gpu_info['memory_used_mib']} MiB)")
        print(f"  驱动: {gpu_info['driver_version']}  温度: {gpu_info['temperature_c']} C")
    if gpu["cuda_version"]:
        print(f"  CUDA Version: {gpu['cuda_version']}（来自 nvidia-smi，非 Toolkit 安装）")
    print(f"  PyTorch CUDA 可用: {gpu.get('torch_cuda_available')} "
          f"(torch={gpu.get('torch_version')}, build={gpu.get('torch_cuda_build')}, "
          f"devices={gpu.get('torch_device_count')})")
    if gpu.get("torch_error"):
        print(f"  PyTorch 探测异常: {gpu['torch_error']}")
    print()

    print("[开发工具]")
    for tool in result["tools"]:
        line = f"  {_status(tool['available']):7} {tool['name']}: {tool['path'] or '未找到'}"
        if tool["version"]:
            line += f"  version={tool['version']}"
        if tool["note"]:
            line += f"  [{tool['note']}]"
        print(line)
    print()

    print("[说明]")
    print("  本脚本只读：不写文件、不联网、不安装依赖、不修改系统设置。")
    print("  缺失项不会自动安装；后续安装需另行批准。")
    print("  未读取或输出任何 API Key、Token、密码。")
    print("=" * 72)


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    parser = argparse.ArgumentParser(
        description="AI 视频工厂第一阶段只读环境检查（仅标准库，不联网，不写文件）"
    )
    parser.add_argument(
        "--root",
        default=None,
        help="项目根目录（覆盖 AI_VIDEO_FACTORY_ROOT）",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="以 JSON 打印到终端；不会写入文件",
    )
    parser.add_argument(
        "--no-redact",
        action="store_true",
        help="禁用路径中的用户名脱敏（默认自动脱敏用户目录以保护隐私）",
    )
    args = parser.parse_args(argv)
    if args.root:
        setup_paths(args.root)

    python_info = check_python()
    result: dict[str, Any] = {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "read_only": True,
        "os": check_os(),
        "python": python_info,
        "project": check_project(),
        "disk": check_disk(),
        "gpu": check_gpu(),
        "tools": check_tools(python_info),
    }
    if not args.no_redact:
        result = _redact_value(result)

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
    else:
        print_human(result)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\n已中断。", file=sys.stderr)
        raise SystemExit(130)
    except Exception as exc:  # 最后兜底：不隐藏错误，但不安装/写入任何东西
        print(f"检查脚本发生未预期错误: {exc}", file=sys.stderr)
        raise SystemExit(1)

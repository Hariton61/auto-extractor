#!/usr/bin/env python3
"""
app_adapter.py — 7zz 路径适配层

职责：按优先级找到最优的 7zz / 7z 可执行文件路径。

查找优先级：
  1. macOS App 内置:  Auto Extractor.app/Contents/Resources/bin/7zz
  2. 源码开发模式:     resources/bin/7zz (相对于本脚本目录)
  3. 系统 PATH:        7zz → 7z → 7za
  4. 常见安装路径:     /opt/homebrew/bin/7zz, /usr/local/bin/7z 等

用法：
  from app_adapter import find_7zz_path
  seven_z = find_7zz_path()

  # 命令行
  python app_adapter.py
"""

import os
import shutil
import sys
from pathlib import Path

# 常用 7z 二进制文件名，按优先级排列
_BINARY_NAMES = ["7zz", "7z", "7za"]

# 常见系统安装路径
_COMMON_PATHS = [
    "/opt/homebrew/bin",
    "/usr/local/bin",
    "/usr/bin",
]


def _is_running_in_app_bundle() -> bool:
    """检测是否在 macOS .app bundle 中运行（py2app 打包后）。"""
    # py2app 打包后，sys.executable 通常在 .app/Contents/MacOS/ 下
    exe = Path(sys.executable)
    # 典型路径: Auto Extractor.app/Contents/MacOS/python
    parts = exe.parts
    for i, part in enumerate(parts):
        if part.endswith(".app") and i + 1 < len(parts) and parts[i + 1] == "Contents":
            return True
    return False


def _get_app_bundle_path() -> Path | None:
    """获取 .app bundle 根目录（如不适用返回 None）。"""
    exe = Path(sys.executable)
    parts = exe.parts
    for i, part in enumerate(parts):
        if part.endswith(".app") and i + 1 < len(parts) and parts[i + 1] == "Contents":
            return Path(*parts[: i + 1])
    return None


def _find_bundled_7zz() -> str | None:
    """在 .app bundle 中查找 7zz。

    支持以下路径:
      - Contents/Resources/bin/          (py2app, 手动复制)
      - Contents/Frameworks/Resources/bin/ (PyInstaller onedir)
    """
    bundle = _get_app_bundle_path()
    if bundle is None:
        return None
    _contents = bundle / "Contents"
    search_paths = [
        _contents / "Resources" / "bin",
        _contents / "Frameworks" / "Resources" / "bin",
    ]
    for base in search_paths:
        for name in _BINARY_NAMES:
            candidate = base / name
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate)
            if candidate.is_file():
                return str(candidate)
    return None


def _find_dev_7zz() -> str | None:
    """在源码开发模式下查找 resources/bin/7zz（相对于本脚本所在目录）。"""
    script_dir = Path(__file__).resolve().parent
    for name in _BINARY_NAMES:
        candidate = script_dir / "resources" / "bin" / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
        if candidate.is_file():
            return str(candidate)
    return None


def _find_system_7zz() -> str | None:
    """在系统 PATH 和常见安装路径中查找 7zz/7z/7za。"""
    for name in _BINARY_NAMES:
        found = shutil.which(name)
        if found:
            return found

    for base in _COMMON_PATHS:
        for name in _BINARY_NAMES:
            candidate = Path(base) / name
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate)

    return None


def find_7zz_path() -> str:
    """
    返回最优的 7zz / 7z 可执行文件路径。

    查找优先级:
      1. .app bundle 内置
      2. 源码开发模式 resources/bin/
      3. 系统 PATH
      4. 常见安装路径

    Raises:
      FileNotFoundError: 所有位置都找不到
    """
    path = _find_bundled_7zz()
    if path:
        return path

    path = _find_dev_7zz()
    if path:
        return path

    path = _find_system_7zz()
    if path:
        return path

    raise FileNotFoundError(
        "找不到 7zz / 7z / 7za。请:\n"
        "  - 将 7zz 放入 resources/bin/ 目录\n"
        "  - 或通过 brew install p7zip 安装\n"
        "  - 或使用 --7z 显式指定路径"
    )


def check_7zz_executable(path: str) -> dict:
    """
    检查 7zz 路径是否可用。返回诊断信息字典。

    返回:
      {"ok": bool, "path": str, "issue": str | None}
    """
    p = Path(path)
    if not p.exists():
        return {"ok": False, "path": path, "issue": "文件不存在"}
    if not p.is_file():
        return {"ok": False, "path": path, "issue": "不是普通文件"}
    if not os.access(p, os.X_OK):
        return {"ok": False, "path": path, "issue": "没有可执行权限，请运行: chmod +x " + str(p)}
    return {"ok": True, "path": path, "issue": None}


# ── 命令行入口 ──────────────────────────────────────────────────────────────


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="7zz 路径适配器 — 查找最优 7z 可执行文件")
    parser.add_argument("--json", action="store_true", help="以 JSON 格式输出诊断信息")
    args = parser.parse_args()

    try:
        _path = find_7zz_path()
    except FileNotFoundError as e:
        if args.json:
            import json

            print(json.dumps({"ok": False, "path": None, "issue": str(e)}))
        else:
            print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)

    diag = check_7zz_executable(_path)

    if args.json:
        import json

        print(json.dumps(diag))
    else:
        print(diag["path"])
        if diag["issue"]:
            print(f"WARNING: {diag['issue']}", file=sys.stderr)

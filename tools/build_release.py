#!/usr/bin/env python3
"""构建 MC Link 发布包。

用法:
    python tools/build_release.py            # 生成 dist/mc-link-v<版本>.zip 与 .sha256
    python tools/build_release.py --list     # 只列出将被打包的文件

打包内容为干净的源码发行版：排除运行时数据 data/、打包产物 dist/、缓存与 __pycache__。
"""

from __future__ import annotations

import argparse
import hashlib
import re
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIST = ROOT / "dist"
TOP = "mc-link"

# 不需要进入发布包的顶层目录 / 文件
EXCLUDE_DIRS = {"data", "dist", "tools", ".git", ".workbuddy", "__pycache__", ".venv", "venv"}
EXCLUDE_FILES = {".DS_Store", "Thumbs.db", "desktop.ini"}
EXCLUDE_SUFFIXES = {".pyc", ".pyo", ".log", ".tmp"}
EXECUTABLE = {"mc_link.py", "run.bat"}


def read_version() -> str:
    text = (ROOT / "mclink" / "__init__.py").read_text(encoding="utf-8")
    m = re.search(r'__version__\s*=\s*"([^"]+)"', text)
    if not m:
        raise SystemExit("未能从 mclink/__init__.py 读取版本号")
    return m.group(1)


def collect_files() -> list[tuple[Path, Path]]:
    """返回 [(绝对路径, 包内相对路径)]，顺序稳定。"""
    items: list[tuple[Path, Path]] = []
    for p in sorted(ROOT.rglob("*")):
        rel = p.relative_to(ROOT)
        if not p.is_file():
            continue
        if any(part in EXCLUDE_DIRS for part in rel.parts[:-1]):
            continue
        if rel.name in EXCLUDE_FILES:
            continue
        # docs/testing/relay.log 是实测原始数据，需随报告一起打包
        if p.suffix.lower() in EXCLUDE_SUFFIXES and rel.as_posix() != "docs/testing/relay.log":
            continue
        items.append((p, rel))
    items.sort(key=lambda x: x[1].as_posix())
    return items


def build() -> Path:
    version = read_version()
    files = collect_files()
    DIST.mkdir(exist_ok=True)
    zip_path = DIST / f"mc-link-v{version}.zip"
    sha_path = DIST / f"mc-link-v{version}.zip.sha256"

    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        # data/ 不入包，由程序首次运行时自动创建
        for abs_path, rel in files:
            arcname = f"{TOP}/{rel.as_posix()}"
            info = zipfile.ZipInfo.from_file(abs_path, arcname)
            info.compress_type = zipfile.ZIP_DEFLATED
            mode = 0o755 if rel.name in EXECUTABLE else 0o644
            info.external_attr = (0o100000 | mode) << 16
            with open(abs_path, "rb") as f:
                zf.writestr(info, f.read())

    digest = hashlib.sha256(zip_path.read_bytes()).hexdigest()
    sha_path.write_text(f"{digest}  {zip_path.name}\n", encoding="utf-8")

    size_mb = zip_path.stat().st_size / 1024 / 1024
    print(f"已生成: {zip_path}  ({size_mb:.2f} MB, {len(files)} 个文件)")
    print(f"SHA256: {digest}")
    return zip_path


def main() -> None:
    parser = argparse.ArgumentParser(description="构建 MC Link 发布包")
    parser.add_argument("--list", action="store_true", help="只列出将打包的文件")
    args = parser.parse_args()
    if args.list:
        for _, rel in collect_files():
            print(rel.as_posix())
        return
    build()


if __name__ == "__main__":
    sys.exit(main())

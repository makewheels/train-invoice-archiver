#!/usr/bin/env python3
"""构建函数计算代码包（纯 Python，无平台相关二进制）。

用法：python3 scripts/build_pkg.py
产物：build/train-invoice-archiver.zip
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT / "build"

# aiohttp 只被异步客户端使用，同步调用下改为可选，省掉 10MB 依赖
AIOHTTP_OPTIONAL = '''try:
    import aiohttp
    from aiohttp import ClientTimeout
except ImportError:  # 同步客户端不需要 aiohttp
    aiohttp = None

    class ClientTimeout(object):
        def __init__(self, *a, **kw):
            pass
'''


def build(output_dir: Path = BUILD) -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    zip_path = output_dir / "train-invoice-archiver.zip"
    with tempfile.TemporaryDirectory(prefix="train-invoice-build-") as directory:
        _build_package(Path(directory), zip_path)
    size = zip_path.stat().st_size / 1024 / 1024
    print(f"built {zip_path} ({size:.1f} MiB)")
    return zip_path


def _build_package(package: Path, zip_path: Path) -> None:
    subprocess.run(
        ["uv", "pip", "install", "-q", "--link-mode", "hardlink",
         "--python", sys.executable, "--target", str(package),
         "-r", str(ROOT / "fc" / "requirements.txt")],
        check=True,
    )

    # 1) 删掉所有平台相关二进制：改用纯 Python 回退
    for pattern in ("*.so", "*.pyd", "*.dylib", "*.dll"):
        for path in package.rglob(pattern):
            path.unlink()

    # 2) 去掉用不到的重依赖（numpy 仅搜索/向量场景使用）
    for rel in ("numpy", "tablestore/ots_sdk", "tablestore/native", "crc32c"):
        shutil.rmtree(package / rel, ignore_errors=True)
    for dist in package.glob("*.dist-info"):
        shutil.rmtree(dist, ignore_errors=True)
    for cache in list(package.rglob("__pycache__")):
        shutil.rmtree(cache, ignore_errors=True)

    # 3) 纯 Python CRC32C
    (package / "crc32c.py").unlink(missing_ok=True)
    shutil.copy(ROOT / "vendor" / "crc32c.py", package / "crc32c.py")

    # 4) aiohttp 改为可选
    conn = package / "tablestore" / "connection.py"
    source = conn.read_text()
    patched, n = re.subn(r"import aiohttp\nfrom aiohttp import ClientTimeout\n",
                         AIOHTTP_OPTIONAL, source, count=1)
    if n != 1:
        raise SystemExit("tablestore/connection.py 结构与预期不符，patch 失败")
    conn.unlink()  # 避免修改 uv 缓存中的硬链接源文件。
    conn.write_text(patched)

    # 5) 入口
    shutil.copy(ROOT / "fc" / "index.py", package / "index.py")

    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(package.rglob("*")):
            if path.is_file():
                zf.write(path, path.relative_to(package))


if __name__ == "__main__":
    build()

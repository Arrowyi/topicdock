#!/usr/bin/env python3
"""TopicDock 构建脚本：按文件名序纯拼接 shared/*.py + tools/<tool>/layers/*.py，
生成单文件引擎 scripts/<tool>.py——分发与测试的唯一可执行形态。

- 分片是唯一事实源：build 只做「按名排序 → 直接拼接」，零改写、零重排；
  唯一注入项是构建期生成的 `SHARED_SLICE_SHA = "<hex64>"` 赋值行（不参与哈希）。
- 产物为生成文件（gitignore），禁止手改；语法自检通过才落盘（失败不替换产物）。
- `--check` 只按字节比对产物与分片，不落盘（漂移时退出码 1）。
- `--tool all`（默认）跳过 sources 目录缺失的工具（分片目录尚未创建）。
"""

from __future__ import annotations

import argparse
import hashlib
import os
import sys
from pathlib import Path

_SCRIPTS_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _SCRIPTS_DIR.parent
_SHARED_DIR = _REPO_ROOT / "shared"
_TOOLS_DIR = _REPO_ROOT / "tools"
_TOOL_NAMES = ("topicdock", "knowledgedock", "experiencedock")


def shared_paths() -> list[Path]:
    """按文件名序返回共享切片；目录缺失或为空时报错退出。"""
    if not _SHARED_DIR.is_dir():
        raise SystemExit(f"缺少共享分片目录: {_SHARED_DIR}")
    paths = sorted(_SHARED_DIR.glob("*.py"))
    if not paths:
        raise SystemExit(f"共享分片目录为空: {_SHARED_DIR}")
    return paths


def tool_layers_dir(tool: str) -> Path:
    """工具专属分片目录 `<repo>/tools/<tool>/layers`。"""
    return _TOOLS_DIR / tool / "layers"


def output_path(tool: str) -> Path:
    """产物路径 `<repo>/scripts/<tool>.py`。"""
    return _SCRIPTS_DIR / f"{tool}.py"


def available_tools(selection: str) -> list[str]:
    """展开 `--tool` 选择：`all` 跳过 sources 目录缺失的工具，其余原样返回。"""
    if selection == "all":
        return [name for name in _TOOL_NAMES if tool_layers_dir(name).is_dir()]
    return [selection]


def layer_paths(tool: str) -> list[Path]:
    """按文件名序返回指定工具的全部分片；目录缺失或为空时报错退出。"""
    layers_dir = tool_layers_dir(tool)
    if not layers_dir.is_dir():
        raise SystemExit(f"缺少分片目录: {layers_dir}")
    paths = sorted(layers_dir.glob("*.py"))
    if not paths:
        raise SystemExit(f"分片目录为空: {layers_dir}")
    return paths


def shared_slice_bytes() -> bytes:
    """按文件名序纯拼接共享切片（哈希输入，不含生成赋值行）。"""
    return b"".join(path.read_bytes() for path in shared_paths())


def shared_slice_sha() -> str:
    """共享切片拼接字节的 SHA-256（64 位小写 hex）。"""
    return hashlib.sha256(shared_slice_bytes()).hexdigest()


def build_data(tool: str) -> bytes:
    """纯拼接共享切片 + 工具分片（零改写、零重排；按字节读写防换行符归一），
    末尾注入构建期生成的 `SHARED_SLICE_SHA` 赋值行。"""
    shared = shared_slice_bytes()
    layers = b"".join(path.read_bytes() for path in layer_paths(tool))
    sha = hashlib.sha256(shared).hexdigest()
    injection = f'\nSHARED_SLICE_SHA = "{sha}"\n'.encode("utf-8")
    return shared + layers + injection


def is_stale(tool: str = "topicdock") -> bool:
    """产物缺失，或任一共享切片 / 工具分片 / build.py 比产物新 → 需要重建。"""
    output = output_path(tool)
    if not output.is_file():
        return True
    output_mtime = output.stat().st_mtime_ns
    sources = [
        *shared_paths(),
        *layer_paths(tool),
        Path(__file__).resolve(),
    ]
    return any(path.stat().st_mtime_ns > output_mtime for path in sources)


def build(tool: str = "topicdock", check: bool = False) -> Path:
    """重建指定工具产物（语法自检通过才落盘）；check=True 只按字节比对（漂移退出码 1）。"""
    output = output_path(tool)
    data = build_data(tool)
    if check:
        current = output.read_bytes() if output.is_file() else None
        if current != data:
            sys.stderr.write(
                f"scripts/{tool}.py 与 shared/ + tools/{tool}/layers/ 分片存在漂移，"
                "请运行 build.py 重建\n"
            )
            raise SystemExit(1)
        return output
    compile(data.decode("utf-8"), str(output), "exec")  # 先过语法关，失败不落盘
    tmp_path = output.with_name(f"{output.name}.tmp.{os.getpid()}")
    try:
        tmp_path.write_bytes(data)
        os.chmod(tmp_path, 0o755)  # 产物带 shebang，保持可执行（防 os.replace 继承 644）
        os.replace(tmp_path, output)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return output


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="build",
        description="按文件名序拼接 shared/ 与 tools/<tool>/layers/ 分片，生成 scripts/<tool>.py",
    )
    parser.add_argument(
        "--tool",
        choices=(*_TOOL_NAMES, "all"),
        default="all",
        help="构建目标工具（默认 all：跳过 sources 目录缺失的工具）",
    )
    parser.add_argument(
        "--check", action="store_true", help="只比对产物与分片是否一致（不落盘）"
    )
    args = parser.parse_args(argv)
    tools = available_tools(args.tool)
    if not tools:
        print("build: 无可构建工具（tools/*/layers 均缺失）")
        return 0
    for tool in tools:
        if args.check:
            build(tool, check=True)
            print(f"build: scripts/{tool}.py 与 shared/ + tools/{tool}/layers/ 分片一致")
        else:
            path = build(tool)
            print(
                f"build: 已生成 {path}（{len(path.read_text(encoding='utf-8').splitlines())} 行）"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

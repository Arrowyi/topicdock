#!/usr/bin/env python3
"""TopicDock 构建脚本：按显式有序清单纯拼接 shared/*.py + tools/<tool>/engine/*.py，
生成单文件引擎 scripts/<tool>.py；topicdock 另按 hook 清单 + 外部/协议拼接生成
独立钩子产物 scripts/topicdock_hook.py——分发与测试的唯一可执行形态。

- 分片是唯一事实源：build 只做「按显式顺序 → 直接拼接」，零改写、零重排；
  清单顺序即拼接顺序（不取文件名字母序）。
- 清单与磁盘强制 1:1：共享目录、每个 engine 目录与 topicdock hook 目录中除
  __init__.py 外的 *.py 必须与清单逐项相等；tools/topicdock/protocols/*.py
  必须至少列入一个产物清单；缺失或多出都 fail-closed（不覆盖已有产物）。
- topicdock 引擎清单在 watermark_recorder.py 之前拼接 protocols/host_env.py；
  hook 产物拼接序：hook/prolog.py → adapters/launcher.py（外部拼接）→
  protocols/host_protocols.py（协议拼接）→ 其余 hook 分片（清单顺序）。
- 唯一注入项是构建期生成的 `SHARED_SLICE_SHA = "<hex64>"` 赋值行（不参与哈希；
  仅引擎产物携带，hook 产物不携带）。
- 产物为生成文件（gitignore），禁止手改；全部 payload 语法自检通过才落盘
  （失败不替换任何既有产物）。
- `--check` 只按字节比对全部产物与分片，不落盘（任一漂移或缺失退出码 1）。
- `--tool all`（默认）跳过 engine 目录缺失的工具（分片目录尚未创建）。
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

_HOOK_TOOL = "topicdock"
_HOOK_OUTPUT_NAME = "topicdock_hook.py"
_HOOK_PROLOG_NAME = "prolog.py"
_HOOK_LAUNCHER_REL = "adapters/launcher.py"
_HOOK_PROTOCOL_SPLICES = ("host_protocols.py",)
_ENGINE_PROTOCOL_SPLICES = {
    # (协议分片名, 锚点引擎分片名)：紧接锚点之前拼接。
    "topicdock": (("host_env.py", "watermark_recorder.py"),),
}

_SHARED_MANIFEST = (
    "prolog.py",
    "io_lock.py",
    "text_fts_render.py",
)

_TOOL_MANIFESTS = {
    "topicdock": (
        "prolog.py",
        "store.py",
        "codec.py",
        "sqlite_index.py",
        "self_heal.py",
        "commands.py",
        "watermark_recorder.py",
        "cli.py",
    ),
    "knowledgedock": (
        "prolog.py",
        "store.py",
        "codec.py",
        "index.py",
        "write_guards.py",
        "undo.py",
        "migrate.py",
        "commands.py",
        "html_render.py",
        "site_builder.py",
        "serve_export.py",
        "cli.py",
    ),
    "experiencedock": (
        "prolog.py",
        "store.py",
        "codec.py",
        "index.py",
        "write_guards.py",
        "undo.py",
        "purge.py",
        "query.py",
        "map_sync.py",
        "commands_read.py",
        "commands_write.py",
        "cli.py",
    ),
}

# topicdock 独立钩子分片清单（显式有序；拼接序见 hook_paths）。
_HOOK_MANIFEST = (
    "prolog.py",
    "watermark_probe.py",
    "guard_store.py",
    "host_adapters.py",
    "guard_kernel.py",
    "cli.py",
)


def _check_directory_manifest(
    directory: Path, manifest: tuple[str, ...], label: str = "分片"
) -> None:
    """强制清单与磁盘 *.py（除 __init__.py）逐项相等；目录缺失或不一致即退出。"""
    if not directory.is_dir():
        raise SystemExit(f"缺少{label}目录: {directory}")
    on_disk = {
        path.name
        for path in directory.glob("*.py")
        if path.name != "__init__.py"
    }
    listed: set[str] = set()
    duplicated: set[str] = set()
    for name in manifest:
        if name in listed:
            duplicated.add(name)
        listed.add(name)
    duplicates = sorted(duplicated)
    missing_on_disk = sorted(listed - on_disk)
    missing_from_manifest = sorted(on_disk - listed)
    if not duplicates and not missing_on_disk and not missing_from_manifest:
        return
    reasons = []
    if duplicates:
        reasons.append("清单含重复条目: " + ", ".join(duplicates))
    if missing_on_disk:
        reasons.append("清单列出但磁盘缺失: " + ", ".join(missing_on_disk))
    if missing_from_manifest:
        reasons.append("磁盘存在但未列入清单: " + ", ".join(missing_from_manifest))
    raise SystemExit(
        f"{label}清单与目录不一致: {directory}（{'；'.join(reasons)}）"
    )


def _check_manifest(directory: Path, manifest: tuple[str, ...]) -> None:
    _check_directory_manifest(directory, manifest, label="分片")


def manifest_paths(directory: Path, manifest: tuple[str, ...]) -> list[Path]:
    """按清单顺序返回切片路径（先做 1:1 完整性校验）。"""
    _check_manifest(directory, manifest)
    return [directory / name for name in manifest]


def shared_paths() -> list[Path]:
    """按清单顺序返回共享切片；目录缺失或清单不一致时报错退出。"""
    return manifest_paths(_SHARED_DIR, _SHARED_MANIFEST)


def tool_engine_dir(tool: str) -> Path:
    """工具专属分片目录 `<repo>/tools/<tool>/engine`。"""
    return _TOOLS_DIR / tool / "engine"


def hook_dir() -> Path:
    """topicdock 独立钩子分片目录 `<repo>/tools/topicdock/hook`。"""
    return _TOOLS_DIR / _HOOK_TOOL / "hook"


def protocols_dir(tool: str) -> Path:
    """协议切片目录 `<repo>/tools/<tool>/protocols`。"""
    return _TOOLS_DIR / tool / "protocols"


def output_path(tool: str) -> Path:
    """产物路径 `<repo>/scripts/<tool>.py`。"""
    return _SCRIPTS_DIR / f"{tool}.py"


def hook_output_path() -> Path:
    """topicdock 独立钩子构建产物 `<repo>/scripts/topicdock_hook.py`。"""
    return _SCRIPTS_DIR / _HOOK_OUTPUT_NAME


def _external_source(relative: str) -> Path:
    """仓库内外部拼接文件（相对仓库根，即 scripts/ 的父目录）。"""
    return _SCRIPTS_DIR.parent / relative


def available_tools(selection: str) -> list[str]:
    """展开 `--tool` 选择：`all` 跳过 sources 目录缺失的工具，其余原样返回。"""
    if selection == "all":
        return [name for name in _TOOL_NAMES if tool_engine_dir(name).is_dir()]
    return [selection]


def _declared_protocol_names(tool: str) -> tuple[str, ...]:
    """该工具全部产物清单声明的协议分片名（去重保序：引擎拼接在前，hook 在后）。"""
    names: list[str] = []
    for proto, _anchor in _ENGINE_PROTOCOL_SPLICES.get(tool, ()):
        if proto not in names:
            names.append(proto)
    if tool == _HOOK_TOOL:
        for proto in _HOOK_PROTOCOL_SPLICES:
            if proto not in names:
                names.append(proto)
    return tuple(names)


def protocol_paths(tool: str) -> dict[str, Path]:
    """校验 `<tool>/protocols/` 1:1 覆盖全部声明协议分片，返回 {name: path}。"""
    declared = _declared_protocol_names(tool)
    directory = protocols_dir(tool)
    if not declared and not directory.is_dir():
        return {}
    _check_directory_manifest(directory, declared, label="协议分片")
    return {name: directory / name for name in declared}


def engine_paths(tool: str) -> list[Path]:
    """按清单顺序返回指定工具的引擎分片（不含协议拼接）；清单不一致报错退出。"""
    manifest = _TOOL_MANIFESTS.get(tool)
    if manifest is None:
        raise SystemExit(f"未知工具（无清单）: {tool}")
    return manifest_paths(tool_engine_dir(tool), manifest)


def engine_source_paths(tool: str) -> list[Path]:
    """引擎产物按显式拼接序的全部输入：engine 分片 + 协议拼接
    （topicdock 的 protocols/host_env.py 紧接 watermark_recorder.py 之前）。"""
    paths = engine_paths(tool)
    protocols = protocol_paths(tool)
    splices = _ENGINE_PROTOCOL_SPLICES.get(tool, ())
    if not splices:
        return paths
    anchors: dict[str, list[str]] = {}
    for proto, anchor in splices:
        anchors.setdefault(anchor, []).append(proto)
    result: list[Path] = []
    applied: set[str] = set()
    for path in paths:
        for proto in anchors.get(path.name, ()):
            result.append(protocols[proto])
            applied.add(proto)
        result.append(path)
    missing = sorted({proto for proto, _anchor in splices} - applied)
    if missing:
        raise SystemExit(
            f"协议拼接锚点缺失: {', '.join(missing)}（tools/{tool}/engine/ 清单无锚点分片）"
        )
    return result


def hook_paths() -> list[Path]:
    """按显式拼接序返回 hook 产物输入路径：

    hook/prolog.py → adapters/launcher.py（外部拼接）→
    protocols/host_protocols.py（协议拼接）→ 其余 hook 分片（清单顺序即拼接序）。
    """
    _check_manifest(hook_dir(), _HOOK_MANIFEST)
    if _HOOK_MANIFEST[0] != _HOOK_PROLOG_NAME:
        raise SystemExit(
            f"钩子清单首项必须为 {_HOOK_PROLOG_NAME}（当前 {_HOOK_MANIFEST[0]}）"
        )
    protocols = protocol_paths(_HOOK_TOOL)
    missing_protocols = [
        name for name in _HOOK_PROTOCOL_SPLICES if name not in protocols
    ]
    if missing_protocols:
        raise SystemExit(
            "钩子协议拼接未列入协议清单: " + ", ".join(missing_protocols)
        )
    launcher = _external_source(_HOOK_LAUNCHER_REL)
    if not launcher.is_file():
        raise SystemExit(f"缺少外部拼接文件: {launcher}")
    return [
        hook_dir() / _HOOK_MANIFEST[0],
        launcher,
        *[protocols[name] for name in _HOOK_PROTOCOL_SPLICES],
        *[hook_dir() / name for name in _HOOK_MANIFEST[1:]],
    ]


def shared_slice_bytes() -> bytes:
    """按清单顺序纯拼接共享切片（哈希输入，不含生成赋值行）。"""
    return b"".join(path.read_bytes() for path in shared_paths())


def shared_slice_sha() -> str:
    """共享切片拼接字节的 SHA-256（64 位小写 hex）。"""
    return hashlib.sha256(shared_slice_bytes()).hexdigest()


def build_data(tool: str) -> bytes:
    """纯拼接共享切片 + 工具分片（含协议拼接；零改写、零重排；按字节读写防
    换行符归一），末尾注入构建期生成的 `SHARED_SLICE_SHA` 赋值行。"""
    shared = shared_slice_bytes()
    engine = b"".join(path.read_bytes() for path in engine_source_paths(tool))
    sha = hashlib.sha256(shared).hexdigest()
    injection = f'\nSHARED_SLICE_SHA = "{sha}"\n'.encode("utf-8")
    return shared + engine + injection


def hook_build_data() -> bytes:
    """纯拼接 hook 产物输入（hook 分片 + launcher + host_protocols；零注入）。"""
    return b"".join(path.read_bytes() for path in hook_paths())


def _artifact_payloads(tool: str) -> list[tuple[Path, bytes]]:
    """该工具全部构建产物 (path, bytes)：topicdock 为引擎 + 独立钩子双产物。"""
    payloads = [(output_path(tool), build_data(tool))]
    if tool == _HOOK_TOOL:
        payloads.append((hook_output_path(), hook_build_data()))
    return payloads


def _artifact_sources(tool: str) -> list[Path]:
    """产物全部输入路径（is_stale 用）：共享切片、引擎分片与协议拼接、build.py；
    topicdock 追加 hook 分片 + 外部拼接 + 钩子协议拼接。"""
    sources = [
        *shared_paths(),
        *engine_source_paths(tool),
        Path(__file__).resolve(),
    ]
    if tool == _HOOK_TOOL:
        sources.extend(hook_paths())
    return sources


def is_stale(tool: str = "topicdock") -> bool:
    """任一产物缺失，或任一共享切片 / 工具分片 / 协议拼接 / hook 分片 /
    adapters/launcher.py / build.py 比最旧产物新 → 需要重建。"""
    outputs = [output_path(tool)]
    if tool == _HOOK_TOOL:
        outputs.append(hook_output_path())
    for output in outputs:
        if not output.is_file():
            return True
    oldest_output_mtime = min(output.stat().st_mtime_ns for output in outputs)
    sources = _artifact_sources(tool)
    return any(path.stat().st_mtime_ns > oldest_output_mtime for path in sources)


def _atomic_write_artifact(path: Path, data: bytes) -> None:
    tmp_path = path.with_name(f"{path.name}.tmp.{os.getpid()}")
    try:
        tmp_path.write_bytes(data)
        os.chmod(tmp_path, 0o755)  # 产物带 shebang，保持可执行（防 os.replace 继承 644）
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _drift_message(tool: str, path: Path) -> str:
    if path == output_path(tool):
        return (
            f"scripts/{tool}.py 与 shared/ + tools/{tool}/engine/ 分片存在漂移，"
            "请运行 build.py 重建\n"
        )
    return (
        f"scripts/{path.name} 与 tools/{_HOOK_TOOL}/hook/ + adapters/launcher.py + "
        f"tools/{_HOOK_TOOL}/protocols/ 分片存在漂移，请运行 build.py 重建\n"
    )


def build(tool: str = "topicdock", check: bool = False) -> Path:
    """重建指定工具产物（全部 payload 语法自检通过才落盘）；check=True 只按字节
    比对全部产物（任一漂移/缺失退出码 1）。返回引擎产物路径。"""
    output = output_path(tool)
    payloads = _artifact_payloads(tool)
    if check:
        for path, data in payloads:
            current = path.read_bytes() if path.is_file() else None
            if current != data:
                sys.stderr.write(_drift_message(tool, path))
                raise SystemExit(1)
        return output
    for path, data in payloads:
        compile(data.decode("utf-8"), str(path), "exec")  # 先过语法关，失败不落盘
    for path, data in payloads:
        _atomic_write_artifact(path, data)
    return output


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="build",
        description="按显式清单拼接 shared/ + tools/<tool>/engine/（topicdock 另含 hook 产物）",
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
        print("build: 无可构建工具（tools/*/engine 均缺失）")
        return 0
    for tool in tools:
        if args.check:
            build(tool, check=True)
            print(f"build: scripts/{tool}.py 与 shared/ + tools/{tool}/engine/ 分片一致")
            if tool == _HOOK_TOOL:
                print(
                    f"build: scripts/{_HOOK_OUTPUT_NAME} 与 tools/{_HOOK_TOOL}/hook/ + "
                    "adapters/launcher.py + tools/topicdock/protocols/ 分片一致"
                )
        else:
            path = build(tool)
            print(
                f"build: 已生成 {path}（{len(path.read_text(encoding='utf-8').splitlines())} 行）"
            )
            if tool == _HOOK_TOOL:
                hook_path = hook_output_path()
                print(
                    f"build: 已生成 {hook_path}"
                    f"（{len(hook_path.read_text(encoding='utf-8').splitlines())} 行）"
                )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

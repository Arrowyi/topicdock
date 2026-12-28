"""TopicDock 测试包：注入仓库根 scripts/ 到 sys.path，并在分片较新时自动重建产物。"""

from __future__ import annotations

import sys
from pathlib import Path

_SCRIPTS_DIR = str(Path(__file__).resolve().parent.parent / "scripts")
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

# scripts/<tool>.py 是构建产物（shared/ + tools/<tool>/engine/），topicdock 另有
# scripts/topicdock_hook.py（tools/topicdock/hook/ + adapters/launcher.py +
# tools/topicdock/protocols/）：分片或 build.py 比产物新时自动重建（须在 import
# 工具模块之前执行，两种 unittest 启动方式等效）；跳过 sources 目录缺失的工具，
# 与 build.py --tool all 的跳过规则一致。
import build as _td_build

for _tool in _td_build.available_tools("all"):
    if _td_build.is_stale(_tool):
        _td_build.build(_tool)
        _rebuilt = f"scripts/{_tool}.py"
        if _tool == "topicdock":
            _rebuilt += " + scripts/topicdock_hook.py"
        print(
            f"tests: 分片较新，已自动重建 {_rebuilt}",
            file=sys.stderr,
        )

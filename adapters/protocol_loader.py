"""协议切片的缓存加载器（D6）。

`tools/topicdock/protocols/*.py` 既是构建期逐字拼接源，也可独立按文件加载
（测试与适配器复用）。按带命名空间的键注册进 `sys.modules` 并缓存，重复加载
返回同一模块对象；协议切片无 dataclass，惰性加载安全。
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
_PROTOCOLS_DIR = _REPO_ROOT / "tools" / "topicdock" / "protocols"

_MODULE_PREFIX = "topicdock_protocol_"
_CACHE: dict = {}


def protocol_path(name: str) -> Path:
    """协议切片路径 `<repo>/tools/topicdock/protocols/<name>.py`。"""
    return _PROTOCOLS_DIR / f"{name}.py"


def load_protocol_module(name: str):
    """按文件名（不含 `.py`）加载并缓存协议切片模块。"""
    key = str(name)
    cached = _CACHE.get(key)
    if cached is not None:
        return cached
    path = protocol_path(key)
    module_name = f"{_MODULE_PREFIX}{key}"
    module = sys.modules.get(module_name)
    if module is None:
        if not path.is_file():
            raise FileNotFoundError(f"缺少协议切片: {path}")
        spec = importlib.util.spec_from_file_location(module_name, path)
        if spec is None or spec.loader is None:
            raise ImportError(f"无法加载协议切片: {path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        try:
            spec.loader.exec_module(module)
        except BaseException:
            sys.modules.pop(module_name, None)
            raise
    _CACHE[key] = module
    return module


def load_host_env():
    """宿主会话环境变量协议（`host_env.py`）。"""
    return load_protocol_module("host_env")


def load_host_protocols():
    """客户端钩子协议数据（`host_protocols.py`）。"""
    return load_protocol_module("host_protocols")

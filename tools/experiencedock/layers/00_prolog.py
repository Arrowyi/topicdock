"""ExperienceDock 共享前缀（产品常量）。

仅常量：schema 版本、退出码契约与校验正则。共享原语（原子写 / SHA-256 /
FileLock）与纯标准库导入来自 shared/ 切片，拼接后按模块级名直接可用；
本分片不重复导入、不含业务逻辑。
"""

# ===================== ed 常量 =====================

EXPERIENCEDOCK_SCHEMA_VERSION = 1

# ===================== ed 退出码契约 =====================

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE_ERROR = 2
EXIT_UNINITIALIZED_STORE = 3
EXIT_STALE_BASE = 4
EXIT_NOT_FOUND = 5
EXIT_SCHEMA_VERSION = 6
EXIT_INVALID_INPUT = 7

# ===================== ed 校验正则 =====================

DOC_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
KEY_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
WHEN_RE = re.compile(r"^[a-z0-9\u4e00-\u9fff][a-z0-9\u4e00-\u9fff._-]{0,31}$")

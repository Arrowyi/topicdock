"""产品中立的钩子启动命令行构造器。

`build_hook_command`（别名 `build_launcher`）与 PowerShell 单引号引号器
`_ps_quote` 的单一事实源，供 `adapters/base.py` re-export。POSIX 形态是
`{ <argv> || true ; }` 花括号组：宿主追加的 heredoc/管道 stdin 绑定到 python
调用而非尾部命令，缺脚本/缺解释器/非零退出均被 `|| true` 吸收（`set -e`
宿主安全）；PowerShell 形态保持 `& ... ; exit 0` 不变。argv-only 引号下
`--managed-by <product>` 标记子串与命令形态无关，升级/卸载兼容新旧两种收尾。

双用途约束（本文件将被逐字拼接进构建产物）：Python ≥ 3.9 仅标准库、
typing 泛型注解（禁 PEP 604 `X | Y`）、无 `from __future__`、零仓库内 import。
"""

import shlex


def _ps_quote(value: str) -> str:
    """PowerShell 单引号引号器：内嵌 `'` 双写为 `''`。"""
    return "'" + str(value).replace("'", "''") + "'"


def build_hook_command(python_bin, hook_script, extra_args=(), *,
                       shell: str = "posix",
                       managed_by: str = "topicdock") -> str:
    """安装用启动命令行。

    POSIX：`{ <argv> || true ; }`（argv-only `shlex.quote` 引号，返回串必以
    `; }` 收尾）；PowerShell：`& <argv> ; exit 0`（逐 token `_ps_quote`）。
    """
    argv = [str(python_bin), str(hook_script)]
    argv += [str(arg) for arg in extra_args]
    argv += ["--managed-by", str(managed_by)]
    if shell == "powershell":
        return "& " + " ".join(_ps_quote(item) for item in argv) + " ; exit 0"
    return "{ " + " ".join(shlex.quote(item) for item in argv) + " || true ; }"


# 兼容别名：既有调用点与独立钩子的 `build_launcher` 同名同形。
build_launcher = build_hook_command

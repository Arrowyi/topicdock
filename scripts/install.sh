#!/usr/bin/env bash
# TopicDock 一句话安装脚本：探测 Python → 获取源码 → 委托 install.py（registry 驱动）。
#
# 用法（终端直接执行，或在 AI Agent 聊天里原文粘贴发送）：
#   curl -fsSL https://raw.githubusercontent.com/Arrowyi/topicdock/main/scripts/install.sh | bash
#   ... | bash -s -- --client cursor
#   ... | bash -s -- --client trae-cn --with-hooks
#   ... | bash -s -- --list-clients | --detect-installed | --verify
#
# 本脚本不含任何客户端表：客户端清单、探测、安装、卸载与自检全部委托
# `install.py`（`adapters.ADAPTER_REGISTRY` 是单一事实源）。
#
# 环境变量：
#   TOPICDOCK_SRC_DIR  非空时直接使用该本地源码目录（测试注入点；脚本绝不删除它）。
#
# 兼容 macOS 自带 bash 3.2：不使用空数组展开等 3.2 陷阱写法。
set -euo pipefail

REPO_URL="https://github.com/Arrowyi/topicdock.git"
ARCHIVE_URL="https://github.com/Arrowyi/topicdock/archive/refs/heads/main.tar.gz"
INSTALL_SH_URL="https://raw.githubusercontent.com/Arrowyi/topicdock/main/scripts/install.sh"

say() { printf '%s\n' "$*"; }
err() { printf '%s\n' "$*" >&2; }

usage() {
    cat <<'EOF'
TopicDock 安装脚本
用法: install.sh [--tool topicdock|knowledgedock|experiencedock|all] [--client <name>[,<name>...]|auto|all]
                 [--with-hooks|--no-hooks] [--upgrade-only] [--dest <dir>] [--uninstall]
                 [--list-clients] [--detect-installed] [--detect-available] [--verify]
  不带参数时自动升级本机已装客户端；一个都没装过会打印示例命令并以退出码 2 结束。
EOF
}

# ---------- 参数 ----------
# 只拦截 --help；其余参数原样透传给 install.py（零客户端表）。
# 安装/卸载动作按**所有**参数分类（选项顺序无关），并记住 --dest 供自检使用。
IS_INSTALL=0
IS_PASSTHROUGH=0
IS_UNINSTALL=0
DEST=""
PREV=""
for ARG in "$@"; do
    case "$ARG" in
        -h|--help)
            usage
            exit 0
            ;;
        --client|--client=*) IS_INSTALL=1 ;;
        --uninstall) IS_UNINSTALL=1 ;;
        --list-clients|--detect-installed|--detect-available|--verify)
            IS_PASSTHROUGH=1
            ;;
        --dest=*) DEST="${ARG#--dest=}" ;;
    esac
    if [ "$PREV" = "--dest" ]; then
        DEST="$ARG"
    fi
    PREV="$ARG"
done

if [ "$#" -eq 0 ]; then
    set -- --upgrade-only
    IS_INSTALL=1
fi
if [ "$IS_PASSTHROUGH" -eq 1 ]; then
    IS_INSTALL=0
fi

# ---------- Python 探测（≥ 3.9） ----------
version_ok() {
    # $1 = 形如 "Python 3.13.13" 的版本输出
    local ver rest major minor
    ver="${1#Python }"
    ver="${ver%% *}"
    case "$ver" in
        [0-9]*.[0-9]*) ;;
        *) return 1 ;;
    esac
    major="${ver%%.*}"
    rest="${ver#*.}"
    minor="${rest%%.*}"
    case "$major$minor" in
        *[!0-9]*) return 1 ;;
    esac
    if [ "$major" -gt 3 ]; then
        return 0
    fi
    if [ "$major" -eq 3 ] && [ "$minor" -ge 9 ]; then
        return 0
    fi
    return 1
}

PY=""
for candidate in python3 python3.13 python3.12 python3.11; do
    if command -v "$candidate" >/dev/null 2>&1; then
        version_line="$("$candidate" --version 2>&1 || true)"
        if version_ok "$version_line"; then
            PY="$candidate"
            break
        fi
    fi
done

if [ -z "$PY" ]; then
    err "请先安装 Python ≥ 3.9（macOS 可 brew install python）"
    exit 1
fi

# ---------- 源码获取 ----------
SRC=""
SCRIPT_TMP=""
cleanup() {
    if [ -n "$SCRIPT_TMP" ] && [ -d "$SCRIPT_TMP" ]; then
        rm -rf "$SCRIPT_TMP"
    fi
}
trap cleanup EXIT
trap 'cleanup; exit 130' INT
trap 'cleanup; exit 143' TERM

if [ -n "${TOPICDOCK_SRC_DIR:-}" ]; then
    # 测试注入点：直接使用本地源码，绝不删除该目录。
    SRC="$TOPICDOCK_SRC_DIR"
    if [ ! -f "$SRC/scripts/install.py" ]; then
        err "install.sh: TOPICDOCK_SRC_DIR 下找不到 scripts/install.py: $SRC"
        exit 1
    fi
else
    SCRIPT_TMP="$(mktemp -d "${TMPDIR:-/tmp}/topicdock-install.XXXXXX")"
    if command -v git >/dev/null 2>&1; then
        say "正在下载 TopicDock 源码（git clone）…"
        if ! git clone --depth 1 "$REPO_URL" "$SCRIPT_TMP/topicdock" >/dev/null 2>&1; then
            err "install.sh: git clone 失败: $REPO_URL"
            exit 1
        fi
        SRC="$SCRIPT_TMP/topicdock"
    else
        say "正在下载 TopicDock 源码（tarball）…"
        if ! curl -fsSL "$ARCHIVE_URL" | tar xz -C "$SCRIPT_TMP"; then
            err "install.sh: 源码下载失败: $ARCHIVE_URL"
            exit 1
        fi
        SRC="$SCRIPT_TMP/topicdock-main"
        if [ ! -f "$SRC/scripts/install.py" ]; then
            err "install.sh: 下载的源码目录结构异常: $SRC"
            exit 1
        fi
    fi
fi

# ---------- 委托 install.py ----------
INSTALL_RC=0
if "$PY" "$SRC/scripts/install.py" "$@"; then
    :
else
    INSTALL_RC=$?
fi

if [ "$IS_INSTALL" -eq 0 ] || [ "$IS_UNINSTALL" -eq 1 ]; then
    # 信息类命令 / 卸载：不做安装完成后的自检阶段。
    exit "$INSTALL_RC"
fi

if [ "$INSTALL_RC" -ne 0 ]; then
    err "install.sh: 安装未全部成功（exit ${INSTALL_RC}），请根据上方错误修复后重试。"
    exit "$INSTALL_RC"
fi

# ---------- 自检（同样委托 install.py，--dest 透传） ----------
VERIFY_RC=0
if [ -n "$DEST" ]; then
    if "$PY" "$SRC/scripts/install.py" --verify --dest "$DEST"; then
        :
    else
        VERIFY_RC=$?
    fi
else
    if "$PY" "$SRC/scripts/install.py" --verify; then
        :
    else
        VERIFY_RC=$?
    fi
fi

say ""
say "TopicDock 安装完成"
if [ -n "$DEST" ]; then
    INSTALLED="$("$PY" "$SRC/scripts/install.py" --detect-installed --dest "$DEST" 2>/dev/null || true)"
else
    INSTALLED="$("$PY" "$SRC/scripts/install.py" --detect-installed 2>/dev/null || true)"
fi
if [ -n "$INSTALLED" ]; then
    say "  已安装/升级: $(printf '%s' "$INSTALLED" | tr '\n' ' ')"
fi
if [ "$VERIFY_RC" -ne 0 ]; then
    err "  自检失败，请根据上方错误修复后重试。"
    exit 1
fi

say ""
say "在 Agent 中输入 /topicdock（主题记忆）、/knowledgedock（知识库）或 /experiencedock（个人经验）开始使用。"
exit 0

"""三产品分发元数据契约（`ProductSpec`）。

`PRODUCT_SPECS` 是 `topicdock` / `knowledgedock` / `experiencedock` 三个产品的唯一元数据事实源：
命令/skill 目录名、SKILL 资产与引擎路径、守则唤醒锚点、独立哨兵、命令模板、
Cursor/Grok 规则文件名与 frontmatter、钩子接线开关、首升级退役遗留文件表。
客户端适配器与 `scripts/install.py` 只消费 spec，不得硬编码产品表。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Tuple

_REPO_ROOT = Path(__file__).resolve().parent.parent
_TOOLS_ROOT = _REPO_ROOT / "tools"
_SCRIPTS_ROOT = _REPO_ROOT / "scripts"

DEFAULT_PRODUCT = "topicdock"
# 安装顺序：先 knowledgedock（升级安全：knowledgedock 失败时中止，绝不触碰 topicdock/experiencedock）。
INSTALL_TOOL_ORDER = ("knowledgedock", "topicdock", "experiencedock")


@dataclass(frozen=True)
class RetiredLegacyFile:
    """首升级引导（无先验 `.managed-manifest.json`）可安全清理的退役遗留文件描述。

    只匹配 skill 目录内**精确相对路径**；`sentinel` 仅用于识别候选，真正删除必须
    与已验证的历史内容 SHA-256 逐字节一致（`sha256` → 精确哈希比较）。命中哨兵但
    哈希不符的候选视为用户已修改或外来文件，报告并保留。
    """

    relpath: str
    sentinel: Optional[str] = None
    sha256: Optional[str] = None


_TD_SPEC_VERSION = "13"
_KD_SPEC_VERSION = "18"
_ED_SPEC_VERSION = "15"

_TOPICDOCK_SKILL_MD = _TOOLS_ROOT / "topicdock" / "SKILL.md"
_TOPICDOCK_REFERENCES_DIR = _TOOLS_ROOT / "topicdock" / "references"
_TOPICDOCK_TEMPLATES_DIR = _TOOLS_ROOT / "topicdock" / "templates"
_TOPICDOCK_TEMPLATE = _TOPICDOCK_TEMPLATES_DIR / "topicdock-command.md"
_KNOWLEDGEDOCK_SKILL_MD = _TOOLS_ROOT / "knowledgedock" / "SKILL.md"
_KNOWLEDGEDOCK_REFERENCES_DIR = _TOOLS_ROOT / "knowledgedock" / "references"
_KNOWLEDGEDOCK_TEMPLATES_DIR = _TOOLS_ROOT / "knowledgedock" / "templates"
_KNOWLEDGEDOCK_TEMPLATE = _KNOWLEDGEDOCK_TEMPLATES_DIR / "knowledgedock-command.md"
_EXPERIENCEDOCK_SKILL_MD = _TOOLS_ROOT / "experiencedock" / "SKILL.md"
_EXPERIENCEDOCK_REFERENCES_DIR = _TOOLS_ROOT / "experiencedock" / "references"
_EXPERIENCEDOCK_TEMPLATES_DIR = _TOOLS_ROOT / "experiencedock" / "templates"
_EXPERIENCEDOCK_TEMPLATE = _EXPERIENCEDOCK_TEMPLATES_DIR / "experiencedock-command.md"


def _cursor_rule_frontmatter(description: str) -> str:
    return (
        "---\n"
        f"description: {description}\n"
        "alwaysApply: true\n"
        "---"
    )


@dataclass(frozen=True)
class ProductSpec:
    tool: str
    display_name: str
    command: str
    store_dir_name: str
    skill_dir_name: str
    command_file_name: str
    trae_rule_filename: str
    skill_md: Path
    references_dir: Path
    templates_dir: Path
    template_path: Path
    engine_script_name: str
    engine_path: Path
    hook_script_name: Optional[str]
    hook_script_source: Optional[Path]
    sentinel_begin: str
    sentinel_end: str
    command_sentinel: str
    rule_managed_sentinel: str
    managed_by: str
    wakeup_anchors: Tuple[str, str, str]
    rules_heading: str
    cli_contract_reference: str
    subcommand_summary: str
    exit_code_line: str
    cursor_rule_filename: str
    grok_rule_filename: str
    cursor_rule_frontmatter: str
    installs_hooks: bool
    retired_legacy_files: Tuple[RetiredLegacyFile, ...] = ()
    # ---- 多产品参数化字段（td/kd/ed 各自取值；默认值保持旧行为） ----
    state_dir_name: Optional[str] = None
    runs_watermark_gc: bool = False
    hook_plugin_source_dir: Optional[Path] = None
    plugin_sentinel: Optional[str] = None
    legacy_commands: Tuple[str, ...] = ()
    supports_2b_map: bool = False
    delivers_project_rule_files: bool = True
    delivers_trae_rule_files: bool = True
    # 停止守卫（stop-guard）钩子仅 topicdock 安装；ed/kd 钩子槽位保持既有两事件形态。
    installs_stop_hook: bool = False

    @property
    def engine_output_rel(self) -> str:
        """构建产物相对仓库根的路径（用于错误提示）。"""
        return f"scripts/{self.engine_script_name}"


_TOPICDOCK = ProductSpec(
    tool="topicdock",
    display_name="TopicDock",
    command="topicdock",
    store_dir_name=".topicdock",
    skill_dir_name="topicdock",
    command_file_name="topicdock.md",
    trae_rule_filename="topicdock.md",
    skill_md=_TOPICDOCK_SKILL_MD,
    references_dir=_TOPICDOCK_REFERENCES_DIR,
    templates_dir=_TOPICDOCK_TEMPLATES_DIR,
    template_path=_TOPICDOCK_TEMPLATE,
    engine_script_name="topicdock.py",
    engine_path=_SCRIPTS_ROOT / "topicdock.py",
    hook_script_name="topicdock_hook.py",
    hook_script_source=_SCRIPTS_ROOT / "topicdock_hook.py",
    sentinel_begin="<!-- topicdock:begin -->",
    sentinel_end="<!-- topicdock:end -->",
    command_sentinel="<!-- topicdock:command-managed -->",
    rule_managed_sentinel="<!-- topicdock:rule-managed -->",
    managed_by="topicdock",
    wakeup_anchors=(
        "- **TopicDock Read (Mount)**:",
        "- **TopicDock Trace (Lineage)**:",
        "- **TopicDock Write (Distill)**:",
    ),
    rules_heading=(
        "## TopicDock Resident Rules (auto-injected by scripts/install.py; "
        "do not edit manually)"
    ),
    cli_contract_reference="references/cli-contract.md",
    subcommand_summary=f"{_TD_SPEC_VERSION} top-level subcommands",
    exit_code_line=(
        "topicdock exit codes: 0=OK / 1=ERROR / 2=USAGE_ERROR / 3=UNINITIALIZED_STORE / "
        "4=STALE_BASE / 5=NOT_FOUND / 6=SCHEMA_VERSION / 7=INVALID_INPUT(incl. UNDO_BLOCKED)"
    ),
    cursor_rule_filename="topicdock.mdc",
    grok_rule_filename="topicdock.md",
    cursor_rule_frontmatter=_cursor_rule_frontmatter(
        "TopicDock cross-client topic memory resident wakeup rules"
    ),
    installs_hooks=True,
    installs_stop_hook=True,
    state_dir_name="topicdock",
    runs_watermark_gc=True,
    hook_plugin_source_dir=_REPO_ROOT / "adapters" / "opencode_plugin",
    plugin_sentinel="// topicdock:plugin-managed",
    legacy_commands=("td",),
    supports_2b_map=False,
    delivers_project_rule_files=True,
    delivers_trae_rule_files=True,
    # v1：尚无历史退役的受管文件；首升级引导机制保留给未来退役项。
    retired_legacy_files=(),
)

_KNOWLEDGEDOCK = ProductSpec(
    tool="knowledgedock",
    display_name="KnowledgeDock",
    command="knowledgedock",
    store_dir_name=".knowledgedock",
    skill_dir_name="knowledgedock",
    command_file_name="knowledgedock.md",
    trae_rule_filename="knowledgedock.md",
    skill_md=_KNOWLEDGEDOCK_SKILL_MD,
    references_dir=_KNOWLEDGEDOCK_REFERENCES_DIR,
    templates_dir=_KNOWLEDGEDOCK_TEMPLATES_DIR,
    template_path=_KNOWLEDGEDOCK_TEMPLATE,
    engine_script_name="knowledgedock.py",
    engine_path=_SCRIPTS_ROOT / "knowledgedock.py",
    hook_script_name=None,
    hook_script_source=None,
    sentinel_begin="<!-- knowledgedock:begin -->",
    sentinel_end="<!-- knowledgedock:end -->",
    command_sentinel="<!-- knowledgedock:command-managed -->",
    rule_managed_sentinel="<!-- knowledgedock:rule-managed -->",
    managed_by="knowledgedock",
    wakeup_anchors=(
        "- **KnowledgeDock Read (Mount)**:",
        "- **KnowledgeDock Trace (Lineage)**:",
        "- **KnowledgeDock Write (Distill)**:",
    ),
    rules_heading=(
        "## KnowledgeDock Resident Rules (auto-injected by scripts/install.py; "
        "do not edit manually)"
    ),
    cli_contract_reference="references/kd-cli-contract.md",
    subcommand_summary=f"{_KD_SPEC_VERSION} top-level subcommands",
    exit_code_line=(
        "knowledgedock exit codes: 0=OK / 1=ERROR / 2=USAGE_ERROR / 3=UNINITIALIZED_STORE / "
        "4=STALE_BASE / 5=NOT_FOUND / 6=SCHEMA_VERSION / 7=INVALID_INPUT"
    ),
    cursor_rule_filename="knowledgedock.mdc",
    grok_rule_filename="knowledgedock.md",
    cursor_rule_frontmatter=_cursor_rule_frontmatter(
        "KnowledgeDock cross-client evergreen knowledge base resident wakeup rules"
    ),
    installs_hooks=False,
    state_dir_name=None,
    runs_watermark_gc=False,
    hook_plugin_source_dir=None,
    plugin_sentinel=None,
    legacy_commands=("kd",),
    supports_2b_map=False,
    delivers_project_rule_files=True,
    delivers_trae_rule_files=True,
    # v1：尚无历史退役的受管文件；首升级引导机制保留给未来退役项。
    retired_legacy_files=(),
)

_EXPERIENCEDOCK = ProductSpec(
    tool="experiencedock",
    display_name="ExperienceDock",
    command="experiencedock",
    store_dir_name=".experiencedock",
    skill_dir_name="experiencedock",
    command_file_name="experiencedock.md",
    trae_rule_filename="experiencedock.md",
    skill_md=_EXPERIENCEDOCK_SKILL_MD,
    references_dir=_EXPERIENCEDOCK_REFERENCES_DIR,
    templates_dir=_EXPERIENCEDOCK_TEMPLATES_DIR,
    template_path=_EXPERIENCEDOCK_TEMPLATE,
    engine_script_name="experiencedock.py",
    engine_path=_SCRIPTS_ROOT / "experiencedock.py",
    hook_script_name="experiencedock_hook.py",
    hook_script_source=_SCRIPTS_ROOT / "experiencedock_hook.py",
    sentinel_begin="<!-- experiencedock:begin -->",
    sentinel_end="<!-- experiencedock:end -->",
    command_sentinel="<!-- experiencedock:command-managed -->",
    rule_managed_sentinel="<!-- experiencedock:rule-managed -->",
    managed_by="experiencedock",
    wakeup_anchors=(
        "- **ExperienceDock Read (Mount)**:",
        "- **ExperienceDock Trace (Lineage)**:",
        "- **ExperienceDock Write (Distill)**:",
    ),
    rules_heading=(
        "## ExperienceDock Resident Rules (auto-injected by scripts/install.py; "
        "do not edit manually)"
    ),
    cli_contract_reference="references/ed-cli-contract.md",
    subcommand_summary=f"{_ED_SPEC_VERSION} top-level subcommands",
    exit_code_line=(
        "experiencedock exit codes: 0=OK / 1=ERROR / 2=USAGE_ERROR / "
        "3=UNINITIALIZED_STORE / 4=STALE_BASE / 5=NOT_FOUND / 6=SCHEMA_VERSION / "
        "7=INVALID_INPUT"
    ),
    cursor_rule_filename="experiencedock.mdc",
    grok_rule_filename="experiencedock.md",
    cursor_rule_frontmatter=_cursor_rule_frontmatter(
        "ExperienceDock cross-client experience memory resident wakeup rules"
    ),
    installs_hooks=True,
    state_dir_name="experiencedock",
    runs_watermark_gc=False,
    hook_plugin_source_dir=_REPO_ROOT / "adapters" / "opencode_plugin_ed",
    plugin_sentinel="// experiencedock:plugin-managed",
    legacy_commands=(),
    supports_2b_map=True,
    delivers_project_rule_files=False,
    delivers_trae_rule_files=True,
    retired_legacy_files=(),
)

PRODUCT_SPECS = {
    _TOPICDOCK.tool: _TOPICDOCK,
    _KNOWLEDGEDOCK.tool: _KNOWLEDGEDOCK,
    _EXPERIENCEDOCK.tool: _EXPERIENCEDOCK,
}
PRODUCT_NAMES = tuple(PRODUCT_SPECS)

__all__ = [
    "DEFAULT_PRODUCT",
    "INSTALL_TOOL_ORDER",
    "PRODUCT_NAMES",
    "PRODUCT_SPECS",
    "ProductSpec",
    "RetiredLegacyFile",
]

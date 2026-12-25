# ===================== ed L6: CLI（唯一入口分片，文件名序保证排最后） =====================
# 16 个顶层子命令：只读 8（init/index/doctor/map/list/show/keys/search）、
# 写 7（upsert/patch/signal/refactor/retire/purge/undo）与 migrate-janus；
# 未注册的子命令由 argparse 按未知子命令拒绝（exit 2）。

import argparse
import sys


class _EdUsageError(Exception):
    """argparse 用法错误（带 --json 时仍输出结构化错误信封）。"""


class _EdArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        raise _EdUsageError(message)


def _ed_add_store_dir_flag(parser: argparse.ArgumentParser, suppress_default: bool) -> None:
    parser.add_argument(
        "--store-dir",
        dest="store_dir",
        default=argparse.SUPPRESS if suppress_default else None,
        help="显式 store 根目录（覆盖 $EXPERIENCEDOCK_DIR 与 ~/.experiencedock/）",
    )


def _ed_add_no_map_sync_flag(
    parser: argparse.ArgumentParser, suppress_default: bool
) -> None:
    parser.add_argument(
        "--no-map-sync",
        dest="no_map_sync",
        action="store_true",
        default=argparse.SUPPRESS if suppress_default else False,
        help="抑制绑定 2B 地图刷新（零写任何注册地图文件）",
    )


def _ed_add_json_flag(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--json", action="store_true", help="JSON 输出模式（schema_version: 1 信封）"
    )


def _ed_add_read_filters(parser: argparse.ArgumentParser, *, private: bool, archived: bool) -> None:
    if private:
        parser.add_argument(
            "--include-private",
            dest="include_private",
            action="store_true",
            help="显式放行 sensitivity: private 内容（默认遮蔽）",
        )
    if archived:
        parser.add_argument(
            "--include-archived",
            dest="include_archived",
            action="store_true",
            help="显式包含已归档实体（默认隐藏）",
        )


def _ed_finish_subparser(parser: argparse.ArgumentParser, handler) -> None:
    _ed_add_store_dir_flag(parser, suppress_default=True)
    _ed_add_no_map_sync_flag(parser, suppress_default=True)
    _ed_add_json_flag(parser)
    parser.set_defaults(handler=handler)


def _ed_add_origin_flag(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--origin",
        dest="origin",
        default="user_direct",
        metavar="ORIGIN",
        help=(
            "写操作来源（允许 user_direct|confirmed|migrated；"
            "external|tool 恒拒 exit 7 零写盘）"
        ),
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = _EdArgumentParser(
        prog="experiencedock",
        description=(
            "ExperienceDock CLI（只读：init/index/doctor/map/list/show/keys/search；"
            "写：upsert/patch/signal/refactor/retire/purge/undo；"
            "迁移：migrate-janus）"
        ),
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"experiencedock {EXPERIENCEDOCK_SCHEMA_VERSION}",
        help="打印版本并退出",
    )
    _ed_add_store_dir_flag(parser, suppress_default=False)
    _ed_add_no_map_sync_flag(parser, suppress_default=False)
    subparsers = parser.add_subparsers(dest="command", required=True)

    init_parser = subparsers.add_parser(
        "init",
        help="初始化 store（--scope global|local；无 flag 时探测现有 store）",
    )
    init_parser.add_argument(
        "--scope",
        choices=("global", "local"),
        default=None,
        help="global → ~/.experiencedock；local → <cwd 或 --path>/.experiencedock",
    )
    init_parser.add_argument(
        "--path", default=None, help="局部初始化基准目录（需与 --scope local 同用）"
    )
    _ed_finish_subparser(init_parser, ed_cmd_init)

    index_parser = subparsers.add_parser(
        "index", help="同步派生 SQLite 索引（--rebuild 强制冷重建）"
    )
    index_parser.add_argument(
        "--rebuild", action="store_true", help="丢弃并冷重建全部派生表与 FTS5 索引"
    )
    _ed_finish_subparser(index_parser, ed_cmd_index)

    doctor_parser = subparsers.add_parser(
        "doctor",
        help="只读体检（漂移/未决操作/索引 schema）；--hook-debug 展示钩子调试日志",
    )
    doctor_parser.add_argument(
        "--hook-debug",
        dest="hook_debug",
        action="store_true",
        help="只读展示 ${XDG_STATE_HOME:-~/.local/share}/experiencedock/hook-debug.jsonl",
    )
    doctor_parser.add_argument(
        "--resume-purge",
        dest="resume_purge",
        action="store_true",
        help="按 purge-pending.json 幂等续跑未完成的 purge（唯一写标志）",
    )
    _ed_finish_subparser(doctor_parser, ed_cmd_doctor)

    map_parser = subparsers.add_parser(
        "map", help="打印与 2B 同步器同源的 ≤25 行纯指针抽屉（不写文件）"
    )
    _ed_finish_subparser(map_parser, ed_cmd_map)

    list_parser = subparsers.add_parser(
        "list", help="中文序号总览（默认隐藏归档；--kind entity|lesson 过滤）"
    )
    list_parser.add_argument(
        "--kind", choices=("entity", "lesson"), default=None, help="仅列出指定类型"
    )
    _ed_add_read_filters(list_parser, private=True, archived=True)
    _ed_finish_subparser(list_parser, ed_cmd_list)

    show_parser = subparsers.add_parser(
        "show", help="查看实体或课程（私密默认遮蔽；--history 展开历史）"
    )
    show_parser.add_argument("doc_id", help="文档 id（entity 或 lesson）")
    show_parser.add_argument(
        "--history", action="store_true", help="展开 History 小节（同样按遮蔽规则）"
    )
    _ed_add_read_filters(show_parser, private=True, archived=True)
    _ed_finish_subparser(show_parser, ed_cmd_show)

    keys_parser = subparsers.add_parser(
        "keys", help="F1 写前查键：现有 (key, when) + file_sha256 + 遮蔽摘要"
    )
    keys_parser.add_argument("doc_id", metavar="entity_id", help="实体文档 id")
    _ed_add_read_filters(keys_parser, private=True, archived=True)
    _ed_finish_subparser(keys_parser, ed_cmd_keys)

    search_parser = subparsers.add_parser(
        "search", help="FTS5 检索（CJK 友好；默认排除过期/待核实/退役/归档/私密）"
    )
    search_parser.add_argument("query", nargs="+", metavar="query", help="检索关键词")
    _ed_add_read_filters(search_parser, private=True, archived=True)
    _ed_finish_subparser(search_parser, ed_cmd_search)

    # ---- 写命令（MS6） ----
    payload_help = (
        "JSON 载荷文件路径（--from-file 纪律，UTF-8 JSON 对象）。字段："
        "entity：title/status/sensitivity/aliases/scopes/legacy_ids/updated_at/"
        "entries[{key,when,source,origin,sensitivity,status,freshness,valid_until,"
        "updated_at,body}]/reason；lesson：title/domain/status/source/origin/"
        "sensitivity/freshness/aliases/scopes/entities/verify_target/from_topicdock/"
        "see_knowledgedock/valid_until/updated_at/applies_when/lesson/history/reason。"
        "upsert 条目为整条替换（缺省套用默认值），patch 条目按同 (key, when) 继承"
        "现有条目字段做局部修改"
    )
    upsert_parser = subparsers.add_parser(
        "upsert",
        help="新建 entity/lesson 或向现有文档添加/替换条目（现有文档需 --base-sha）",
    )
    upsert_parser.add_argument("doc_id", help="文档 id")
    upsert_parser.add_argument(
        "--kind",
        choices=("entity", "lesson"),
        default=None,
        help="文档类型（现有文档可省略自动推断；新文档必填）",
    )
    upsert_parser.add_argument(
        "--from-file", dest="from_file", required=True, help=payload_help
    )
    upsert_parser.add_argument(
        "--base-sha",
        dest="base_sha",
        default=None,
        help="现有文档 CAS 基线（来自 keys 的 file_sha256；新文档省略）",
    )
    _ed_add_origin_flag(upsert_parser)
    _ed_finish_subparser(upsert_parser, ed_cmd_upsert)

    patch_parser = subparsers.add_parser(
        "patch", help="局部修改现有文档/条目（--from-file 同 upsert，必须 --base-sha）"
    )
    patch_parser.add_argument("doc_id", help="文档 id")
    patch_parser.add_argument(
        "--kind",
        choices=("entity", "lesson"),
        default=None,
        help="文档类型（缺省自动推断）",
    )
    patch_parser.add_argument(
        "--from-file", dest="from_file", required=True, help=payload_help
    )
    patch_parser.add_argument(
        "--base-sha",
        dest="base_sha",
        required=True,
        help="现有文档 CAS 基线（来自 keys 的 file_sha256）",
    )
    _ed_add_origin_flag(patch_parser)
    _ed_finish_subparser(patch_parser, ed_cmd_patch)

    signal_parser = subparsers.add_parser(
        "signal",
        help="F3 信号：--observe 观察窗（observations.json）或 --helpful/--harmful（stats.json）；0 Markdown 写盘",
    )
    signal_group = signal_parser.add_mutually_exclusive_group(required=True)
    signal_group.add_argument(
        "--observe", dest="observe", metavar="TOPIC_KEY", default=None,
        help="1A 观察窗 topic_key（需 --label 与 --session-id）",
    )
    signal_group.add_argument(
        "--helpful", dest="helpful", metavar="LESSON_ID", default=None,
        help="课程 helpful 反馈计数（仅写 stats.json）",
    )
    signal_group.add_argument(
        "--harmful", dest="harmful", metavar="LESSON_ID", default=None,
        help="课程 harmful 反馈计数（仅写 stats.json）",
    )
    signal_parser.add_argument("--label", default=None, help="观察标签（--observe 必填）")
    signal_parser.add_argument(
        "--session-id", dest="session_id", default=None, help="会话 id（--observe 必填，去重）"
    )
    signal_parser.add_argument(
        "--entity-id", dest="entity_id", default=None, help="可选 entity_id"
    )
    signal_parser.add_argument("--key", default=None, help="可选条目 key")
    _ed_finish_subparser(signal_parser, ed_cmd_signal)

    refactor_parser = subparsers.add_parser(
        "refactor", help="四类原子可撤销重构：split-key|merge-keys|move-key|merge-entity"
    )
    refactor_sub = refactor_parser.add_subparsers(
        dest="refactor_command", required=True
    )

    split_parser = refactor_sub.add_parser(
        "split-key", help="把一个条目拆成多个 when 条件变体（原条目沉入 History）"
    )
    split_parser.add_argument("doc_id", help="entity 文档 id")
    split_parser.add_argument("key", help="待拆分条目 key")
    split_parser.add_argument(
        "--into",
        required=True,
        metavar="JSON_OR_FILE",
        help="内联 JSON 或文件路径：[{when, body, ...fields}]（未给字段继承原条目）",
    )
    split_parser.add_argument(
        "--when", default=None, help="原条目 when 消歧（缺省优先默认条目/唯一变体）"
    )
    split_parser.add_argument(
        "--base-sha", dest="base_sha", required=True, help="文档 CAS 基线（keys 的 file_sha256）"
    )
    _ed_add_origin_flag(split_parser)
    _ed_finish_subparser(split_parser, ed_cmd_refactor)

    merge_keys_parser = refactor_sub.add_parser(
        "merge-keys", help="合并 entity 的两个 key（key_b 并入 key_a；冲突沉入 History）"
    )
    merge_keys_parser.add_argument("doc_id", help="entity 文档 id")
    merge_keys_parser.add_argument("key_a", help="保留的 key")
    merge_keys_parser.add_argument("key_b", help="被并入并消失的 key")
    merge_keys_parser.add_argument(
        "--base-sha", dest="base_sha", required=True, help="文档 CAS 基线（keys 的 file_sha256）"
    )
    _ed_add_origin_flag(merge_keys_parser)
    _ed_finish_subparser(merge_keys_parser, ed_cmd_refactor)

    move_key_parser = refactor_sub.add_parser(
        "move-key", help="把一个 key 的全部 when 变体移入另一个 entity（两文档均 CAS）"
    )
    move_key_parser.add_argument("src_doc_id", help="源 entity 文档 id")
    move_key_parser.add_argument("key", help="待迁移条目 key")
    move_key_parser.add_argument(
        "--to", dest="to_doc_id", required=True, help="目标 entity 文档 id"
    )
    move_key_parser.add_argument(
        "--base-sha", dest="base_sha", required=True, help="源文档 CAS 基线"
    )
    move_key_parser.add_argument(
        "--dst-base-sha", dest="dst_base_sha", required=True, help="目标文档 CAS 基线"
    )
    _ed_add_origin_flag(move_key_parser)
    _ed_finish_subparser(move_key_parser, ed_cmd_refactor)

    merge_entity_parser = refactor_sub.add_parser(
        "merge-entity", help="把源 entity 合并进目标 entity（列表并集、条目迁移、源文档删除）"
    )
    merge_entity_parser.add_argument("src_doc_id", help="被合并（将删除）的 entity 文档 id")
    merge_entity_parser.add_argument(
        "--into", dest="into_doc_id", required=True, help="目标 entity 文档 id"
    )
    merge_entity_parser.add_argument(
        "--base-sha", dest="base_sha", required=True, help="源文档 CAS 基线"
    )
    merge_entity_parser.add_argument(
        "--dst-base-sha", dest="dst_base_sha", required=True, help="目标文档 CAS 基线"
    )
    _ed_add_origin_flag(merge_entity_parser)
    _ed_finish_subparser(merge_entity_parser, ed_cmd_refactor)

    retire_parser = subparsers.add_parser(
        "retire", help="退场：entity→archived / lesson→retired；--key 退场单个条目（沉入 History）"
    )
    retire_parser.add_argument("doc_id", help="文档 id")
    retire_parser.add_argument("--key", default=None, help="仅退场该条目（仅 entity）")
    retire_parser.add_argument(
        "--when", default=None, help="与 --key 同用：消歧同 key 多 when 变体"
    )
    retire_parser.add_argument(
        "--base-sha", dest="base_sha", required=True, help="文档 CAS 基线（keys 的 file_sha256）"
    )
    _ed_add_origin_flag(retire_parser)
    _ed_finish_subparser(retire_parser, ed_cmd_retire)

    purge_parser = subparsers.add_parser(
        "purge",
        help="崩溃安全彻底抹除：--dry-run → --yes --plan-token <tok>；--resume 幂等续跑",
    )
    purge_parser.add_argument(
        "target", nargs="?", default=None, help="doc_id 或 entity:<id> / lesson:<id>"
    )
    purge_parser.add_argument("--key", default=None, help="键级抹除（仅 entity）")
    purge_parser.add_argument(
        "--observation", default=None, metavar="TOPIC_KEY", help="仅清理观察窗该 topic_key"
    )
    purge_parser.add_argument(
        "--dry-run", dest="dry_run", action="store_true", help="只输出确定性计划与 plan_token（零写盘）"
    )
    purge_parser.add_argument("--yes", action="store_true", help="确认执行（需配 --plan-token）")
    purge_parser.add_argument(
        "--plan-token", dest="plan_token", default=None, help="--dry-run 返回的 plan_token"
    )
    purge_parser.add_argument(
        "--resume", action="store_true", help="按 purge-pending.json 幂等续跑至清净"
    )
    _ed_finish_subparser(purge_parser, ed_cmd_purge)

    undo_parser = subparsers.add_parser(
        "undo", help="应用最新 committed undo 条目；--discard-pending --yes 丢弃未决 pending"
    )
    undo_parser.add_argument(
        "--discard-pending",
        dest="discard_pending",
        action="store_true",
        help="丢弃未决 pending 标记（必须配 --yes；不恢复文件）",
    )
    undo_parser.add_argument(
        "--yes", action="store_true", help="显式确认 --discard-pending"
    )
    _ed_finish_subparser(undo_parser, ed_cmd_undo)

    migrate_parser = subparsers.add_parser(
        "migrate-janus",
        help="只读稳态快照迁移旧 janus-memory（--dry-run → --apply --plan-token <tok>）",
    )
    migrate_parser.add_argument(
        "--source",
        required=True,
        metavar="DB",
        help="旧 janus-memory SQLite 库路径（严格只读；自动附带同目录 -wal/-shm）",
    )
    migrate_parser.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        help="只输出确定性分类清单与绑定快照的 plan_token（零写盘；缺省模式）",
    )
    migrate_parser.add_argument(
        "--apply",
        dest="apply",
        action="store_true",
        help="按 --plan-token 原子落盘并刷新索引与绑定地图",
    )
    migrate_parser.add_argument(
        "--plan-token",
        dest="plan_token",
        default=None,
        help="--dry-run 返回的 plan_token（--apply 必填）",
    )
    migrate_parser.add_argument(
        "--include-sensitive",
        dest="include_sensitive",
        action="store_true",
        help="显式导入 sensitive_opt_in 项（强制 sensitivity: private）",
    )
    migrate_parser.add_argument(
        "--agents-md",
        dest="agents_md",
        default=None,
        help="AGENTS.md 重复过滤来源（默认 ~/.config/opencode/AGENTS.md 若存在）",
    )
    migrate_parser.add_argument(
        "--topicdock-dir",
        dest="topicdock_dir",
        default=None,
        help="只读 TopicDock 存储目录（默认 ~/.topicdock 若存在；永不写入）",
    )
    _ed_finish_subparser(migrate_parser, ed_cmd_migrate_janus)
    return parser


def main(argv: list | None = None) -> int:
    """experiencedock CLI 入口；返回进程退出码（--help 0；argparse 用法错误 2）。"""
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    argv_has_json = "--json" in raw_argv
    parser = _build_parser()
    try:
        args = parser.parse_args(raw_argv)
    except _EdUsageError as exc:
        message = str(exc)
        if argv_has_json:
            sys.stdout.write(
                json.dumps(
                    ed_usage_error_envelope(message),
                    ensure_ascii=False,
                    indent=2,
                    sort_keys=True,
                )
                + "\n"
            )
        else:
            sys.stderr.write(f"experiencedock: 用法错误: {message}\n")
        return EXIT_USAGE_ERROR
    except SystemExit as exc:
        code = exc.code
        if code is None:
            return EXIT_OK
        if isinstance(code, int):
            return code
        return EXIT_USAGE_ERROR
    as_json = bool(getattr(args, "json", False))
    try:
        result, code = args.handler(args)
    except Exception as exc:  # 兜底：ed 异常按退出码契约映射，绝不裸 traceback
        envelope = ed_error_envelope(exc)
        error_info = envelope["error"]
        if as_json:
            sys.stdout.write(
                json.dumps(envelope, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
            )
        elif isinstance(exc, EdUsageError):
            sys.stderr.write(f"experiencedock: 用法错误: {error_info['message']}\n")
        else:
            sys.stdout.write(
                ed_format_error_human(
                    error_info["kind"], error_info["exit_code"], error_info["message"]
                )
                + "\n"
            )
        return error_info["exit_code"]
    if as_json:
        sys.stdout.write(
            json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        )
    else:
        text = ed_format_human(result, getattr(args, "command", None))
        sys.stdout.write(text if text.endswith("\n") else text + "\n")
    return code


if __name__ == "__main__":
    raise SystemExit(main())

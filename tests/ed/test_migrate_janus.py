"""ExperienceDock MS8 测试：只读稳态快照 `migrate-janus` 迁移器（C6/F5/AC8）。

隔离 HOME / cwd / XDG_STATE_HOME / EXPERIENCEDOCK_DIR 与 `tempfile.tempdir` 到临时
目录；所有源库均为**合成 SQLite 夹具**（精确复刻 §1.1 真实列名），绝不触碰真实
`~/.local/share/janus-agent/**`、`~/.experiencedock/**` 或 `~/.topicdock/**`。
P0 断言：源目录三文件迁移前后 SHA-256 与 `(mtime_ns, size)` 逐字节一致；任何退出
路径（成功/校验错误/integrity 失败/注入异常）临时快照目录残留 = 0；敏感与未归类项
静默落入 normal 触发器/2B 地图 = 0；导入后 `experiencedock doctor` 报 `clean == True`。
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import sqlite3
import stat as stat_module
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import experiencedock as ed

from tests.ed.test_store_codec import EdTestCase, hash_tree

_REPO_ROOT = Path(__file__).resolve().parents[2]
_CLI_PATH = _REPO_ROOT / "scripts" / "experiencedock.py"

_CREATE_PREFS_SQL = (
    "CREATE TABLE user_preferences ("
    "id INTEGER PRIMARY KEY, namespace TEXT NOT NULL DEFAULT 'default', "
    "key TEXT NOT NULL, value TEXT NOT NULL DEFAULT '', "
    "sensitive INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'active', "
    "created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
)
_CREATE_ITEMS_SQL = (
    "CREATE TABLE experience_items ("
    "id INTEGER PRIMARY KEY, session_experience_id INTEGER, "
    "namespace TEXT NOT NULL DEFAULT 'default', topic_key TEXT NOT NULL, "
    "title TEXT NOT NULL, one_line_summary TEXT NOT NULL DEFAULT '', "
    "applicability TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'active', "
    "sensitive_fields TEXT NOT NULL DEFAULT '[]', "
    "created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
)


def _pref(
    row_id,
    key,
    value,
    *,
    sensitive=0,
    status="active",
    updated_at=None,
    namespace="default",
):
    return {
        "id": row_id,
        "namespace": namespace,
        "key": key,
        "value": value,
        "sensitive": sensitive,
        "status": status,
        "created_at": updated_at or "2026-01-01T00:00:00Z",
        "updated_at": updated_at or "2026-01-01T00:00:00Z",
    }


def _item(
    row_id,
    topic_key,
    title,
    summary,
    *,
    applicability="",
    status="active",
    sensitive_fields="[]",
    updated_at=None,
):
    return {
        "id": row_id,
        "session_experience_id": 100 + row_id,
        "namespace": "default",
        "topic_key": topic_key,
        "title": title,
        "one_line_summary": summary,
        "applicability": applicability,
        "status": status,
        "sensitive_fields": sensitive_fields,
        "created_at": updated_at or "2026-01-01T00:00:00Z",
        "updated_at": updated_at or "2026-01-01T00:00:00Z",
    }


DEFAULT_PREFS = (
    _pref(
        1,
        "健康档案",
        "血压体检记录，每日降压药",
        sensitive=1,
        updated_at="2026-01-01T00:00:00Z",
    ),
    _pref(2, "收入记录", "月收入与工资明细", updated_at="2026-01-02T00:00:00Z"),
    _pref(
        3,
        "engineering.review_rule",
        "代码必须写测试",
        updated_at="2026-01-03T00:00:00Z",
    ),
    _pref(
        4,
        "impact-verification-rule",
        "任何影响面都需验证",
        updated_at="2026-01-04T00:00:00Z",
    ),
    _pref(5, "咖啡口味偏好", "喜欢浅烘", updated_at="2026-01-05T00:00:00Z"),
    _pref(
        6,
        "shopping.belt.budget_cny",
        "预算 300 元",
        updated_at="2026-01-06T00:00:00Z",
    ),
    _pref(7, "耳机预算", "500 元以内", updated_at="2026-01-07T00:00:00Z"),
    _pref(8, "选购权重", "降噪优先", updated_at="2026-01-08T00:00:00Z"),
    _pref(9, "降噪耳机形态", "入耳式", updated_at="2026-01-09T00:00:00Z"),
    _pref(
        10,
        "body_profile",
        "体重 75kg（早期）",
        updated_at="2026-01-10T08:00:00Z",
    ),
    _pref(
        11,
        "body-basics-profile",
        "体重 72kg（中期）",
        updated_at="2026-02-10T08:00:00Z",
    ),
    _pref(
        12,
        "profile.weight",
        "体重 70kg（最新）",
        updated_at="2026-03-10T08:00:00Z",
    ),
    _pref(
        13,
        "schedule-constraint",
        "工作日 09:00-18:00 在岗",
        updated_at="2026-01-11T00:00:00Z",
    ),
    _pref(14, "是否戴眼镜", "是（近视 400 度）", updated_at="2026-01-12T00:00:00Z"),
    _pref(15, "手机系统", "iOS 18", updated_at="2026-01-13T00:00:00Z"),
    _pref(
        16,
        "外观/瘦脸改善方式",
        "睡眠 + 运动",
        updated_at="2026-01-14T00:00:00Z",
    ),
    _pref(17, "ski_level_child", "中级道", updated_at="2026-01-15T00:00:00Z"),
    _pref(18, "trip_origin", "上海出发", updated_at="2026-01-16T00:00:00Z"),
    _pref(
        19,
        "claude_code_access_context",
        "本机 macOS 终端",
        updated_at="2026-01-17T00:00:00Z",
    ),
    _pref(
        20, "coding_agent_model", "deepseek-v4", updated_at="2026-01-18T00:00:00Z"
    ),
    _pref(21, "misc.note", "随便记一笔", updated_at="2026-01-19T00:00:00Z"),
    _pref(
        22,
        "legacy.archived",
        "旧记录",
        status="inactive",
        updated_at="2025-12-01T00:00:00Z",
    ),
    _pref(23, "profile.hobby", "摄影", updated_at="2026-01-20T00:00:00Z"),
)

DEFAULT_ITEMS = (
    _item(
        1,
        "medical_checkup",
        "年度体检报告",
        "体检各项指标正常",
        applicability="健康管理",
        sensitive_fields='["health"]',
        updated_at="2026-01-21T00:00:00Z",
    ),
    _item(
        2,
        "family_finance",
        "家庭财务",
        "银行账户余额与存款",
        applicability="理财",
        updated_at="2026-01-22T00:00:00Z",
    ),
    _item(
        3,
        "janus-existing-topic",
        "临时调研笔记",
        "一次性调研记录",
        applicability="临时",
        updated_at="2026-01-23T00:00:00Z",
    ),
    _item(
        4,
        "belt_crocodile_verdict",
        "皮带避坑结论",
        "鳄鱼皮带容易翻车，勿重新推",
        applicability="选购皮带时",
        updated_at="2026-01-24T00:00:00Z",
    ),
    _item(
        5,
        "random_idea",
        "零散想法",
        "尚未归类",
        applicability="随便",
        updated_at="2026-01-25T00:00:00Z",
    ),
)

CUSTOM_AGENTS_TEXT = (
    "# 项目约定\n"
    "\n"
    "## 咖啡口味偏好\n"
    "- 浅烘\n"
    "\n"
    "## 代码审查\n"
    "- 双人复核\n"
)

EMPTY_AGENTS_TEXT = "# 项目约定\n\n## 代码审查\n- 双人复核\n"

TOPICDOCK_TOPIC_ID = "janus-existing-topic"

FORBIDDEN_STRINGS = (
    "血压体检记录",
    "健康档案",
    "月收入与工资明细",
    "收入记录",
    "年度体检报告",
    "体检各项指标正常",
    "家庭财务",
    "银行账户余额与存款",
    "代码必须写测试",
    "engineering.review_rule",
    "impact-verification-rule",
    "咖啡口味偏好",
    "喜欢浅烘",
    "shopping.belt.budget_cny",
    "耳机预算",
    "选购权重",
    "降噪耳机形态",
    "janus-existing-topic",
    "临时调研笔记",
    "misc.note",
    "随便记一笔",
    "random_idea",
    "零散想法",
    "尚未归类",
)


def _source_fingerprint(source_dir: Path) -> dict:
    result = {}
    for path in sorted(source_dir.iterdir()):
        stat = path.stat()
        result[path.name] = (
            hashlib.sha256(path.read_bytes()).hexdigest(),
            stat.st_mtime_ns,
            stat.st_size,
        )
    return result


def _json_bytes(payload) -> bytes:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")


class MigrateJanusTestCase(EdTestCase):
    """隔离 XDG_STATE_HOME / tempfile.tempdir 并锁定真实地图刷新接缝。"""

    def setUp(self):
        super().setUp()
        self._orig_xdg_state = os.environ.get("XDG_STATE_HOME")
        self.xdg_dir = self.tmp_root / "xdg-state"
        self.xdg_dir.mkdir()
        os.environ["XDG_STATE_HOME"] = str(self.xdg_dir)
        self.state_dir = self.xdg_dir / "experiencedock"
        self._orig_map_hook = ed.ED_MAP_REFRESH_HOOK
        self._orig_migrate_trace = ed.ED_MIGRATE_TRACE_HOOK
        self._orig_tempdir = tempfile.tempdir
        ed.ED_MAP_REFRESH_HOOK = ed._ed_default_map_refresh_hook
        ed.ED_MIGRATE_TRACE_HOOK = None
        self.residue_dir = self.tmp_root / "migrate-tmp"
        self.residue_dir.mkdir()
        tempfile.tempdir = str(self.residue_dir)
        self.addCleanup(self._restore_migrate_env)

    def _restore_migrate_env(self):
        ed.ED_MAP_REFRESH_HOOK = self._orig_map_hook
        ed.ED_MIGRATE_TRACE_HOOK = self._orig_migrate_trace
        tempfile.tempdir = self._orig_tempdir
        if self._orig_xdg_state is None:
            os.environ.pop("XDG_STATE_HOME", None)
        else:
            os.environ["XDG_STATE_HOME"] = self._orig_xdg_state

    # ----- 公共夹具 -----

    def init_store(self, name="store"):
        store, _created = ed.init_store(
            scope="global", store_dir=str(self.tmp_root / name)
        )
        return store

    def run_cli(self, argv):
        out = io.StringIO()
        err = io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            try:
                code = ed.main(list(argv))
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 1
        return code, out.getvalue(), err.getvalue()

    def run_json(self, argv):
        code, out, err = self.run_cli(argv)
        try:
            payload = json.loads(out)
        except ValueError as exc:
            self.fail(
                f"JSON 输出不可解析（code={code}）: {exc}\nstdout={out!r}\nstderr={err!r}"
            )
        return code, payload, out, err

    def build_source(self, *, name="source", prefs=None, items=None):
        source_dir = self.tmp_root / name
        source_dir.mkdir(parents=True, exist_ok=True)
        db_path = source_dir / "memory.sqlite3"
        conn = sqlite3.connect(str(db_path))
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(_CREATE_PREFS_SQL)
        conn.execute(_CREATE_ITEMS_SQL)
        for row in DEFAULT_PREFS if prefs is None else prefs:
            conn.execute(
                "INSERT INTO user_preferences (id, namespace, key, value, sensitive, "
                "status, created_at, updated_at) VALUES (:id, :namespace, :key, "
                ":value, :sensitive, :status, :created_at, :updated_at)",
                row,
            )
        for row in DEFAULT_ITEMS if items is None else items:
            conn.execute(
                "INSERT INTO experience_items (id, session_experience_id, namespace, "
                "topic_key, title, one_line_summary, applicability, status, "
                "sensitive_fields, created_at, updated_at) VALUES (:id, "
                ":session_experience_id, :namespace, :topic_key, :title, "
                ":one_line_summary, :applicability, :status, :sensitive_fields, "
                ":created_at, :updated_at)",
                row,
            )
        conn.commit()
        self.addCleanup(conn.close)
        self.assertTrue(Path(str(db_path) + "-wal").is_file(), "fixture 应处于活跃 WAL")
        self.assertTrue(Path(str(db_path) + "-shm").is_file(), "fixture 应有 -shm")
        return source_dir, db_path, conn

    def write_agents(self, text=CUSTOM_AGENTS_TEXT, name="custom-agents.md"):
        path = self.tmp_root / name
        path.write_text(text, encoding="utf-8")
        return path

    def write_default_agents(self, text=EMPTY_AGENTS_TEXT):
        path = self.home_dir / ".config" / "opencode" / "AGENTS.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def write_topicdock(self, name="topicdock-store", topic_id=TOPICDOCK_TOPIC_ID):
        root = self.tmp_root / name
        topics = root / "topics"
        topics.mkdir(parents=True, exist_ok=True)
        (topics / f"{topic_id}.md").write_text("# 临时主题\n", encoding="utf-8")
        (root / "topicdock.db").write_bytes(b"topicdock-db-placeholder")
        return root

    def assert_residue_zero(self):
        self.assertEqual(
            list(self.residue_dir.iterdir()), [], "临时快照目录残留必须为 0"
        )

    def store_bytes_scan(self, store):
        blobs = []
        for path in sorted(store.root.rglob("*")):
            if path.is_file():
                blobs.append((path, path.read_bytes()))
        return blobs

    def assert_forbidden_absent(self, store, forbidden=FORBIDDEN_STRINGS):
        for path, data in self.store_bytes_scan(store):
            for needle in forbidden:
                self.assertNotIn(
                    needle.encode("utf-8"),
                    data,
                    f"禁止内容 {needle!r} 泄漏到 {path}",
                )

    def write_registry(self, maps):
        self.state_dir.mkdir(parents=True, exist_ok=True)
        payload = {"schema_version": 1, "maps": list(maps)}
        path = self.state_dir / "managed-maps.json"
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return path

    def bind_map(self, store, name="experiencedock-map.mdc"):
        maps_dir = self.tmp_root / "maps"
        maps_dir.mkdir(exist_ok=True)
        target = maps_dir / name
        self.write_registry(
            [
                {
                    "client": "cursor",
                    "path": str(target),
                    "store_root": str(Path(store.root).resolve()),
                    "sentinel": ed.ED_MAP_SENTINEL,
                }
            ]
        )
        return target

    def dry_run_payload(self, store, db_path, *, extra=()):
        argv = [
            "migrate-janus",
            "--source",
            str(db_path),
            "--dry-run",
            "--store-dir",
            str(store.root),
            "--json",
            *extra,
        ]
        code, payload, _out, err = self.run_json(argv)
        self.assertEqual(code, 0, err + json.dumps(payload, ensure_ascii=False))
        return payload

    def full_argv(self, store, db_path, agents_path, topicdock_dir, *extra):
        return [
            "migrate-janus",
            "--source",
            str(db_path),
            "--store-dir",
            str(store.root),
            "--agents-md",
            str(agents_path),
            "--topicdock-dir",
            str(topicdock_dir),
            *extra,
        ]


# ---------- 1. 快照纪律 ----------


class TestMigrateJanusSnapshot(MigrateJanusTestCase):
    def test_source_immutable_tempdir_0700_and_wal_shm_copied(self):
        source_dir, db_path, _conn = self.build_source()
        store = self.init_store()
        before_source = _source_fingerprint(source_dir)
        before_store = hash_tree(store.root)
        source_dbres = Path(str(db_path) + "-wal")
        source_shm = Path(str(db_path) + "-shm")
        expected_hashes = {
            "db": hashlib.sha256(db_path.read_bytes()).hexdigest(),
            "wal": hashlib.sha256(source_dbres.read_bytes()).hexdigest(),
            "shm": hashlib.sha256(source_shm.read_bytes()).hexdigest(),
        }
        events = []
        created = []

        def hook(event, info):
            events.append((event, info))
            if event == "tempdir_created":
                path = Path(info["path"])
                created.append((path, stat_module.S_IMODE(path.stat().st_mode)))
            if event == "snapshot_ready":
                self.assertEqual(info["files"], expected_hashes)

        ed.ED_MIGRATE_TRACE_HOOK = hook
        payload = self.dry_run_payload(store, db_path)
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0][1], 0o700, "临时快照目录必须是 0700")
        self.assertFalse(created[0][0].exists(), "dry-run 收尾应删除临时目录")
        self.assert_residue_zero()
        self.assertEqual(_source_fingerprint(source_dir), before_source)
        self.assertEqual(hash_tree(store.root), before_store)
        self.assertEqual(payload["source_snapshot"]["files"], expected_hashes)
        self.assertIsNotNone(payload["source_snapshot"]["files"]["wal"])
        self.assertIsNotNone(payload["source_snapshot"]["files"]["shm"])
        self.assertEqual(payload["source_snapshot"]["attempts"], 1)
        self.assertEqual(payload["source_snapshot"]["integrity_check"], "ok")
        self.assertEqual(payload["source_snapshot"]["sha256"], ed._ed_migrate_snapshot_fingerprint(expected_hashes))
        # 分类能看到 WAL 中的行（证明副本确实带上了 -wal）
        self.assertEqual(payload["counts"]["sensitive_opt_in"], 4)
        self.assertIn("snapshot_deleted", [event for event, _ in events])
        self.assertEqual(
            [info["steady"] for event, info in events if event == "copy_attempt"],
            [True],
        )

        # apply 同样保持源库不可变、临时目录零残留
        apply_argv = [
            "migrate-janus",
            "--source",
            str(db_path),
            "--apply",
            "--plan-token",
            payload["plan_token"],
            "--store-dir",
            str(store.root),
            "--json",
        ]
        code, applied, _out, err = self.run_json(apply_argv)
        self.assertEqual(code, 0, err + json.dumps(applied, ensure_ascii=False))
        self.assertTrue(applied["applied"])
        self.assertEqual(_source_fingerprint(source_dir), before_source)
        self.assert_residue_zero()
        self.assertFalse(created[0][0].exists())

    def test_tempdir_cleanup_on_validation_error_and_injected_exception(self):
        source_dir, db_path, _conn = self.build_source()
        store = self.init_store()
        store_before = hash_tree(store.root)

        # (a) 缺失 source → exit 5，0 残留
        code, payload, _out, _err = self.run_json(
            [
                "migrate-janus",
                "--source",
                str(self.tmp_root / "no-such.sqlite3"),
                "--dry-run",
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(code, 5)
        self.assertEqual(payload["error"]["kind"], "NOT_FOUND")
        self.assert_residue_zero()

        # (b) 显式 --agents-md 缺失 → exit 7，0 残留（尚未建临时目录）
        code, payload, _out, _err = self.run_json(
            [
                "migrate-janus",
                "--source",
                str(db_path),
                "--dry-run",
                "--agents-md",
                str(self.tmp_root / "missing-agents.md"),
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(code, 7)
        self.assertEqual(payload["error"]["kind"], "INVALID_INPUT")
        self.assert_residue_zero()

        # (c) 注入 trace 异常（已建副本、已跑 integrity_check）→ exit 1，finally 必删临时目录
        events = []

        def raising_hook(event, info):
            events.append(event)
            if event == "integrity_ok":
                raise RuntimeError("injected-integrity-hook")

        ed.ED_MIGRATE_TRACE_HOOK = raising_hook
        code, payload, _out, _err = self.run_json(
            [
                "migrate-janus",
                "--source",
                str(db_path),
                "--dry-run",
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(code, 1)
        self.assertEqual(payload["error"]["kind"], "ERROR")
        self.assertIn("injected-integrity-hook", payload["error"]["message"])
        self.assertIn("tempdir_created", events)
        self.assertIn("snapshot_deleted", events)
        self.assert_residue_zero()
        self.assertEqual(hash_tree(store.root), store_before)

        # (d) 注入拷贝步骤异常 → exit 1，finally 仍删临时目录
        ed.ED_MIGRATE_TRACE_HOOK = None
        with mock.patch.object(
            ed, "_ed_migrate_copy_file", side_effect=RuntimeError("copy-boom")
        ):
            code, payload, _out, _err = self.run_json(
                [
                    "migrate-janus",
                    "--source",
                    str(db_path),
                    "--dry-run",
                    "--store-dir",
                    str(store.root),
                    "--json",
                ]
            )
        self.assertEqual(code, 1)
        self.assertIn("copy-boom", payload["error"]["message"])
        self.assert_residue_zero()
        self.assertEqual(hash_tree(store.root), store_before)

    def test_tempdir_cleanup_when_created_hook_raises(self):
        source_dir, db_path, _conn = self.build_source()
        store = self.init_store()
        source_before = _source_fingerprint(source_dir)
        store_before = hash_tree(store.root)
        events = []

        def raising_hook(event, info):
            events.append(event)
            if event == "tempdir_created":
                raise RuntimeError("injected-tempdir-created-hook")

        ed.ED_MIGRATE_TRACE_HOOK = raising_hook
        code, payload, _out, _err = self.run_json(
            [
                "migrate-janus",
                "--source",
                str(db_path),
                "--dry-run",
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(code, 1)
        self.assertEqual(payload["error"]["kind"], "ERROR")
        self.assertIn("injected-tempdir-created-hook", payload["error"]["message"])
        self.assertEqual(events, ["tempdir_created", "snapshot_deleted"])
        self.assert_residue_zero()
        self.assertEqual(_source_fingerprint(source_dir), source_before)
        self.assertEqual(hash_tree(store.root), store_before)

    def test_integrity_check_failure_is_structured_and_deletes_tempdir(self):
        bad_dir = self.tmp_root / "broken-source"
        bad_dir.mkdir()
        bad_db = bad_dir / "memory.sqlite3"
        bad_db.write_bytes(b"this is not a sqlite database at all\n" * 64)
        before = _source_fingerprint(bad_dir)
        store = self.init_store()
        store_before = hash_tree(store.root)
        code, payload, _out, _err = self.run_json(
            [
                "migrate-janus",
                "--source",
                str(bad_db),
                "--dry-run",
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(code, 1)
        self.assertEqual(payload["error"]["kind"], "ERROR")
        self.assertIn("integrity_check", payload["error"]["message"])
        self.assertEqual(_source_fingerprint(bad_dir), before)
        self.assertEqual(hash_tree(store.root), store_before)
        self.assert_residue_zero()

    def test_source_steady_state_retries_and_instability_error(self):
        _source_dir, db_path, _conn = self.build_source()
        store = self.init_store()
        original_state = ed._ed_migrate_source_state
        counter = {"calls": 0}

        def flaky_state(parts):
            counter["calls"] += 1
            state = original_state(parts)
            if counter["calls"] % 2 == 0:  # 每次 copy 之后的复核看到变化
                db_state = state["db"]
                return dict(state, db=(db_state[0] + 1, db_state[1]))
            return state

        with mock.patch.object(ed, "_ed_migrate_source_state", side_effect=flaky_state):
            code, payload, _out, _err = self.run_json(
                [
                    "migrate-janus",
                    "--source",
                    str(db_path),
                    "--dry-run",
                    "--store-dir",
                    str(store.root),
                    "--json",
                ]
            )
        self.assertEqual(code, 1)
        self.assertIn("不稳定", payload["error"]["message"])
        self.assertEqual(counter["calls"], 6, "3 次尝试 × 前后各 1 次状态快照")
        self.assert_residue_zero()

        # 仅第 1 次尝试不稳定，第 2 次稳定 → attempts == 2
        counter2 = {"calls": 0}

        def once_flaky(parts):
            counter2["calls"] += 1
            state = original_state(parts)
            if counter2["calls"] == 2:
                db_state = state["db"]
                return dict(state, db=(db_state[0] + 1, db_state[1]))
            return state

        with mock.patch.object(ed, "_ed_migrate_source_state", side_effect=once_flaky):
            code, payload, _out, _err = self.run_json(
                [
                    "migrate-janus",
                    "--source",
                    str(db_path),
                    "--dry-run",
                    "--store-dir",
                    str(store.root),
                    "--json",
                ]
            )
        self.assertEqual(code, 0)
        self.assertEqual(payload["source_snapshot"]["attempts"], 2)
        self.assert_residue_zero()


# ---------- 2. 确定性分类 ----------


class TestMigrateJanusClassification(MigrateJanusTestCase):
    def setUp(self):
        super().setUp()
        self.source_dir, self.db_path, self.conn = self.build_source()
        self.agents_path = self.write_agents()
        self.topicdock_dir = self.write_topicdock()
        self.store = self.init_store()

    def _argv(self, *extra):
        return self.full_argv(
            self.store,
            self.db_path,
            self.agents_path,
            self.topicdock_dir,
            "--dry-run",
            "--json",
            *extra,
        )

    def test_classification_buckets_mapping_and_weight_merge(self):
        td_before = hash_tree(self.topicdock_dir)
        source_before = _source_fingerprint(self.source_dir)
        store_before = hash_tree(self.store.root)
        code, payload, _out, err = self.run_json(self._argv())
        self.assertEqual(code, 0, err)
        self.assertEqual(payload["schema_version"], 1)
        self.assertEqual(payload["status"], "OK")
        self.assertEqual(payload["command"], "migrate-janus")
        self.assertEqual(payload["mode"], "dry-run")
        self.assertTrue(payload["dry_run"])
        self.assertFalse(payload["applied"])
        self.assertFalse(payload["map_refreshed"])
        self.assertEqual(payload["files"], [])
        self.assertRegex(payload["plan_token"], r"^[0-9a-f]{64}$")

        sensitive = {row["key"]: row for row in payload["sensitive_opt_in"]}
        self.assertEqual(
            set(sensitive),
            {"健康档案", "收入记录", "medical_checkup", "family_finance"},
        )
        self.assertEqual(sensitive["健康档案"]["reason"], "sensitive_flag")
        self.assertEqual(sensitive["收入记录"]["reason"], "sensitive_regex:收入")
        self.assertEqual(sensitive["medical_checkup"]["reason"], "sensitive_fields")
        self.assertEqual(sensitive["family_finance"]["reason"], "sensitive_regex:银行")
        for row in sensitive.values():
            self.assertFalse(row["imported"])

        covered = {row["key"] for row in payload["covered_by_agents_md"]}
        self.assertEqual(
            covered,
            {"engineering.review_rule", "impact-verification-rule", "咖啡口味偏好"},
        )
        self.assertTrue(
            all(
                row["reason"] == "covered_by_agents_md"
                for row in payload["covered_by_agents_md"]
            )
        )
        ephemeral = {row["key"] for row in payload["ephemeral_or_topicdock"]}
        self.assertEqual(
            ephemeral,
            {
                "shopping.belt.budget_cny",
                "耳机预算",
                "选购权重",
                "降噪耳机形态",
                TOPICDOCK_TOPIC_ID,
            },
        )
        self.assertTrue(
            all(
                row["reason"] == "ephemeral_or_topicdock"
                for row in payload["ephemeral_or_topicdock"]
            )
        )
        unclassified = {row["key"] for row in payload["unclassified_review"]}
        self.assertEqual(unclassified, {"misc.note", "random_idea"})
        self.assertEqual(
            payload["inactive"], {"preferences": 1, "experience_items": 0, "count": 1}
        )
        lesson_relpath_expected = (
            "lessons/belt-crocodile-verdict-"
            + _lesson_digest(4, "belt_crocodile_verdict")
            + ".md"
        )
        self.assertEqual(
            payload["base_shas"],
            {
                "entities/self.md": None,
                "entities/family.md": None,
                "entities/env-local.md": None,
                lesson_relpath_expected: None,
            },
        )

        weight = payload["weight_merge"]
        self.assertEqual(weight["target_key"], "body.weight")
        self.assertEqual(weight["reason"], "migrate-janus merge")
        self.assertEqual(weight["active"]["source_key"], "profile.weight")
        self.assertEqual(weight["active"]["updated_at"], "2026-03-10")
        self.assertEqual(
            [row["source_key"] for row in weight["sunk"]],
            ["body_profile", "body-basics-profile"],
        )

        targets = {row["relpath"]: row for row in payload["mapped"]["targets"]}
        self.assertEqual(
            set(targets),
            {
                "entities/self.md",
                "entities/family.md",
                "entities/env-local.md",
                "lessons/belt-crocodile-verdict-" + _lesson_digest(4, "belt_crocodile_verdict") + ".md",
            },
        )
        self_entry = targets["entities/self.md"]
        self.assertEqual(self_entry["title"], "本人")
        by_key = {}
        for row in self_entry["entries"]:
            by_key.setdefault(row["target_key"], []).append(row)
        self.assertEqual(
            set(by_key),
            {
                "body.weight",
                "schedule-constraint",
                "wear-glasses",
                "phone-os",
                "appearance-improvement",
                "profile.hobby",
            },
        )
        weight_rows = by_key["body.weight"]
        active_rows = [r for r in weight_rows if r["role"] == "active"]
        history_rows = [r for r in weight_rows if r["role"] == "history"]
        self.assertEqual(len(active_rows), 1)
        self.assertEqual(active_rows[0]["source_key"], "profile.weight")
        self.assertEqual(
            [r["source_key"] for r in history_rows],
            ["body_profile", "body-basics-profile"],
        )
        self.assertTrue(
            all(r["reason"] == "migrate-janus merge" for r in history_rows)
        )
        self.assertEqual(
            {row["target_key"] for row in targets["entities/family.md"]["entries"]},
            {"ski_level_child", "trip_origin"},
        )
        self.assertEqual(
            {row["target_key"] for row in targets["entities/env-local.md"]["entries"]},
            {"claude_code_access_context", "coding_agent_model"},
        )
        lesson = next(
            row for row in payload["mapped"]["targets"] if row["kind"] == "lesson"
        )
        self.assertEqual(lesson["title"], "皮带避坑结论")
        self.assertEqual(lesson["origin"], "migrated")
        self.assertEqual(lesson["domain"], "life")
        self.assertEqual(lesson["sensitivity"], "normal")
        self.assertEqual(lesson["source"], "experience_items")

        counts = payload["counts"]
        self.assertEqual(counts["sensitive_opt_in"], 4)
        self.assertEqual(counts["covered_by_agents_md"], 3)
        self.assertEqual(counts["ephemeral_or_topicdock"], 5)
        self.assertEqual(counts["unclassified_review"], 2)
        self.assertEqual(counts["inactive"], 1)
        self.assertEqual(counts["mapped_entities"], 3)
        self.assertEqual(counts["mapped_entity_entries"], 12)
        self.assertEqual(counts["mapped_lessons"], 1)
        self.assertEqual(counts["planned_changes"], 4)

        # dry-run 零写盘：store / 源库 / topicdock 目录 / AGENTS 文件字节不变
        self.assertEqual(hash_tree(self.store.root), store_before)
        self.assertEqual(_source_fingerprint(self.source_dir), source_before)
        self.assertEqual(hash_tree(self.topicdock_dir), td_before)
        self.assertEqual(payload["topicdock"]["used"], True)
        self.assertEqual(payload["topicdock"]["topic_count"], 1)
        self.assertEqual(payload["agents_md"]["exists"], True)
        self.assertEqual(payload["agents_md"]["heading_count"], 3)
        self.assert_residue_zero()

    def test_default_agents_md_absent_then_present(self):
        code, payload, _out, err = self.run_json(
            [
                "migrate-janus",
                "--source",
                str(self.db_path),
                "--dry-run",
                "--store-dir",
                str(self.store.root),
                "--topicdock-dir",
                str(self.topicdock_dir),
                "--json",
            ]
        )
        self.assertEqual(code, 0, err)
        default_path = self.home_dir / ".config" / "opencode" / "AGENTS.md"
        self.assertEqual(payload["agents_md"]["path"], str(default_path))
        self.assertFalse(payload["agents_md"]["exists"])
        covered = {row["key"] for row in payload["covered_by_agents_md"]}
        self.assertEqual(
            covered, {"engineering.review_rule", "impact-verification-rule"}
        )
        unclassified = {row["key"] for row in payload["unclassified_review"]}
        self.assertIn("咖啡口味偏好", unclassified)
        token_absent = payload["plan_token"]

        self.write_default_agents("## 咖啡口味偏好\n- 浅烘\n")
        code, payload2, _out, err = self.run_json(
            [
                "migrate-janus",
                "--source",
                str(self.db_path),
                "--dry-run",
                "--store-dir",
                str(self.store.root),
                "--topicdock-dir",
                str(self.topicdock_dir),
                "--json",
            ]
        )
        self.assertEqual(code, 0, err)
        self.assertTrue(payload2["agents_md"]["exists"])
        self.assertEqual(payload2["agents_md"]["path"], str(default_path))
        covered2 = {row["key"] for row in payload2["covered_by_agents_md"]}
        self.assertIn("咖啡口味偏好", covered2)
        self.assertNotIn(
            "咖啡口味偏好",
            {row["key"] for row in payload2["unclassified_review"]},
        )
        self.assertNotEqual(payload2["plan_token"], token_absent)
        self.assert_residue_zero()

    def test_default_topicdock_dir_only_read_when_marker_exists(self):
        argv_no_td = [
            "migrate-janus",
            "--source",
            str(self.db_path),
            "--dry-run",
            "--agents-md",
            str(self.agents_path),
            "--store-dir",
            str(self.store.root),
            "--json",
        ]
        code, payload, _out, err = self.run_json(argv_no_td)
        self.assertEqual(code, 0, err)
        self.assertFalse(payload["topicdock"]["used"])
        self.assertEqual(payload["topicdock"]["path"], str(self.home_dir / ".topicdock"))
        self.assertNotIn(
            TOPICDOCK_TOPIC_ID,
            {row["key"] for row in payload["ephemeral_or_topicdock"]},
        )
        self.assertIn(
            TOPICDOCK_TOPIC_ID, {row["key"] for row in payload["unclassified_review"]}
        )

        # 默认 topicdock store 标记存在（临时 HOME 下）→ 只读其 topics/*.md
        td_default = self.home_dir / ".topicdock"
        (td_default / "topics").mkdir(parents=True)
        (td_default / "topics" / f"{TOPICDOCK_TOPIC_ID}.md").write_text(
            "# 主题\n", encoding="utf-8"
        )
        td_before = hash_tree(td_default)
        code, payload2, _out, err = self.run_json(argv_no_td)
        self.assertEqual(code, 0, err)
        self.assertTrue(payload2["topicdock"]["used"])
        self.assertEqual(payload2["topicdock"]["topic_count"], 1)
        self.assertIn(
            TOPICDOCK_TOPIC_ID,
            {row["key"] for row in payload2["ephemeral_or_topicdock"]},
        )
        self.assertEqual(hash_tree(td_default), td_before)
        self.assert_residue_zero()

    def test_include_sensitive_dry_run_reports_private_targets_zero_writes(self):
        store_before = hash_tree(self.store.root)
        code, payload, _out, err = self.run_json(
            self._argv("--include-sensitive")
        )
        self.assertEqual(code, 0, err)
        sensitive = {row["key"]: row for row in payload["sensitive_opt_in"]}
        self.assertTrue(all(row["imported"] for row in sensitive.values()))
        self.assertEqual(
            sensitive["健康档案"]["target"], "entities/migrated-sensitive.md"
        )
        self.assertEqual(sensitive["收入记录"]["target"], "entities/migrated-sensitive.md")
        self.assertTrue(sensitive["medical_checkup"]["target"].startswith("lessons/"))
        self.assertTrue(sensitive["family_finance"]["target"].startswith("lessons/"))

        targets = {row["relpath"]: row for row in payload["mapped"]["targets"]}
        self.assertIn("entities/migrated-sensitive.md", targets)
        private_entity = targets["entities/migrated-sensitive.md"]
        self.assertEqual(private_entity["sensitivity"], "private")
        self.assertTrue(
            all(row["sensitivity"] == "private" for row in private_entity["entries"])
        )
        lessons = [row for row in payload["mapped"]["targets"] if row["kind"] == "lesson"]
        self.assertEqual(len(lessons), 3)
        private_lessons = [row for row in lessons if row["sensitivity"] == "private"]
        self.assertEqual(len(private_lessons), 2)
        self.assertEqual(payload["counts"]["mapped_entities"], 4)
        self.assertEqual(payload["counts"]["mapped_lessons"], 3)
        self.assertEqual(payload["counts"]["planned_changes"], 7)
        self.assertEqual(payload["counts"]["mapped_entity_entries"], 14)
        self.assertEqual(hash_tree(self.store.root), store_before)
        self.assert_residue_zero()


def _lesson_digest(source_id: int, topic_key: str) -> str:
    raw = f"experience_items:{source_id}:{topic_key}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]


# ---------- 3. plan_token 与落盘 ----------


class TestMigrateJanusTokenAndApply(MigrateJanusTestCase):
    def _prepare(self, *, name="store", map_bound=False):
        source_dir, db_path, conn = self.build_source()
        agents_path = self.write_agents()
        topicdock_dir = self.write_topicdock()
        store = self.init_store(name=name)
        map_path = self.bind_map(store) if map_bound else None
        return {
            "source_dir": source_dir,
            "db_path": db_path,
            "conn": conn,
            "agents_path": agents_path,
            "topicdock_dir": topicdock_dir,
            "store": store,
            "map_path": map_path,
        }

    def _dry(self, ctx, *extra):
        code, payload, _out, err = self.run_json(
            self.full_argv(
                ctx["store"],
                ctx["db_path"],
                ctx["agents_path"],
                ctx["topicdock_dir"],
                "--dry-run",
                "--json",
                *extra,
            )
        )
        self.assertEqual(code, 0, err)
        return payload

    def _apply(self, ctx, token, *extra):
        return self.run_json(
            self.full_argv(
                ctx["store"],
                ctx["db_path"],
                ctx["agents_path"],
                ctx["topicdock_dir"],
                "--apply",
                "--plan-token",
                token,
                "--json",
                *extra,
            )
        )

    def test_token_bound_to_snapshot_and_tamper_rejected(self):
        ctx = self._prepare()
        store = ctx["store"]
        plan = self._dry(ctx)
        store_before = hash_tree(store.root)
        source_before = _source_fingerprint(ctx["source_dir"])

        # 篡改 token → STALE_BASE exit 4 零写盘
        bad = plan["plan_token"][:-1] + (
            "0" if plan["plan_token"][-1] != "0" else "1"
        )
        code, payload, _out, _err = self._apply(ctx, bad)
        self.assertEqual(code, 4)
        self.assertEqual(payload["error"]["kind"], "STALE_BASE")
        self.assertEqual(payload["error"]["exit_code"], 4)
        self.assertEqual(hash_tree(store.root), store_before)
        self.assert_residue_zero()

        # 源库在 dry-run 后变更（新增一行）→ 旧 token 失配 exit 4 零写盘
        ctx["conn"].execute(
            "INSERT INTO user_preferences (id, namespace, key, value, sensitive, "
            "status, created_at, updated_at) VALUES (99, 'default', 'misc.changed', "
            "'新增变更行', 0, 'active', '2026-02-01T00:00:00Z', "
            "'2026-02-01T00:00:00Z')"
        )
        ctx["conn"].commit()
        self.assertNotEqual(_source_fingerprint(ctx["source_dir"]), source_before)
        code, payload, _out, _err = self._apply(ctx, plan["plan_token"])
        self.assertEqual(code, 4)
        self.assertEqual(payload["error"]["kind"], "STALE_BASE")
        self.assertEqual(hash_tree(store.root), store_before)
        self.assert_residue_zero()

        # 新快照的新 token 可用，但换 --include-sensitive 组合 → 失配 exit 4
        fresh = self._dry(ctx)
        self.assertNotEqual(fresh["plan_token"], plan["plan_token"])
        self.assertIn(
            "misc.changed", {row["key"] for row in fresh["unclassified_review"]}
        )
        code, payload, _out, _err = self._apply(
            ctx, fresh["plan_token"], "--include-sensitive"
        )
        self.assertEqual(code, 4)
        self.assertEqual(payload["error"]["kind"], "STALE_BASE")
        self.assertEqual(hash_tree(store.root), store_before)
        self.assert_residue_zero()

    def test_apply_lands_mapped_docs_history_origin_index_map_and_doctor_clean(self):
        ctx = self._prepare(map_bound=True)
        store = ctx["store"]
        map_path = ctx["map_path"]
        source_before = _source_fingerprint(ctx["source_dir"])
        td_before = hash_tree(ctx["topicdock_dir"])
        plan = self._dry(ctx)

        code, payload, _out, err = self._apply(ctx, plan["plan_token"])
        self.assertEqual(code, 0, err + json.dumps(payload, ensure_ascii=False))
        self.assertEqual(payload["schema_version"], 1)
        self.assertEqual(payload["status"], "OK")
        self.assertEqual(payload["mode"], "apply")
        self.assertFalse(payload["dry_run"])
        self.assertTrue(payload["applied"])
        self.assertEqual(payload["origin"], "migrated")
        self.assertEqual(payload["undo_state"], "committed")
        self.assertEqual(payload["undo_slots_created"], 1)
        self.assertIsNotNone(payload["undo_entry_id"])
        relpaths = [item["relpath"] for item in payload["files"]]
        lesson_relpath = next(
            item["relpath"]
            for item in plan["mapped"]["targets"]
            if item["kind"] == "lesson"
        )
        self.assertEqual(
            relpaths,
            sorted(
                [
                    "entities/env-local.md",
                    "entities/family.md",
                    "entities/self.md",
                    lesson_relpath,
                ]
            ),
        )
        self.assertTrue(relpaths[-1].startswith("lessons/"))
        self.assertEqual(payload["affected_docs"], relpaths)
        self.assertTrue(all(item["file_sha256"] for item in payload["files"]))
        self.assertTrue(payload["map_refreshed"])
        self.assertEqual(_source_fingerprint(ctx["source_dir"]), source_before)
        self.assertEqual(hash_tree(ctx["topicdock_dir"]), td_before)
        self.assert_residue_zero()

        # --- 实体文档内容 ---
        self_doc = ed.read_entity_doc(store, "self")
        self.assertEqual(self_doc.title, "本人")
        active = {entry.key: entry for entry in self_doc.active}
        self.assertEqual(
            set(active),
            {
                "body.weight",
                "schedule-constraint",
                "wear-glasses",
                "phone-os",
                "appearance-improvement",
                "profile.hobby",
            },
        )
        self.assertEqual(active["body.weight"].body, "体重 70kg（最新）")
        self.assertEqual(active["body.weight"].updated_at, "2026-03-10")
        self.assertEqual(active["wear-glasses"].body, "是（近视 400 度）")
        self.assertEqual(active["phone-os"].body, "iOS 18")
        self.assertEqual(active["appearance-improvement"].body, "睡眠 + 运动")
        self.assertEqual(active["profile.hobby"].body, "摄影")
        self.assertEqual(active["schedule-constraint"].body, "工作日 09:00-18:00 在岗")
        self.assertTrue(all(entry.origin == "migrated" for entry in self_doc.active))
        self.assertEqual(len(self_doc.history), 2)
        history_by_date = {record.updated_at: record for record in self_doc.history}
        self.assertEqual(set(history_by_date), {"2026-01-10", "2026-02-10"})
        self.assertEqual(history_by_date["2026-01-10"].body, "体重 75kg（早期）")
        self.assertEqual(history_by_date["2026-02-10"].body, "体重 72kg（中期）")
        for record in self_doc.history:
            self.assertEqual(record.key, "body.weight")
            self.assertEqual(record.reason, "migrate-janus merge")
            self.assertEqual(record.origin, "migrated")

        family_doc = ed.read_entity_doc(store, "family")
        self.assertEqual(
            {entry.key for entry in family_doc.active},
            {"ski_level_child", "trip_origin"},
        )
        self.assertTrue(all(e.origin == "migrated" for e in family_doc.active))
        env_doc = ed.read_entity_doc(store, "env-local")
        self.assertEqual(
            {entry.key for entry in env_doc.active},
            {"claude_code_access_context", "coding_agent_model"},
        )
        self.assertTrue(all(e.origin == "migrated" for e in env_doc.active))
        self.assertFalse((store.entities_dir / "migrated-sensitive.md").exists())

        lesson_files = sorted(store.lessons_dir.glob("*.md"))
        self.assertEqual(len(lesson_files), 1)
        lesson_id = lesson_files[0].name[:-3]
        lesson = ed.read_lesson_doc(store, lesson_id)
        self.assertEqual(lesson.title, "皮带避坑结论")
        self.assertEqual(lesson.origin, "migrated")
        self.assertEqual(lesson.domain, "life")
        self.assertEqual(lesson.status, "active")
        self.assertEqual(lesson.sensitivity, "normal")
        self.assertEqual(lesson.freshness, "evergreen")
        self.assertIn("勿重新推", lesson.lesson)
        self.assertEqual(lesson.applies_when, "选购皮带时")

        # --- 敏感/未归类/跳过内容全库零泄漏（含 SQLite / FTS / 地图 / undo）---
        self.assert_forbidden_absent(store)
        conn = sqlite3.connect(str(store.db_path))
        try:
            trigger_keys = {
                row[0] for row in conn.execute("SELECT key FROM triggers")
            }
            trigger_docs = {
                row[0] for row in conn.execute("SELECT doc_id FROM triggers")
            }
            doc_ids = {row[0] for row in conn.execute("SELECT doc_id FROM docs")}
        finally:
            conn.close()
        self.assertEqual(trigger_docs, {"self", "family", "env-local", lesson_id})
        self.assertEqual(doc_ids, {"self", "family", "env-local", lesson_id})
        self.assertIn("body.weight", trigger_keys)
        self.assertNotIn("健康档案", trigger_keys)
        self.assertNotIn("misc.note", trigger_keys)
        self.assertNotIn("engineering.review_rule", trigger_keys)

        # --- 绑定 2B 地图 ---
        map_text = map_path.read_text(encoding="utf-8")
        self.assertIn(ed.ED_MAP_SENTINEL, map_text)
        self.assertIn("- self — 本人", map_text)
        self.assertIn("- family — 家人", map_text)
        self.assertIn("- env-local — 本机环境", map_text)
        self.assertIn(f"- {lesson_id} — 皮带避坑结论", map_text)
        for needle in (*FORBIDDEN_STRINGS, "migrated-sensitive", "勿重新推"):
            self.assertNotIn(needle, map_text, f"地图泄漏 {needle!r}")

        # --- AC8：doctor clean == True（导入后索引已同步、无漂移/未决）---
        code, doctor, _out, err = self.run_json(
            ["doctor", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 0, err)
        self.assertTrue(doctor["clean"], json.dumps(doctor, ensure_ascii=False))
        self.assertEqual(doctor["drift_count"], 0)
        self.assertEqual(doctor["pending_undo"], [])
        self.assertFalse(doctor["purge_pending"])
        self.assertEqual(doctor["index_status"], "OK")

        # --- 幂等：再次 dry-run/apply 零变更、文档字节不变 ---
        docs_before = {
            path: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(store.root.rglob("*.md"))
        }
        plan2 = self._dry(ctx)
        self.assertEqual(plan2["planned_changes"], [])
        code, payload2, _out, err = self._apply(ctx, plan2["plan_token"])
        self.assertEqual(code, 0, err)
        self.assertEqual(payload2["files"], [])
        self.assertEqual(payload2["undo_slots_created"], 0)
        self.assertIsNone(payload2["undo_entry_id"])
        docs_after = {
            path: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(store.root.rglob("*.md"))
        }
        self.assertEqual(docs_after, docs_before)
        self.assert_residue_zero()

    def test_apply_include_sensitive_forces_private_and_masks(self):
        ctx = self._prepare(map_bound=True)
        store = ctx["store"]
        map_path = ctx["map_path"]
        plan = self._dry(ctx, "--include-sensitive")
        code, payload, _out, err = self._apply(
            ctx, plan["plan_token"], "--include-sensitive"
        )
        self.assertEqual(code, 0, err + json.dumps(payload, ensure_ascii=False))
        self.assertIn("entities/migrated-sensitive.md", payload["affected_docs"])
        self.assertGreaterEqual(len(payload["files"]), 6)

        private_doc = ed.read_entity_doc(store, "migrated-sensitive")
        self.assertEqual(private_doc.sensitivity, "private")
        self.assertTrue(private_doc.active)
        self.assertTrue(
            all(entry.sensitivity == "private" for entry in private_doc.active)
        )
        bodies = "\n".join(entry.body for entry in private_doc.active)
        self.assertIn("血压体检记录，每日降压药", bodies)
        self.assertIn("月收入与工资明细", bodies)
        self.assertTrue(all(entry.origin == "migrated" for entry in private_doc.active))

        lessons = [
            ed.read_lesson_doc(store, path.name[:-3])
            for path in sorted(store.lessons_dir.glob("*.md"))
        ]
        self.assertEqual(len(lessons), 3)
        private_lessons = [doc for doc in lessons if doc.sensitivity == "private"]
        self.assertEqual(len(private_lessons), 2)
        self.assertEqual(
            {doc.title for doc in private_lessons},
            {"年度体检报告", "家庭财务"},
        )
        self.assertTrue(all(doc.origin == "migrated" for doc in lessons))

        # 私密实体级文档不产生任何 triggers 行（normal 触发器零泄漏）
        conn = sqlite3.connect(str(store.db_path))
        try:
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM triggers WHERE doc_id = 'migrated-sensitive'"
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM docs WHERE doc_id = 'migrated-sensitive' "
                    "AND sensitivity = 'private'"
                ).fetchone()[0],
                1,
            )
        finally:
            conn.close()

        # 默认搜索永不泄露私密实体正文/标题/条目；私密课程默认遮蔽标题与摘要
        code, search_default, search_default_raw, err = self.run_json(
            [
                "search",
                "血压",
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(code, 0, err)
        for hit in search_default["hits"]:
            if hit["id"] == "migrated-sensitive":
                self.assertTrue(hit["title_masked"])
                self.assertEqual(hit["title"], ed.ED_PRIVATE_MASK)
                self.assertEqual(hit["matched_entries"], [])
                self.assertEqual(hit["summary"], ed.ED_PRIVATE_MASK)
        for needle in ("血压体检记录", "收入记录", "月收入与工资明细", "健康档案"):
            self.assertNotIn(needle, search_default_raw)
        code, search_masked, search_masked_raw, err = self.run_json(
            [
                "search",
                "体检",
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(code, 0, err)
        self.assertGreaterEqual(search_masked["recall"]["hit_count"], 1)
        self.assertNotIn("年度体检报告", search_masked_raw)
        self.assertNotIn("体检各项指标正常", search_masked_raw)
        code, search_private, search_private_raw, err = self.run_json(
            [
                "search",
                "体检",
                "--include-private",
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(code, 0, err)
        self.assertIn("年度体检报告", search_private_raw)
        self.assertIn("体检各项指标正常", search_private_raw)

        # 默认 show 遮蔽私密实体标题/正文；--include-private 才解除
        code, show_default, show_default_raw, err = self.run_json(
            ["show", "migrated-sensitive", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 0, err)
        self.assertTrue(show_default["title_masked"])
        self.assertEqual(show_default["title"], ed.ED_PRIVATE_MASK)
        self.assertNotIn("血压体检记录", show_default_raw)
        self.assertNotIn("月收入与工资明细", show_default_raw)
        code, show_private, show_private_raw, err = self.run_json(
            [
                "show",
                "migrated-sensitive",
                "--include-private",
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(code, 0, err)
        self.assertFalse(show_private["title_masked"])
        self.assertIn("血压体检记录", show_private_raw)
        self.assertIn("月收入与工资明细", show_private_raw)

        # 地图不出现私密实体或敏感标题
        map_text = map_path.read_text(encoding="utf-8")
        for needle in (
            "migrated-sensitive",
            "敏感个人档案",
            "年度体检报告",
            "家庭财务",
            "血压体检记录",
        ):
            self.assertNotIn(needle, map_text)

        # 非敏感映射仍照常落盘且 doctor clean
        self.assertTrue((store.entities_dir / "self.md").is_file())
        code, doctor, _out, err = self.run_json(
            ["doctor", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 0, err)
        self.assertTrue(doctor["clean"])
        self.assert_residue_zero()

    def test_base_shas_exposed_in_dry_run_and_apply_payloads(self):
        ctx = self._prepare(map_bound=True)
        store = ctx["store"]
        existing = ed.EdEntityDoc(
            id="self",
            title="本人",
            updated_at="2026-12-24",
            active=[
                ed.EdEntry(
                    key="existing.note",
                    updated_at="2026-12-24",
                    body="既有条目",
                )
            ],
        )
        ed.write_entity_doc(store, existing)
        self_sha = ed.file_sha256(ed.entity_doc_path(store, "self"))
        plan = self._dry(ctx)
        lesson_relpath = next(
            item["relpath"]
            for item in plan["mapped"]["targets"]
            if item["kind"] == "lesson"
        )
        expected_base = {
            "entities/self.md": self_sha,
            "entities/family.md": None,
            "entities/env-local.md": None,
            lesson_relpath: None,
        }
        self.assertEqual(plan["base_shas"], expected_base)

        code, payload, _out, err = self._apply(ctx, plan["plan_token"])
        self.assertEqual(code, 0, err + json.dumps(payload, ensure_ascii=False))
        self.assertEqual(payload["base_shas"], expected_base)
        self_after = ed.read_entity_doc(store, "self")
        self.assertEqual(
            self_after.active[0].key, "existing.note"
        )
        self.assertIn("body.weight", {entry.key for entry in self_after.active})
        self.assertNotEqual(
            ed.file_sha256(ed.entity_doc_path(store, "self")), self_sha
        )

    def test_apply_failure_on_later_target_rolls_back_all_writes_atomically(self):
        ctx = self._prepare(map_bound=True)
        store = ctx["store"]
        map_path = ctx["map_path"]
        map_path.write_text(ed.ED_MAP_SENTINEL + "\nPRE-MAP\n", encoding="utf-8")
        map_sha = hashlib.sha256(map_path.read_bytes()).hexdigest()
        existing = ed.EdEntityDoc(
            id="self",
            title="本人",
            updated_at="2026-12-24",
            sensitivity="normal",
            active=[
                ed.EdEntry(
                    key="existing.note",
                    updated_at="2026-12-24",
                    body="既有条目",
                )
            ],
        )
        ed.write_entity_doc(store, existing)
        plan = self._dry(ctx)
        self.assertGreaterEqual(len(plan["planned_changes"]), 3)
        store_before = hash_tree(store.root)

        original_apply = ed._ed_apply_change
        for fail_at in (2, 4):
            calls = {"n": 0}

            def failing_apply(store_arg, change, _fail_at=fail_at, _calls=calls):
                _calls["n"] += 1
                if _calls["n"] == _fail_at:
                    raise RuntimeError(f"injected-write-failure-{_fail_at}")
                return original_apply(store_arg, change)

            with mock.patch.object(ed, "_ed_apply_change", side_effect=failing_apply):
                code, payload, _out, _err = self._apply(ctx, plan["plan_token"])
            self.assertEqual(code, 1, f"fail_at={fail_at}")
            self.assertEqual(payload["error"]["kind"], "ERROR", f"fail_at={fail_at}")
            self.assertIn(
                f"injected-write-failure-{fail_at}", payload["error"]["message"]
            )
            self.assertEqual(calls["n"], fail_at)
            self.assertEqual(
                hash_tree(store.root), store_before, f"fail_at={fail_at} 未原子回滚"
            )
            self.assertEqual(
                sorted(store.undo_dir.glob("*.json")), [], f"fail_at={fail_at}"
            )
            self.assertEqual(
                {p.name for p in store.entities_dir.glob("*.md")}, {"self.md"}
            )
            self.assertEqual(list(store.lessons_dir.glob("*.md")), [])
            self.assertEqual(
                hashlib.sha256(map_path.read_bytes()).hexdigest(),
                map_sha,
                f"fail_at={fail_at} 地图不应被改写",
            )
            self.assertEqual(
                ed.read_entity_doc(store, "self").active[0].key, "existing.note"
            )
            self.assert_residue_zero()

    def test_apply_commit_phase_failure_leaves_no_orphan_undo_entry(self):
        ctx = self._prepare()
        store = ctx["store"]
        store_before = hash_tree(store.root)
        plan = self._dry(ctx)
        with mock.patch.object(
            ed,
            "ed_undo_evict",
            side_effect=RuntimeError("injected-commit-evict-failure"),
        ):
            code, payload, _out, _err = self._apply(ctx, plan["plan_token"])
        self.assertEqual(code, 1)
        self.assertEqual(payload["error"]["kind"], "ERROR")
        self.assertIn("injected-commit-evict-failure", payload["error"]["message"])
        self.assertEqual(hash_tree(store.root), store_before)
        self.assertEqual(sorted(store.undo_dir.glob("*.json")), [])
        self.assertEqual(list(store.entities_dir.glob("*.md")), [])
        self.assertEqual(list(store.lessons_dir.glob("*.md")), [])
        self.assert_residue_zero()

    def test_post_commit_map_hook_failure_restores_map_db_and_store(self):
        ctx = self._prepare(map_bound=True)
        store = ctx["store"]
        map_path = ctx["map_path"]
        existing = ed.EdEntityDoc(
            id="self",
            title="本人",
            updated_at="2026-12-24",
            active=[
                ed.EdEntry(
                    key="existing.note",
                    updated_at="2026-12-24",
                    body="既有条目",
                )
            ],
        )
        ed.write_entity_doc(store, existing)
        code, index_payload, _out, err = self.run_json(
            ["index", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 0, err)
        self.assertTrue(store.db_path.is_file())
        conn = sqlite3.connect(str(store.db_path))
        try:
            pre_triggers = sorted(
                (row[0], row[1], row[2])
                for row in conn.execute("SELECT kind, doc_id, key FROM triggers")
            )
        finally:
            conn.close()
        self.assertEqual(pre_triggers, [("entity", "self", "existing.note")])
        pre_map_bytes = map_path.read_bytes()
        pre_db_sha = hashlib.sha256(store.db_path.read_bytes()).hexdigest()
        store_before = hash_tree(store.root)
        plan = self._dry(ctx)

        real_hook = ed.ED_MAP_REFRESH_HOOK
        hook_calls = []

        def failing_hook(store_arg, reason):
            result = real_hook(store_arg, reason)
            hook_calls.append((reason, result))
            raise RuntimeError("injected-post-commit-map-failure")

        with mock.patch.object(ed, "ED_MAP_REFRESH_HOOK", failing_hook):
            code, payload, _out, _err = self._apply(ctx, plan["plan_token"])
        self.assertEqual(code, 1)
        self.assertEqual(payload["error"]["kind"], "ERROR")
        self.assertIn(
            "injected-post-commit-map-failure", payload["error"]["message"]
        )
        self.assertTrue(hook_calls, "真实地图刷新先执行、随后才抛错")
        self.assertTrue(
            hook_calls[0][1] and hook_calls[0][1].get("refreshed", 0) >= 1
        )
        # 全量回滚：地图字节、index DB、store 目录哈希都回到 pre-apply
        self.assertEqual(map_path.read_bytes(), pre_map_bytes)
        self.assertEqual(
            hashlib.sha256(store.db_path.read_bytes()).hexdigest(), pre_db_sha
        )
        self.assertEqual(hash_tree(store.root), store_before)
        self.assertEqual(sorted(store.undo_dir.glob("*.json")), [])
        self.assertEqual(
            {p.name for p in store.entities_dir.glob("*.md")}, {"self.md"}
        )
        self.assertEqual(list(store.lessons_dir.glob("*.md")), [])
        conn = sqlite3.connect(str(store.db_path))
        try:
            post_triggers = sorted(
                (row[0], row[1], row[2])
                for row in conn.execute("SELECT kind, doc_id, key FROM triggers")
            )
        finally:
            conn.close()
        self.assertEqual(post_triggers, pre_triggers)
        self.assert_residue_zero()

    def test_post_commit_failure_restores_evicted_undo_ring_entries(self):
        ctx = self._prepare()
        store = ctx["store"]
        for number in range(1, 6):
            doc = ed.EdEntityDoc(
                id=f"a{number}",
                title=f"种子{number}",
                updated_at="2026-12-24",
                active=[
                    ed.EdEntry(
                        key="seed",
                        updated_at="2026-12-24",
                        body=f"种子内容{number}",
                    )
                ],
            )
            change = ed.EdFileChange(
                relpath=f"entities/a{number}.md",
                kind=ed.ED_FILE_KIND_CREATE,
                expected_sha=None,
                post_text=ed.render_entity_text(doc),
            )
            result = ed.ed_apply_guarded_write(
                store, "seed", [change], origin="user_direct"
            )
            self.assertIsNotNone(result["undo_entry_id"])
        undo_before = {
            path.name: path.read_bytes()
            for path in sorted(store.undo_dir.glob("*.json"))
        }
        self.assertEqual(
            sorted(undo_before),
            [f"{number:08d}.json" for number in range(1, 6)],
        )
        pre_db_sha = (
            hashlib.sha256(store.db_path.read_bytes()).hexdigest()
            if store.db_path.is_file()
            else None
        )
        store_before = hash_tree(store.root)
        plan = self._dry(ctx)

        real_hook = ed.ED_MAP_REFRESH_HOOK

        def failing_hook(store_arg, reason):
            real_hook(store_arg, reason)
            raise RuntimeError("injected-post-commit-ring-failure")

        with mock.patch.object(ed, "ED_MAP_REFRESH_HOOK", failing_hook):
            code, payload, _out, _err = self._apply(ctx, plan["plan_token"])
        self.assertEqual(code, 1)
        self.assertIn(
            "injected-post-commit-ring-failure", payload["error"]["message"]
        )
        undo_after = {
            path.name: path.read_bytes()
            for path in sorted(store.undo_dir.glob("*.json"))
        }
        self.assertEqual(undo_after, undo_before, "被驱逐的最旧 undo 条目必须恢复")
        self.assertEqual(hash_tree(store.root), store_before)
        post_db_sha = (
            hashlib.sha256(store.db_path.read_bytes()).hexdigest()
            if store.db_path.is_file()
            else None
        )
        self.assertEqual(post_db_sha, pre_db_sha)
        self.assertEqual(
            {p.name for p in store.entities_dir.glob("*.md")},
            {f"a{number}.md" for number in range(1, 6)},
        )
        self.assertEqual(list(store.lessons_dir.glob("*.md")), [])
        self.assert_residue_zero()

    def test_rollback_restore_failure_preserves_recovery_marker_and_surfaces_error(self):
        ctx = self._prepare()
        store = ctx["store"]
        existing = ed.EdEntityDoc(
            id="self",
            title="本人",
            updated_at="2026-12-24",
            active=[
                ed.EdEntry(
                    key="existing.note",
                    updated_at="2026-12-24",
                    body="既有条目",
                )
            ],
        )
        ed.write_entity_doc(store, existing)
        plan = self._dry(ctx)
        original_apply = ed._ed_apply_change
        calls = {"n": 0}

        def failing_apply(store_arg, change):
            calls["n"] += 1
            if calls["n"] == 4:
                raise RuntimeError("injected-write-failure-4")
            return original_apply(store_arg, change)

        with mock.patch.object(ed, "_ed_apply_change", side_effect=failing_apply):
            with mock.patch.object(
                ed,
                "_ed_atomic_write_bytes",
                side_effect=OSError("injected-rollback-write-failure"),
            ):
                code, payload, _out, _err = self._apply(
                    ctx, plan["plan_token"]
                )
        self.assertEqual(code, 1)
        self.assertEqual(payload["error"]["kind"], "ERROR")
        message = payload["error"]["message"]
        self.assertIn("injected-write-failure-4", message)
        self.assertIn("回滚", message)
        self.assertIn("injected-rollback-write-failure", message)
        self.assertIn("rollback-pending.json", message)

        marker = store.undo_dir / "rollback-pending.json"
        self.assertTrue(marker.is_file(), "回滚失败必须保留恢复标记")
        marker_payload = json.loads(marker.read_text(encoding="utf-8"))
        self.assertIn("entities/self.md", marker_payload["incomplete_targets"])
        self.assertTrue(
            any(
                "injected-rollback-write-failure" in entry
                for entry in marker_payload["errors"]
            )
        )
        pending_markers = ed.ed_undo_pending_entry_paths(store)
        self.assertTrue(pending_markers, "回滚失败时不得清理 pending 恢复标记")
        self.assertEqual(
            sorted(store.undo_dir.glob("*.json")),
            sorted([marker, *pending_markers]),
        )
        self.assert_residue_zero()

    def test_apply_no_map_sync_leaves_map_bytes_unchanged(self):
        ctx = self._prepare(map_bound=True)
        store = ctx["store"]
        map_path = ctx["map_path"]
        map_path.write_text(
            ed.ED_MAP_SENTINEL + "\nOLD-MAP-CONTENT\n", encoding="utf-8"
        )
        map_sha = hashlib.sha256(map_path.read_bytes()).hexdigest()
        plan = self._dry(ctx)
        code, payload, _out, err = self._apply(
            ctx, plan["plan_token"], "--no-map-sync"
        )
        self.assertEqual(code, 0, err + json.dumps(payload, ensure_ascii=False))
        self.assertFalse(payload["map_refreshed"])
        self.assertEqual(hashlib.sha256(map_path.read_bytes()).hexdigest(), map_sha)
        self.assertEqual(len(payload["files"]), 4)
        self.assertTrue((store.entities_dir / "self.md").is_file())
        code, doctor, _out, err = self.run_json(
            ["doctor", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 0, err)
        self.assertTrue(doctor["clean"])
        self.assert_residue_zero()


# ---------- 3b. 回滚协议：恢复标记门禁 / 地图前像 / 地图写失败 ----------


class TestMigrateJanusRollbackProtocol(TestMigrateJanusTokenAndApply.__base__):
    _prepare = TestMigrateJanusTokenAndApply._prepare
    _dry = TestMigrateJanusTokenAndApply._dry
    _apply = TestMigrateJanusTokenAndApply._apply

    # ----- 故障注入夹具 -----

    def _failing_post_commit_hook(self, message="injected-post-commit-failure"):
        real_hook = ed.ED_MAP_REFRESH_HOOK

        def failing_hook(store_arg, reason):
            real_hook(store_arg, reason)
            raise RuntimeError(message)

        return mock.patch.object(ed, "ED_MAP_REFRESH_HOOK", failing_hook)

    def _failing_committed_unlink(self):
        real_unlink = Path.unlink

        def fake_unlink(path, *args, **kwargs):
            if path.name == "00000001.json":
                raise OSError("injected-undo-restore-failure")
            return real_unlink(path, *args, **kwargs)

        return mock.patch.object(Path, "unlink", fake_unlink)

    def _failing_marker_write(self):
        real_write = ed.atomic_write_text_unique

        def fake_write(path, content):
            if Path(path).name == "rollback-pending.json":
                raise OSError("injected-marker-write-failure")
            return real_write(path, content)

        return mock.patch.object(ed, "atomic_write_text_unique", fake_write)

    def _strand_post_commit(self):
        """提交后失败且 undo 恢复失败：只剩 rollback-pending.json。"""
        ctx = self._prepare()
        plan = self._dry(ctx)
        with self._failing_post_commit_hook(), self._failing_committed_unlink():
            code, payload, _out, _err = self._apply(ctx, plan["plan_token"])
        self.assertEqual(code, 1, payload)
        store = ctx["store"]
        self.assertTrue((store.undo_dir / "rollback-pending.json").is_file())
        self.assertEqual(ed.ed_undo_pending_entry_paths(store), [])
        return ctx

    def _upsert_argv(self, store):
        payload = self.tmp_root / "upsert.json"
        payload.write_text(
            json.dumps(
                {"title": "新实体", "entries": [{"key": "a.b", "body": "内容"}]},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        return [
            "upsert",
            "newdoc",
            "--kind",
            "entity",
            "--from-file",
            str(payload),
            "--store-dir",
            str(store.root),
            "--json",
        ]

    def _assert_interrupted(self, store, argv):
        before = hash_tree(store.root)
        code, payload, _out, _err = self.run_json(argv)
        self.assertEqual(code, 7, payload)
        self.assertIn("INTERRUPTED_OP:", payload["error"]["message"])
        self.assertIn("rollback-pending.json", payload["error"]["message"])
        self.assertEqual(hash_tree(store.root), before)

    def _map_pair(self, store):
        maps_dir = self.tmp_root / "maps"
        maps_dir.mkdir(exist_ok=True)
        targets = [maps_dir / "one.mdc", maps_dir / "two.md"]
        for index, target in enumerate(targets):
            target.write_text(f"PRE-{index}\n", encoding="utf-8")
        self.write_registry(
            [
                {
                    "client": "cursor",
                    "path": str(target),
                    "store_root": str(Path(store.root).resolve()),
                    "sentinel": ed.ED_MAP_SENTINEL,
                }
                for target in targets
            ]
        )
        return targets

    def _failing_second_map(self, failing_name="two.md"):
        real_write = ed.atomic_write_text_symlink_safe

        def fake_write(path, content):
            if Path(path).name == failing_name:
                raise OSError("injected-map-writer-failure")
            return real_write(path, content)

        return mock.patch.object(ed, "atomic_write_text_symlink_safe", fake_write)

    # ----- 1. 恢复标记门禁 -----

    def test_rollback_marker_blocks_subsequent_guarded_write(self):
        store = self._strand_post_commit()["store"]
        self._assert_interrupted(store, self._upsert_argv(store))

    def test_doctor_reports_rollback_marker_not_clean(self):
        store = self._strand_post_commit()["store"]
        argv = ["doctor", "--store-dir", str(store.root)]
        code, doctor, _out, err = self.run_json([*argv, "--json"])
        self.assertEqual(code, 0, err)
        self.assertFalse(doctor["clean"])
        self.assertTrue(doctor["rollback_pending"])
        code, out, _err = self.run_cli(argv)
        self.assertEqual(code, 0)
        self.assertIn(".ed/undo/rollback-pending.json", out)

    def test_rollback_marker_blocks_undo_discard_and_purge_paths(self):
        store = self._strand_post_commit()["store"]
        tail = ["--store-dir", str(store.root), "--json"]
        for argv in (
            ["undo", *tail],
            ["undo", "--discard-pending", "--yes", *tail],
            ["purge", "self", "--yes", "--plan-token", "x", *tail],
            ["purge", "--resume", *tail],
            ["doctor", "--resume-purge", *tail],
        ):
            with self.subTest(argv=argv[:3]):
                self._assert_interrupted(store, argv)

    def _assert_engine_refuses(self, store, call):
        before = hash_tree(store.root)
        with self.assertRaises(ed.EdGuardError) as caught:
            call()
        self.assertEqual(caught.exception.code, ed.ED_GUARD_INTERRUPTED_OP)
        self.assertEqual(ed.ed_exit_code_for(caught.exception), 7)
        self.assertIn("rollback-pending.json", str(caught.exception))
        self.assertEqual(hash_tree(store.root), before)

    def test_rollback_marker_blocks_engine_purge_execute(self):
        store = self._strand_post_commit()["store"]
        ed.write_entity_doc(
            store,
            ed.EdEntityDoc(
                id="victim",
                title="待抹除",
                updated_at="2026-12-24",
                active=[ed.EdEntry(key="a.b", updated_at="2026-12-24", body="内容")],
            ),
        )
        plan = ed.ed_purge_dry_run(store, "victim")
        for token in (plan["plan_token"], "bogus-token"):
            with self.subTest(token=token[:5]):
                self._assert_engine_refuses(
                    store, lambda: ed.ed_purge_execute(store, plan, token)
                )

    def test_rollback_marker_blocks_engine_purge_resume(self):
        store = self._strand_post_commit()["store"]
        with self.subTest("no-intent"):
            self._assert_engine_refuses(store, lambda: ed.ed_purge_resume(store))
        ed.ed_purge_pending_path(store).write_text(
            json.dumps(
                {
                    "purge_id": "p1",
                    "target": {},
                    "affected_relpaths": [],
                    "scrub_observation_keys": [],
                    "scrub_stat_lesson_ids": [],
                }
            ),
            encoding="utf-8",
        )
        with self.subTest("with-intent"):
            self._assert_engine_refuses(store, lambda: ed.ed_purge_resume(store))

    def test_rollback_marker_blocks_zero_change_apply(self):
        ctx = self._prepare()
        store = ctx["store"]
        first = self._dry(ctx)
        code, payload, _out, _err = self._apply(ctx, first["plan_token"])
        self.assertEqual(code, 0, payload)
        again = self._dry(ctx)
        self.assertEqual(again["planned_changes"], [])
        (store.undo_dir / "rollback-pending.json").write_text("{}\n", encoding="utf-8")
        before = hash_tree(store.root)
        code, payload, _out, _err = self._apply(ctx, again["plan_token"])
        self.assertEqual(code, 7, payload)
        self.assertIn("INTERRUPTED_OP:", payload["error"]["message"])
        self.assertEqual(hash_tree(store.root), before)

    # ----- 2. 恢复标记写失败 -----

    def test_marker_write_failure_is_surfaced_without_preservation_claim(self):
        ctx = self._prepare()
        store = ctx["store"]
        plan = self._dry(ctx)
        original_apply = ed._ed_apply_change
        calls = {"n": 0}

        def failing_apply(store_arg, change):
            calls["n"] += 1
            if calls["n"] == 3:
                raise RuntimeError("injected-write-failure-3")
            return original_apply(store_arg, change)

        real_unlink = Path.unlink

        def fake_unlink(path, *args, **kwargs):
            if path.parent.name == "entities":
                raise OSError("injected-restore-failure")
            return real_unlink(path, *args, **kwargs)

        with mock.patch.object(ed, "_ed_apply_change", side_effect=failing_apply):
            with mock.patch.object(Path, "unlink", fake_unlink):
                with self._failing_marker_write():
                    code, payload, _out, _err = self._apply(ctx, plan["plan_token"])
        self.assertEqual(code, 1)
        self.assertEqual(payload["error"]["kind"], "ERROR")
        message = payload["error"]["message"]
        self.assertIn("injected-write-failure-3", message)
        self.assertIn("injected-restore-failure", message)
        self.assertIn("injected-marker-write-failure", message)
        self.assertNotIn("已保留恢复标记", message)
        self.assertFalse((store.undo_dir / "rollback-pending.json").exists())
        self.assertTrue(ed.ed_undo_pending_entry_paths(store))
        code, blocked, _out, _err = self.run_json(self._upsert_argv(store))
        self.assertEqual(code, 7, blocked)
        self.assertIn("INTERRUPTED_OP:", blocked["error"]["message"])

    def test_post_commit_marker_write_failure_keeps_writes_blocked(self):
        ctx = self._prepare()
        store = ctx["store"]
        plan = self._dry(ctx)
        with self._failing_post_commit_hook(), self._failing_committed_unlink():
            with self._failing_marker_write():
                code, payload, _out, _err = self._apply(ctx, plan["plan_token"])
        self.assertEqual(code, 1)
        message = payload["error"]["message"]
        self.assertIn("injected-marker-write-failure", message)
        self.assertNotIn("已保留恢复标记", message)
        self.assertTrue(ed.ed_undo_pending_entry_paths(store), "必须仍有阻断标记")
        code, blocked, _out, _err = self.run_json(self._upsert_argv(store))
        self.assertEqual(code, 7, blocked)
        self.assertIn("INTERRUPTED_OP:", blocked["error"]["message"])

    def test_rollback_details_surface_for_errno_oserror(self):
        ctx = self._prepare()
        plan = self._dry(ctx)

        def failing_apply(store_arg, change):
            raise OSError(28, "injected-enospc")

        with mock.patch.object(ed, "_ed_apply_change", side_effect=failing_apply):
            with mock.patch.object(
                ed,
                "_ed_restore_db_state",
                return_value=[("db", "injected-db-restore-failure")],
            ):
                code, payload, _out, _err = self._apply(ctx, plan["plan_token"])
        self.assertEqual(code, 1)
        message = payload["error"]["message"]
        self.assertIn("injected-enospc", message)
        self.assertIn("injected-db-restore-failure", message)

    def test_unexpected_rollback_crash_keeps_marker_and_original_error(self):
        ctx = self._prepare()
        store = ctx["store"]
        plan = self._dry(ctx)
        with self._failing_post_commit_hook("injected-original"):
            with mock.patch.object(
                ed,
                "_ed_restore_map_state",
                side_effect=ValueError("injected-rollback-crash"),
            ):
                code, payload, _out, _err = self._apply(ctx, plan["plan_token"])
        self.assertEqual(code, 1)
        message = payload["error"]["message"]
        self.assertIn("injected-original", message)
        self.assertIn("injected-rollback-crash", message)
        self.assertTrue((store.undo_dir / "rollback-pending.json").is_file())

    # ----- 3. 地图前像：缺失 / 不可读 / 悬空链接 -----

    def _assert_capture_abort(self, ctx, token, *extra):
        store = ctx["store"]
        before = hash_tree(store.root)
        code, payload, _out, _err = self._apply(ctx, token, *extra)
        self.assertEqual(code, 1, payload)
        self.assertEqual(payload["error"]["kind"], "ERROR")
        self.assertIn("ROLLBACK_CAPTURE_FAILED", payload["error"]["message"])
        self.assertEqual(hash_tree(store.root), before)
        self.assertEqual(sorted(store.undo_dir.glob("*.json")), [])

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root 可读 000")
    def test_unreadable_map_fails_closed_before_any_write(self):
        ctx = self._prepare(map_bound=True)
        map_path = ctx["map_path"]
        map_path.write_text("PRIVATE-PRE\n", encoding="utf-8")
        plan = self._dry(ctx)
        os.chmod(map_path, 0)
        self.addCleanup(lambda: map_path.exists() and os.chmod(map_path, 0o644))
        for extra in ((), ("--no-map-sync",)):
            with self.subTest(extra=extra):
                self._assert_capture_abort(ctx, plan["plan_token"], *extra)
                self.assertTrue(map_path.is_file())
                self.assertEqual(stat_module.S_IMODE(map_path.stat().st_mode), 0)
        os.chmod(map_path, 0o644)
        self.assertEqual(map_path.read_text(encoding="utf-8"), "PRIVATE-PRE\n")

    def test_unreadable_map_registry_fails_closed_before_any_write(self):
        ctx = self._prepare(map_bound=True)
        plan = self._dry(ctx)
        real_read = Path.read_text

        def fake_read(path, *args, **kwargs):
            if path.name == "managed-maps.json":
                raise PermissionError("injected-registry-read-failure")
            return real_read(path, *args, **kwargs)

        with mock.patch.object(Path, "read_text", fake_read):
            self._assert_capture_abort(ctx, plan["plan_token"])

    def test_dangling_symlink_map_is_restored_as_dangling_symlink(self):
        ctx = self._prepare(map_bound=True)
        map_path = ctx["map_path"]
        real = map_path.parent / "real-target.mdc"
        os.symlink("real-target.mdc", map_path)
        plan = self._dry(ctx)
        original_apply = ed._ed_apply_change

        def failing_apply(store_arg, change):
            raise RuntimeError("injected-before-refresh")

        for label, patcher in (
            ("before-refresh", mock.patch.object(ed, "_ed_apply_change", failing_apply)),
            ("after-refresh", self._failing_post_commit_hook()),
        ):
            with self.subTest(label):
                with patcher:
                    code, payload, _out, _err = self._apply(ctx, plan["plan_token"])
                self.assertEqual(code, 1, payload)
                self.assertTrue(map_path.is_symlink(), "链接本身必须保留")
                self.assertEqual(os.readlink(map_path), "real-target.mdc")
                self.assertFalse(os.path.lexists(real), "悬空目标不得遗留")
                self.assertEqual(
                    sorted(ctx["store"].undo_dir.glob("*.json")), []
                )
        self.assertIs(ed._ed_apply_change, original_apply)

    def test_symlink_map_restores_link_identity_and_target_bytes(self):
        ctx = self._prepare(map_bound=True)
        map_path = ctx["map_path"]
        real = map_path.parent / "real-target.mdc"
        real.write_text("PRE-TARGET\n", encoding="utf-8")
        os.symlink("real-target.mdc", map_path)
        plan = self._dry(ctx)
        with self._failing_post_commit_hook():
            code, payload, _out, _err = self._apply(ctx, plan["plan_token"])
        self.assertEqual(code, 1, payload)
        self.assertTrue(map_path.is_symlink())
        self.assertEqual(os.readlink(map_path), "real-target.mdc")
        self.assertEqual(real.read_text(encoding="utf-8"), "PRE-TARGET\n")

    def test_retargeted_symlink_map_is_relinked_to_recorded_value(self):
        ctx = self._prepare(map_bound=True)
        map_path = ctx["map_path"]
        real = map_path.parent / "real-target.mdc"
        real.write_text("PRE-TARGET\n", encoding="utf-8")
        os.symlink("real-target.mdc", map_path)
        plan = self._dry(ctx)

        def hostile_hook(store_arg, reason):
            map_path.unlink()
            map_path.write_text("REPLACED\n", encoding="utf-8")
            raise RuntimeError("injected-link-replaced")

        with mock.patch.object(ed, "ED_MAP_REFRESH_HOOK", hostile_hook):
            code, payload, _out, _err = self._apply(ctx, plan["plan_token"])
        self.assertEqual(code, 1, payload)
        self.assertEqual(os.readlink(map_path), "real-target.mdc")
        self.assertEqual(real.read_text(encoding="utf-8"), "PRE-TARGET\n")

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root 可读 000")
    def test_map_turned_unreadable_is_kept_and_reported_as_rollback_failure(self):
        ctx = self._prepare(map_bound=True)
        store = ctx["store"]
        map_path = ctx["map_path"]
        map_path.write_text("PRE\n", encoding="utf-8")
        plan = self._dry(ctx)
        self.addCleanup(lambda: map_path.exists() and os.chmod(map_path, 0o644))

        def hostile_hook(store_arg, reason):
            os.chmod(map_path, 0)
            raise RuntimeError("injected-map-turned-unreadable")

        with mock.patch.object(ed, "ED_MAP_REFRESH_HOOK", hostile_hook):
            code, payload, _out, _err = self._apply(ctx, plan["plan_token"])
        self.assertEqual(code, 1, payload)
        self.assertTrue(map_path.is_file(), "不可读地图绝不删除")
        marker = json.loads(
            (store.undo_dir / "rollback-pending.json").read_text(encoding="utf-8")
        )
        self.assertIn(str(map_path), marker["incomplete_targets"])

    # ----- 4. 地图写失败触发全量回滚 -----

    def test_map_writer_failure_rolls_back_whole_migration(self):
        ctx = self._prepare()
        store = ctx["store"]
        targets = self._map_pair(store)
        pre_maps = [target.read_bytes() for target in targets]
        pre_store = hash_tree(store.root)
        pre_db = (
            hashlib.sha256(store.db_path.read_bytes()).hexdigest()
            if store.db_path.is_file()
            else None
        )
        plan = self._dry(ctx)
        with self._failing_second_map():
            code, payload, _out, _err = self._apply(ctx, plan["plan_token"])
        self.assertEqual(code, 1, payload)
        self.assertNotEqual(payload.get("status"), "OK")
        self.assertNotIn("applied", payload)
        self.assertIn("injected-map-writer-failure", payload["error"]["message"])
        self.assertEqual([target.read_bytes() for target in targets], pre_maps)
        self.assertEqual(hash_tree(store.root), pre_store)
        self.assertEqual(
            hashlib.sha256(store.db_path.read_bytes()).hexdigest()
            if store.db_path.is_file()
            else None,
            pre_db,
        )
        self.assertEqual(sorted(store.undo_dir.glob("*.json")), [])

    def test_map_writer_failure_on_zero_change_apply_is_not_success(self):
        ctx = self._prepare()
        store = ctx["store"]
        first = self._dry(ctx)
        code, payload, _out, _err = self._apply(ctx, first["plan_token"])
        self.assertEqual(code, 0, payload)
        targets = self._map_pair(store)
        pre_maps = [target.read_bytes() for target in targets]
        pre_store = hash_tree(store.root)
        again = self._dry(ctx)
        with self._failing_second_map():
            code, payload, _out, _err = self._apply(ctx, again["plan_token"])
        self.assertEqual(code, 1, payload)
        self.assertIn("injected-map-writer-failure", payload["error"]["message"])
        self.assertEqual([target.read_bytes() for target in targets], pre_maps)
        self.assertEqual(hash_tree(store.root), pre_store)

    def test_default_writers_keep_soft_map_errors(self):
        ctx = self._prepare()
        store = ctx["store"]
        self._map_pair(store)
        with self._failing_second_map():
            code, payload, _out, _err = self.run_json(self._upsert_argv(store))
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["map_refreshed"])


# ---------- 4. 退出码与信封保真 ----------


class TestMigrateJanusCliSurface(MigrateJanusTestCase):
    def setUp(self):
        super().setUp()
        self.source_dir, self.db_path, _conn = self.build_source()
        self.store = self.init_store()

    def test_exit_codes_envelopes_and_human_output(self):
        store_dir = str(self.store.root)

        # 缺少必填 --source → argparse 用法错误 exit 2
        code, _out, err = self.run_cli(["migrate-janus", "--store-dir", store_dir])
        self.assertEqual(code, 2)
        self.assertTrue(err.strip())

        # 互斥 / 缺 token → USAGE_ERROR exit 2（JSON 信封）
        for argv in (
            [
                "migrate-janus",
                "--source",
                str(self.db_path),
                "--dry-run",
                "--apply",
                "--store-dir",
                store_dir,
                "--json",
            ],
            [
                "migrate-janus",
                "--source",
                str(self.db_path),
                "--apply",
                "--store-dir",
                store_dir,
                "--json",
            ],
            [
                "migrate-janus",
                "--source",
                str(self.db_path),
                "--dry-run",
                "--plan-token",
                "deadbeef",
                "--store-dir",
                store_dir,
                "--json",
            ],
        ):
            code, payload, _out, _err = self.run_json(argv)
            self.assertEqual(code, 2, argv)
            self.assertEqual(payload["schema_version"], 1)
            self.assertEqual(payload["error"]["kind"], "USAGE_ERROR")
            self.assertEqual(payload["error"]["exit_code"], 2)

        # 未初始化 store → exit 3 UNINITIALIZED_STORE（零写盘：目录不创建）
        missing_store = self.tmp_root / "no-store"
        code, payload, _out, _err = self.run_json(
            [
                "migrate-janus",
                "--source",
                str(self.db_path),
                "--dry-run",
                "--store-dir",
                str(missing_store),
                "--json",
            ]
        )
        self.assertEqual(code, 3)
        self.assertEqual(payload["error"]["kind"], "UNINITIALIZED_STORE")
        self.assertFalse(missing_store.exists())

        # 坏 --topicdock-dir → exit 7 INVALID_INPUT
        code, payload, _out, _err = self.run_json(
            [
                "migrate-janus",
                "--source",
                str(self.db_path),
                "--dry-run",
                "--topicdock-dir",
                str(self.tmp_root / "missing-td"),
                "--store-dir",
                store_dir,
                "--json",
            ]
        )
        self.assertEqual(code, 7)
        self.assertEqual(payload["error"]["kind"], "INVALID_INPUT")

        # 缺省模式 = 安全的 --dry-run（零写盘）
        store_before = hash_tree(self.store.root)
        code, payload, _out, err = self.run_json(
            [
                "migrate-janus",
                "--source",
                str(self.db_path),
                "--store-dir",
                store_dir,
                "--json",
            ]
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(payload["mode"], "dry-run")
        self.assertTrue(payload["dry_run"])
        self.assertEqual(hash_tree(self.store.root), store_before)

        # 人类模式输出中文摘要且含 plan_token
        code, out, err = self.run_cli(
            [
                "migrate-janus",
                "--source",
                str(self.db_path),
                "--store-dir",
                store_dir,
            ]
        )
        self.assertEqual(code, 0, err)
        self.assertIn("模式: 干跑（dry-run）", out)
        self.assertIn("快照 SHA-256:", out)
        self.assertIn("plan_token:", out)
        self.assertIn("敏感候补（sensitive_opt_in）: 4", out)
        self.assertIn("未归类: [user_preferences#21] misc.note", out)
        self.assertFalse(out.lstrip().startswith("{"), "人类模式不得输出裸 JSON")
        self.assertEqual(hash_tree(self.store.root), store_before)
        self.assert_residue_zero()

        # --help 表面
        code, out, _err = self.run_cli(["migrate-janus", "--help"])
        self.assertEqual(code, 0)
        for flag in (
            "--source",
            "--dry-run",
            "--apply",
            "--plan-token",
            "--include-sensitive",
            "--agents-md",
            "--topicdock-dir",
        ):
            self.assertIn(flag, out)


if __name__ == "__main__":
    unittest.main()

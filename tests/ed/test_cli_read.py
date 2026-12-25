"""ExperienceDock MS5 测试：只读 CLI 8 命令（init/index/doctor/map/list/show/keys/search）。

隔离 HOME / cwd / XDG_STATE_HOME / EXPERIENCEDOCK_DIR 到临时目录；进程内调用
`experiencedock.main([...])` 捕获 stdout/stderr 与退出码，辅以少量子进程 shebang
冒烟测试。P0：隐私遮蔽全链路、漂移追赶防泄漏、结构化错误信封与退出码契约。
"""

from __future__ import annotations

import io
import json
import os
import sqlite3
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import experiencedock as ed

from tests.ed.test_index_guards_purge import make_entry, make_entity, make_lesson
from tests.ed.test_store_codec import EdTestCase, hash_tree

_REPO_ROOT = Path(__file__).resolve().parents[2]
_CLI_PATH = _REPO_ROOT / "scripts" / "experiencedock.py"


def build_corpus():
    today = ed.ed_today()
    return {
        "entities": [
            make_entity(
                "self",
                title="体重管理",
                aliases=["me", "我自己"],
                scopes=["personal"],
                updated_at=today,
                active=[
                    make_entry(
                        "weight", updated_at=today, body="当前体重 70kg 稳定记录"
                    ),
                    make_entry(
                        "weight",
                        when="workday",
                        updated_at=today,
                        sensitivity="private",
                        freshness="review_after:30d",
                        body="工作日体重登记 SECRET-ENTRY-BODY",
                    ),
                    make_entry(
                        "stale",
                        updated_at="2020-01-01",
                        freshness="review_after:30d",
                        body="软提醒过期 REVIEW-DUE-BODY",
                    ),
                    make_entry(
                        "old",
                        updated_at="2020-01-01",
                        valid_until="2020-01-01",
                        body="过期条目 EXPIREDENTRYTOKEN",
                    ),
                    make_entry(
                        "diet",
                        updated_at=today,
                        status="needs_review",
                        body="待核实条目 NEEDSREVIEWBODY",
                    ),
                ],
                history=[
                    ed.EdHistoryRecord(
                        key="weight",
                        updated_at="2020-01-01",
                        reason="SECRET-REASON",
                        body="SECRET-HISTORY-BODY",
                        sensitivity="private",
                    ),
                    ed.EdHistoryRecord(
                        key="weight",
                        updated_at=today,
                        reason="公开历史原因",
                        body="公开历史记录 NORMALHISTORYTOKEN",
                    ),
                ],
            ),
            make_entity(
                "secret-entity",
                title="私密实体标题",
                aliases=["秘密别名"],
                sensitivity="private",
                updated_at=today,
                active=[
                    make_entry(
                        "note",
                        updated_at=today,
                        sensitivity="private",
                        body="私密实体正文 SECRET-ENTITY-BODY",
                    )
                ],
            ),
            make_entity(
                "archived-one",
                title="归档实体",
                status="archived",
                updated_at=today,
                active=[
                    make_entry("k", updated_at=today, body="归档正文 ARCHIVEDTOKEN")
                ],
            ),
        ],
        "lessons": [
            make_lesson(
                "eng-deploy",
                title="发布前先跑活代码验证",
                aliases=["部署检查"],
                domain="engineering",
                freshness="review_after:180d",
                updated_at=today,
                applies_when="改到发布脚本时",
                lesson="部署前先跑活代码测试 DEPLOYTOKEN",
            ),
            make_lesson(
                "eng-old",
                title="过时工程课",
                domain="engineering",
                freshness="review_after:30d",
                updated_at="2020-01-01",
                applies_when="旧场景",
                lesson="过时工程建议 REVIEWDUETOKEN",
            ),
            make_lesson(
                "life-trip",
                title="旅行带娃清单",
                domain="life",
                freshness="evergreen",
                updated_at=today,
                applies_when="带娃旅行",
                lesson="提前准备零食与证件 TRIPTOKEN",
            ),
            make_lesson(
                "life-expired",
                title="过期生活课",
                domain="life",
                freshness="evergreen",
                updated_at=today,
                valid_until="2020-05-01",
                applies_when="过期场景",
                lesson="过期生活课 EXPIREDLESSONTOKEN",
            ),
            make_lesson(
                "life-review",
                title="待核实生活课",
                domain="life",
                freshness="evergreen",
                updated_at=today,
                status="needs_review",
                applies_when="待核实场景",
                lesson="待核实生活课 NEEDSREVIEWLESSONTOKEN",
            ),
            make_lesson(
                "life-retired",
                title="退役生活课",
                domain="life",
                freshness="evergreen",
                updated_at=today,
                status="retired",
                applies_when="退役场景",
                lesson="退役生活课 RETIREDLESSONTOKEN",
            ),
            make_lesson(
                "eng-private",
                title="私密工程课标题",
                aliases=["私密课别名"],
                domain="engineering",
                sensitivity="private",
                freshness="evergreen",
                updated_at=today,
                applies_when="私密场景",
                lesson="私密课程正文 SECRET-LESSON-BODY",
            ),
        ],
    }


def write_corpus(store):
    docs = build_corpus()
    for doc in docs["entities"]:
        ed.write_entity_doc(store, doc)
    for lesson in docs["lessons"]:
        ed.write_lesson_doc(store, lesson)


class EdCliTestCase(EdTestCase):
    """隔离 XDG_STATE_HOME 并锁定默认地图刷新接缝（MS4 真实同步器）。"""

    def setUp(self):
        super().setUp()
        self._orig_xdg_state = os.environ.get("XDG_STATE_HOME")
        self._orig_hook_debug = os.environ.pop("EXPERIENCEDOCK_HOOK_DEBUG", None)
        self.xdg_dir = self.tmp_root / "xdg-state"
        self.xdg_dir.mkdir()
        os.environ["XDG_STATE_HOME"] = str(self.xdg_dir)
        self.state_dir = self.xdg_dir / "experiencedock"
        self._orig_map_hook = ed.ED_MAP_REFRESH_HOOK
        ed.ED_MAP_REFRESH_HOOK = ed._ed_default_map_refresh_hook
        self.addCleanup(self._restore_cli_env)

    def _restore_cli_env(self):
        ed.ED_MAP_REFRESH_HOOK = self._orig_map_hook
        if self._orig_xdg_state is None:
            os.environ.pop("XDG_STATE_HOME", None)
        else:
            os.environ["XDG_STATE_HOME"] = self._orig_xdg_state
        if self._orig_hook_debug is None:
            os.environ.pop("EXPERIENCEDOCK_HOOK_DEBUG", None)
        else:
            os.environ["EXPERIENCEDOCK_HOOK_DEBUG"] = self._orig_hook_debug

    # ----- 公共夹具 -----

    def build_store(self, *, index=False, files=True, name="store"):
        store, _ = ed.init_store(
            scope="global", store_dir=str(self.tmp_root / name)
        )
        if files:
            write_corpus(store)
        if index:
            ed.ed_index_rebuild(store)
        return store

    def run_cli(self, argv):
        out = io.StringIO()
        err = io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            try:
                code = ed.main(list(argv))
            except SystemExit as exc:  # 防御：若入口仍抛 SystemExit 也视为返回码
                code = exc.code if isinstance(exc.code, int) else 1
        return code, out.getvalue(), err.getvalue()

    def run_json(self, argv):
        code, out, err = self.run_cli(argv)
        try:
            payload = json.loads(out)
        except ValueError as exc:  # pragma: no cover - 明确失败上下文
            self.fail(f"JSON 输出不可解析（code={code}）: {exc}\nstdout={out!r}\nstderr={err!r}")
        return code, payload, out, err

    def clean_env(self):
        env = dict(os.environ)
        env.pop("EXPERIENCEDOCK_DIR", None)
        env.pop("EXPERIENCEDOCK_HOOK_DEBUG", None)
        env["HOME"] = str(self.home_dir)
        env["XDG_STATE_HOME"] = str(self.xdg_dir)
        return env

    def write_registry(self, maps):
        self.state_dir.mkdir(parents=True, exist_ok=True)
        payload = {"schema_version": 1, "maps": list(maps)}
        path = self.state_dir / "managed-maps.json"
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return path

    def map_entry(self, path, store_root, client="cursor"):
        return {
            "client": client,
            "path": str(path),
            "store_root": str(Path(store_root).resolve()),
            "sentinel": ed.ED_MAP_SENTINEL,
        }

    def flip_entity_private(self, store, doc_id="self"):
        path = ed.entity_doc_path(store, doc_id)
        doc = ed.read_entity_doc(store, doc_id)
        doc.sensitivity = "private"
        path.write_text(ed.render_entity_text(doc), encoding="utf-8")
        return path


# ---------- 1. init ----------


class TestCliInit(EdCliTestCase):
    def test_init_global_json_then_idempotent_and_bare_probe(self):
        code, payload, out, err = self.run_json(["init", "--scope", "global", "--json"])
        self.assertEqual(code, 0, err)
        self.assertEqual(payload["schema_version"], 1)
        self.assertEqual(payload["status"], "OK")
        expected_root = str((self.home_dir / ".experiencedock").resolve())
        self.assertEqual(payload["store_root"], expected_root)
        self.assertTrue(payload["created"])
        self.assertFalse(payload["already_initialized"])
        marker = self.home_dir / ".experiencedock" / ".ed" / "store.json"
        self.assertTrue(marker.is_file())
        marker_bytes = marker.read_bytes()

        # 幂等重跑：不重写标记、created=False
        code2, payload2, _, _ = self.run_json(
            ["init", "--scope", "global", "--json"]
        )
        self.assertEqual(code2, 0)
        self.assertEqual(payload2["store_root"], expected_root)
        self.assertFalse(payload2["created"])
        self.assertTrue(payload2["already_initialized"])
        self.assertEqual(marker.read_bytes(), marker_bytes)

        # 裸 init 探测现有 store：无错误，仍打印解析根
        code3, payload3, out3, _ = self.run_json(["init", "--json"])
        self.assertEqual(code3, 0)
        self.assertTrue(payload3["probed"])
        self.assertEqual(payload3["store_root"], expected_root)
        code4, out4, _ = self.run_cli(["init"])
        self.assertEqual(code4, 0)
        self.assertIn(expected_root, out4)

    def test_init_local_path_and_store_dir_forms(self):
        base = self.tmp_root / "workspace-local"
        base.mkdir()
        code, payload, _, err = self.run_json(
            ["init", "--scope", "local", "--path", str(base), "--json"]
        )
        self.assertEqual(code, 0, err)
        expected = str((base / ".experiencedock").resolve())
        self.assertEqual(payload["store_root"], expected)
        self.assertTrue((base / ".experiencedock" / ".ed" / "store.json").is_file())

        # 默认 local 落在 cwd
        code2, payload2, _, _ = self.run_json(["init", "--scope", "local", "--json"])
        self.assertEqual(code2, 0)
        self.assertEqual(
            payload2["store_root"],
            str((self.workspace_dir / ".experiencedock").resolve()),
        )

        # --store-dir 显式根（探测模式 + 初始化模式）
        explicit = self.tmp_root / "explicit-root"
        code3, payload3, _, _ = self.run_json(
            ["init", "--scope", "global", "--store-dir", str(explicit), "--json"]
        )
        self.assertEqual(code3, 0)
        self.assertEqual(payload3["store_root"], str(explicit.resolve()))
        code4, payload4, _, _ = self.run_json(
            ["init", "--store-dir", str(explicit), "--json"]
        )
        self.assertEqual(code4, 0)
        self.assertTrue(payload4["probed"])
        self.assertEqual(payload4["store_root"], str(explicit.resolve()))

        # --path 缺少 --scope 是 INVALID_INPUT（exit 7）
        code5, payload5, _, _ = self.run_json(
            ["init", "--path", str(base), "--json"]
        )
        self.assertEqual(code5, 7)
        self.assertEqual(payload5["error"]["kind"], "INVALID_INPUT")
        self.assertEqual(payload5["error"]["exit_code"], 7)

    def test_init_human_prints_resolved_root(self):
        code, out, err = self.run_cli(["init", "--scope", "global"])
        self.assertEqual(code, 0, err)
        self.assertIn(str((self.home_dir / ".experiencedock").resolve()), out)
        self.assertIn("存储根", out)
        self.assertNotIn('"schema_version"', out)


# ---------- 2. 未初始化 store ----------


class TestCliUninitialized(EdCliTestCase):
    def test_every_read_command_exits_3_with_structured_error_and_zero_writes(self):
        missing = self.tmp_root / "missing-store"
        before = hash_tree(self.tmp_root)
        cases = [
            ["list"],
            ["show", "self"],
            ["keys", "self"],
            ["search", "weight"],
            ["map"],
            ["index"],
            ["doctor"],
            ["doctor", "--hook-debug"],
            ["init"],
        ]
        for cmd in cases:
            code, payload, out, err = self.run_json(
                [*cmd, "--store-dir", str(missing), "--json"]
            )
            self.assertEqual(code, 3, f"{cmd}: {out} {err}")
            self.assertEqual(payload["schema_version"], 1)
            self.assertEqual(payload["error"]["kind"], "UNINITIALIZED_STORE")
            self.assertEqual(payload["error"]["exit_code"], 3)
            self.assertTrue(payload["error"]["message"])
        self.assertFalse(missing.exists())
        self.assertEqual(hash_tree(self.tmp_root), before)

        # 人类模式也给出中文错误行且不输出 JSON
        code, out, err = self.run_cli(["list", "--store-dir", str(missing)])
        self.assertEqual(code, 3)
        self.assertIn("UNINITIALIZED_STORE", out)
        self.assertNotIn('"schema_version"', out)


# ---------- 3. index ----------


class TestCliIndex(EdCliTestCase):
    def test_index_builds_incrementally_and_rebuild_flag(self):
        store = self.build_store(index=False)
        self.assertFalse(store.db_path.is_file())
        code, payload, _, err = self.run_json(
            ["index", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(payload["schema_version"], 1)
        self.assertEqual(payload["status"], "OK")
        self.assertTrue(store.db_path.is_file())
        self.assertEqual(payload["counts"]["entities"]["added"], 3)
        self.assertEqual(payload["counts"]["lessons"]["added"], 7)

        ed.write_entity_doc(
            store,
            make_entity(
                "fresh-one",
                title="新增实体",
                active=[make_entry("k", body="新增正文")],
            ),
        )
        code2, payload2, _, _ = self.run_json(
            ["index", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code2, 0)
        self.assertEqual(payload2["mode"], "incremental")
        self.assertEqual(payload2["counts"]["entities"]["added"], 1)

        code3, payload3, _, _ = self.run_json(
            ["index", "--rebuild", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code3, 0)
        self.assertEqual(payload3["mode"], "rebuild")
        self.assertEqual(payload3["counts"]["entities"]["added"], 4)

        code4, out4, err4 = self.run_cli(["index", "--store-dir", str(store.root)])
        self.assertEqual(code4, 0, err4)
        self.assertIn("索引模式", out4)
        self.assertNotIn('"schema_version"', out4)


# ---------- 4. doctor ----------


class TestCliDoctor(EdCliTestCase):
    def test_clean_store_reports_clean_and_is_read_only(self):
        store = self.build_store(index=True)
        before = hash_tree(store.root)
        code, payload, _, err = self.run_json(
            ["doctor", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(payload["schema_version"], 1)
        self.assertTrue(payload["clean"])
        self.assertEqual(payload["drift"], [])
        self.assertEqual(payload["drift_count"], 0)
        self.assertEqual(payload["pending_undo"], [])
        self.assertFalse(payload["purge_pending"])
        self.assertEqual(payload["store_schema_version"], 1)
        self.assertEqual(payload["index_schema_version"], 1)
        self.assertEqual(payload["index_status"], "OK")
        self.assertEqual(hash_tree(store.root), before)

        code2, out2, _ = self.run_cli(["doctor", "--store-dir", str(store.root)])
        self.assertEqual(code2, 0)
        self.assertIn("健康", out2)
        self.assertNotIn('"schema_version"', out2)

    def test_hand_edited_doc_reports_drift_without_writing(self):
        store = self.build_store(index=True)
        doc = ed.read_entity_doc(store, "self")
        doc.title = "手改标题"
        ed.entity_doc_path(store, "self").write_text(
            ed.render_entity_text(doc), encoding="utf-8"
        )
        before = hash_tree(store.root)
        code, payload, _, err = self.run_json(
            ["doctor", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 0, err)
        self.assertFalse(payload["clean"])
        self.assertIn({"kind": "entity", "doc_id": "self"}, payload["drift"])
        self.assertEqual(payload["drift_count"], len(payload["drift"]))
        self.assertEqual(hash_tree(store.root), before)
        code2, out2, _ = self.run_cli(["doctor", "--store-dir", str(store.root)])
        self.assertEqual(code2, 0)
        self.assertIn("磁盘漂移", out2)
        self.assertIn("self", out2)

    def test_pending_undo_and_purge_pending_reported(self):
        store = self.build_store(index=True)
        path = ed.entity_doc_path(store, "self")
        change = ed.EdFileChange(
            relpath="entities/self.md",
            kind="replace",
            expected_sha=ed.file_sha256(path),
            post_text=path.read_text(encoding="utf-8"),
        )
        pending = ed.ed_undo_create_pending(store, "patch", [change])
        code, payload, _, _ = self.run_json(
            ["doctor", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(payload["pending_undo"], [pending["entry_id"]])
        self.assertFalse(payload["purge_pending"])
        self.assertFalse(payload["clean"])

        (store.undo_dir / "purge-pending.json").write_text(
            '{"schema_version": 1}\n', encoding="utf-8"
        )
        code2, payload2, _, _ = self.run_json(
            ["doctor", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code2, 0)
        self.assertTrue(payload2["purge_pending"])
        self.assertFalse(payload2["clean"])
        code3, out3, _ = self.run_cli(["doctor", "--store-dir", str(store.root)])
        self.assertEqual(code3, 0)
        self.assertIn("purge-pending=是", out3)
        self.assertIn(pending["entry_id"], out3)

    def test_hook_debug_missing_friendly_note_and_no_writes(self):
        store = self.build_store(index=True)
        before = hash_tree(self.xdg_dir)
        code, payload, _, err = self.run_json(
            ["doctor", "--hook-debug", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 0, err)
        debug = payload["hook_debug"]
        self.assertFalse(debug["exists"])
        self.assertEqual(debug["lines"], [])
        self.assertIn("暂无", debug["note"])
        self.assertEqual(hash_tree(self.xdg_dir), before)
        code2, out2, _ = self.run_cli(
            ["doctor", "--hook-debug", "--store-dir", str(store.root)]
        )
        self.assertEqual(code2, 0)
        self.assertIn("暂无", out2)

    def test_hook_debug_displays_keys_and_value_like_bytes_verbatim_read_only(self):
        store = self.build_store(index=True)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        log_path = self.state_dir / "hook-debug.jsonl"
        line_keys_only = json.dumps(
            {
                "ts": "2026-12-24T00:00:00Z",
                "client": "opencode",
                "event": "prompt-submit",
                "stdin_top_keys": ["prompt", "cwd"],
                "hit_keys": ["self"],
                "hit_count": 1,
                "elapsed_ms": 4,
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        line_value_like = (
            '{"ts":"2026-12-24T00:00:01Z","stdin_top_keys":["prompt"],'
            '"note":"VALUE_LIKE_PROMPTSECRET_BYTES"}'
        )
        raw = line_keys_only + "\n" + line_value_like + "\n"
        log_path.write_text(raw, encoding="utf-8")
        raw_bytes = log_path.read_bytes()
        state_before = hash_tree(self.state_dir)

        code, payload, _, err = self.run_json(
            ["doctor", "--hook-debug", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 0, err)
        debug = payload["hook_debug"]
        self.assertTrue(debug["exists"])
        self.assertEqual(debug["line_count"], 2)
        self.assertEqual(debug["lines"], [line_keys_only, line_value_like])
        self.assertEqual(log_path.read_bytes(), raw_bytes)
        self.assertEqual(hash_tree(self.state_dir), state_before)

        code2, out2, _ = self.run_cli(
            ["doctor", "--hook-debug", "--store-dir", str(store.root)]
        )
        self.assertEqual(code2, 0)
        self.assertIn(line_keys_only, out2)
        self.assertIn("VALUE_LIKE_PROMPTSECRET_BYTES", out2)
        self.assertEqual(log_path.read_bytes(), raw_bytes)

    def test_doctor_reports_overdue_review_due_as_warning_not_unclean_and_read_only(self):
        store = self.build_store(index=False)
        ed.write_entity_doc(
            store,
            make_entity(
                "priv-overdue",
                title="私密逾期标题",
                sensitivity="private",
                active=[
                    make_entry(
                        "k",
                        updated_at="2020-01-01",
                        freshness="review_after:30d",
                        body="SECRET-DOCTOR-BODY",
                    )
                ],
            ),
        )
        ed.ed_index_rebuild(store)
        rules = self.tmp_root / "doctor-rules"
        rules.mkdir()
        map_path = rules / "experiencedock-map.mdc"
        map_path.write_text("KEEP MAP BYTES\n", encoding="utf-8")
        self.write_registry([self.map_entry(map_path, store.root)])
        store_before = hash_tree(store.root)
        rules_before = hash_tree(rules)
        state_before = hash_tree(self.xdg_dir)

        code, payload, out, err = self.run_json(
            ["doctor", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 0, err)
        # 复审到期是警告，不把 clean 翻成 False
        self.assertTrue(payload["clean"])
        review = payload["review_due"]
        self.assertTrue(review)
        self.assertEqual(payload["review_due_count"], len(review))
        by_key = {(r["kind"], r["doc_id"], r.get("key")): r for r in review}
        self.assertIn(("lesson", "eng-old", None), by_key)
        self.assertIn(("entity", "self", "stale"), by_key)
        self.assertNotIn(("lesson", "eng-deploy", None), by_key)
        self.assertNotIn(("entity", "self", "weight"), by_key)
        # 私密实体标题遮蔽，正文不泄漏
        priv = [
            r for r in review if r["kind"] == "entity" and r["doc_id"] == "priv-overdue"
        ]
        self.assertEqual(len(priv), 1)
        self.assertEqual(priv[0]["title"], "[private]")
        self.assertTrue(priv[0]["title_masked"])
        dump = json.dumps(payload, ensure_ascii=False)
        self.assertNotIn("SECRET-DOCTOR-BODY", dump)
        self.assertNotIn("私密逾期标题", dump)
        # 只读：store / 地图目录 / 状态目录零写入
        self.assertEqual(hash_tree(store.root), store_before)
        self.assertEqual(hash_tree(rules), rules_before)
        self.assertEqual(hash_tree(self.xdg_dir), state_before)

        code_h, out_h, err_h = self.run_cli(
            ["doctor", "--store-dir", str(store.root)]
        )
        self.assertEqual(code_h, 0, err_h)
        self.assertIn("复审到期", out_h)
        self.assertIn("eng-old", out_h)
        self.assertIn("stale", out_h)
        self.assertNotIn("SECRET-DOCTOR-BODY", out_h)
        self.assertNotIn("私密逾期标题", out_h)
        self.assertNotIn('"schema_version"', out_h)

    def test_doctor_review_due_empty_on_fresh_store(self):
        store, _ = ed.init_store(
            scope="global", store_dir=str(self.tmp_root / "fresh-doctor")
        )
        before = hash_tree(store.root)
        code, payload, _, err = self.run_json(
            ["doctor", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(payload["review_due"], [])
        self.assertEqual(payload["review_due_count"], 0)
        self.assertTrue(payload["clean"])
        self.assertEqual(hash_tree(store.root), before)
        code_h, out_h, _ = self.run_cli(["doctor", "--store-dir", str(store.root)])
        self.assertEqual(code_h, 0)
        self.assertIn("复审到期", out_h)
        self.assertIn("0", out_h)

    def test_resume_purge_no_map_sync_keeps_bound_map_byte_unchanged(self):
        store = self.build_store(index=True)
        plan = ed.ed_purge_dry_run(store, "entity:self")
        intent = {
            "schema_version": 1,
            "purge_id": "cli-resume-nosync",
            "target": plan["target"],
            "affected_relpaths": plan["affected_relpaths"],
            "scrub_observation_keys": plan["scrub_observation_keys"],
            "scrub_stat_lesson_ids": plan["scrub_stat_lesson_ids"],
        }
        intent_path = store.undo_dir / "purge-pending.json"
        intent_path.write_text(
            json.dumps(intent, ensure_ascii=False, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        ed.entity_doc_path(store, "self").unlink()
        rules = self.tmp_root / "resume-rules"
        rules.mkdir()
        map_path = rules / "experiencedock-map.mdc"
        map_path.write_text("KEEP RESUME MAP BYTES\n", encoding="utf-8")
        self.write_registry([self.map_entry(map_path, store.root)])
        before_bytes = map_path.read_bytes()
        state_before = hash_tree(self.xdg_dir)

        code, payload, _, err = self.run_json(
            [
                "doctor",
                "--resume-purge",
                "--no-map-sync",
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(code, 0, err)
        self.assertTrue(payload["resume_purge"]["resumed"])
        self.assertTrue(payload["resume_purge"]["clean"])
        self.assertTrue(payload["clean"])
        self.assertFalse(ed.entity_doc_path(store, "self").exists())
        self.assertFalse(intent_path.exists())
        self.assertEqual(map_path.read_bytes(), before_bytes)
        self.assertEqual(hash_tree(self.xdg_dir), state_before)

    def test_resume_purge_converges_crafted_mid_purge_state(self):
        store = self.build_store(index=True)
        plan = ed.ed_purge_dry_run(store, "entity:self")
        intent = {
            "schema_version": 1,
            "purge_id": "cli-resume-fixture",
            "target": plan["target"],
            "affected_relpaths": plan["affected_relpaths"],
            "scrub_observation_keys": plan["scrub_observation_keys"],
            "scrub_stat_lesson_ids": plan["scrub_stat_lesson_ids"],
        }
        intent_path = store.undo_dir / "purge-pending.json"
        intent_path.write_text(
            json.dumps(intent, ensure_ascii=False, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        ed.entity_doc_path(store, "self").unlink()  # 模拟删完 Markdown 后崩溃
        code, payload, _, err = self.run_json(
            ["doctor", "--resume-purge", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 0, err)
        resume = payload["resume_purge"]
        self.assertTrue(resume["resumed"])
        self.assertTrue(resume["clean"])
        self.assertFalse(ed.entity_doc_path(store, "self").exists())
        self.assertFalse(intent_path.exists())
        self.assertEqual(payload["pending_undo"], [])
        self.assertFalse(payload["purge_pending"])
        self.assertEqual(payload["drift"], [])
        self.assertTrue(payload["clean"])

        # 无意图日志时是干净空操作
        code2, payload2, _, _ = self.run_json(
            ["doctor", "--resume-purge", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code2, 0)
        self.assertFalse(payload2["resume_purge"]["resumed"])
        self.assertTrue(payload2["resume_purge"]["clean"])


# ---------- 5. map ----------


class TestCliMap(EdCliTestCase):
    def test_map_output_matches_syncer_renderer_and_writes_no_file(self):
        store = self.build_store(index=True)
        rules = self.tmp_root / "cursor-rules"
        rules.mkdir()
        map_path = rules / "experiencedock-map.md"
        self.write_registry([self.map_entry(map_path, store.root)])
        # 用 MS4 同步器在同一 store 上生成参照文本（.md 无 frontmatter）
        ed.ed_refresh_bound_maps(store, "test")
        expected = map_path.read_text(encoding="utf-8")
        self.assertIn("<!-- experiencedock:map-managed -->", expected)
        self.assertIn("self", expected)

        store_before = hash_tree(store.root)
        rules_before = hash_tree(rules)
        state_before = hash_tree(self.xdg_dir)

        code, out, err = self.run_cli(["map", "--store-dir", str(store.root)])
        self.assertEqual(code, 0, err)
        self.assertEqual(out, expected)

        # map 只 stdout：store / 地图目录 / 状态目录均零写入
        self.assertEqual(hash_tree(store.root), store_before)
        self.assertEqual(hash_tree(rules), rules_before)
        self.assertEqual(hash_tree(self.xdg_dir), state_before)

        code2, payload2, _, _ = self.run_json(
            ["map", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code2, 0)
        self.assertEqual(payload2["schema_version"], 1)
        self.assertEqual(payload2["map_text"], expected)
        self.assertLessEqual(payload2["line_count"], ed.ED_MAP_MAX_LINES)
        # 结构性排除：私密实体/条目、归档、needs_review、限时项、超期工程课
        for forbidden in (
            "secret-entity",
            "私密实体标题",
            "秘密别名",
            "secret-entity",
            "archived-one",
            "归档实体",
            "life-expired",
            "过期生活课",
            "life-review",
            "待核实生活课",
            "life-retired",
            "退役生活课",
            "eng-old",
            "过时工程课",
            "eng-private",
            "私密工程课标题",
            "SECRET-",
        ):
            self.assertNotIn(forbidden, expected, forbidden)
        self.assertIn("life-trip", expected)
        self.assertIn("eng-deploy", expected)


# ---------- 6. list / show / keys / search 遮蔽矩阵 ----------


class TestCliMaskingMatrix(EdCliTestCase):
    def test_show_entity_masks_private_entries_history_and_excludes_expired(self):
        store = self.build_store()
        code, payload, out, err = self.run_json(
            ["show", "self", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(payload["schema_version"], 1)
        self.assertEqual(payload["kind"], "entity")
        self.assertEqual(payload["title"], "体重管理")
        self.assertEqual(payload["epistemic_role"], "advisory_experience")
        self.assertEqual(
            payload["authority_order"],
            "user_turn > live_code_and_tests > repo_AGENTS_md > experiencedock",
        )
        self.assertTrue(payload["draft_warning"])
        self.assertNotIn("history", payload)
        entries = {(e["key"], e["when"]): e for e in payload["entries"]}
        self.assertNotIn(("old", ""), entries)  # valid_until 过期
        self.assertNotIn(("diet", ""), entries)  # needs_review
        self.assertTrue(entries[("stale", "")]["review_due"])
        self.assertFalse(entries[("weight", "")]["review_due"])
        # 条件条目展示视图：默认条目 marker=""、条件条目 [when: ...]
        self.assertEqual(entries[("weight", "")]["marker"], "")
        self.assertEqual(entries[("weight", "workday")]["marker"], "[when: workday]")
        priv = entries[("weight", "workday")]
        self.assertTrue(priv["masked"])
        self.assertEqual(priv["body"], "[private]")
        self.assertEqual(priv["summary"], "[private]")
        dump = json.dumps(payload, ensure_ascii=False)
        self.assertNotIn("SECRET-ENTRY-BODY", dump)
        # 人类模式：横幅双行 + 无原始 JSON + 无泄漏
        code_h, out_h, _ = self.run_cli(["show", "self", "--store-dir", str(store.root)])
        self.assertEqual(code_h, 0)
        self.assertIn("advisory_experience", out_h)
        self.assertIn(
            "user_turn > live_code_and_tests > repo_AGENTS_md > experiencedock", out_h
        )
        self.assertIn("对外草稿禁带入", out_h)
        self.assertIn("[when: workday]", out_h)
        self.assertNotIn("SECRET-ENTRY-BODY", out_h)
        self.assertNotIn('"schema_version"', out_h)

        # --include-private 揭示
        code2, payload2, _, _ = self.run_json(
            [
                "show",
                "self",
                "--include-private",
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(code2, 0)
        entries2 = {(e["key"], e["when"]): e for e in payload2["entries"]}
        self.assertIn("SECRET-ENTRY-BODY", entries2[("weight", "workday")]["body"])

    def test_show_history_masked_by_default_and_revealed_with_flag(self):
        store = self.build_store()
        code, payload, _, _ = self.run_json(
            ["show", "self", "--history", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 0)
        history = payload["history"]
        self.assertTrue(history)
        private_records = [r for r in history if r["sensitivity"] == "private"]
        self.assertTrue(private_records)
        for record in private_records:
            self.assertTrue(record["masked"])
            self.assertEqual(record["body"], "[private]")
            self.assertEqual(record["reason"], "[private]")
        dump = json.dumps(payload, ensure_ascii=False)
        self.assertNotIn("SECRET-HISTORY-BODY", dump)
        self.assertNotIn("SECRET-REASON", dump)
        # 普通历史可见
        self.assertTrue(any("公开历史记录" in r["body"] for r in history))

        code2, payload2, _, _ = self.run_json(
            [
                "show",
                "self",
                "--history",
                "--include-private",
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(code2, 0)
        self.assertIn(
            "SECRET-HISTORY-BODY", json.dumps(payload2, ensure_ascii=False)
        )
        # 人类模式历史同样遮蔽
        code_h, out_h, _ = self.run_cli(
            ["show", "self", "--history", "--store-dir", str(store.root)]
        )
        self.assertEqual(code_h, 0)
        self.assertIn("历史记录", out_h)
        self.assertNotIn("SECRET-HISTORY-BODY", out_h)
        self.assertNotIn("SECRET-REASON", out_h)

    def test_entity_level_private_masks_title_aliases_everywhere(self):
        store = self.build_store()
        code, payload, _, _ = self.run_json(
            ["show", "secret-entity", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(payload["title"], "[private]")
        self.assertEqual(payload["aliases"], [])
        self.assertTrue(payload["title_masked"])
        self.assertTrue(all(e["body"] == "[private]" for e in payload["entries"]))
        self.assertNotIn(
            "SECRET-ENTITY-BODY", json.dumps(payload, ensure_ascii=False)
        )
        code2, payload2, _, _ = self.run_json(
            [
                "show",
                "secret-entity",
                "--include-private",
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(code2, 0)
        self.assertEqual(payload2["title"], "私密实体标题")
        self.assertEqual(payload2["aliases"], ["秘密别名"])
        self.assertIn("SECRET-ENTITY-BODY", payload2["entries"][0]["body"])

    def test_show_lesson_and_status_validity_filters(self):
        store = self.build_store()
        code, payload, out, err = self.run_json(
            ["show", "eng-old", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(payload["kind"], "lesson")
        self.assertTrue(payload["review_due"])
        self.assertIn("epistemic_role", payload)
        self.assertIn("authority_order", payload)
        self.assertTrue(payload["draft_warning"])
        self.assertIn("REVIEWDUETOKEN", payload["lesson"])
        self.assertNotIn("history", payload)

        code2, payload2, _, _ = self.run_json(
            ["show", "life-trip", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code2, 0)
        self.assertFalse(payload2["review_due"])
        self.assertEqual(payload2["applies_when"], "带娃旅行")
        self.assertIn("TRIPTOKEN", payload2["lesson"])

        for hidden_id in ("life-expired", "life-review", "life-retired"):
            code3, payload3, _, _ = self.run_json(
                ["show", hidden_id, "--store-dir", str(store.root), "--json"]
            )
            self.assertEqual(code3, 5, hidden_id)
            self.assertEqual(payload3["error"]["kind"], "NOT_FOUND")

        code4, payload4, _, _ = self.run_json(
            ["show", "eng-private", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code4, 0)
        self.assertEqual(payload4["title"], "[private]")
        self.assertEqual(payload4["applies_when"], "[private]")
        self.assertEqual(payload4["lesson"], "[private]")
        self.assertNotIn("SECRET-LESSON-BODY", json.dumps(payload4, ensure_ascii=False))
        code5, payload5, _, _ = self.run_json(
            [
                "show",
                "eng-private",
                "--include-private",
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(code5, 0)
        self.assertIn("SECRET-LESSON-BODY", payload5["lesson"])

        # 人类模式 lesson 视图（含横幅）
        code_h, out_h, _ = self.run_cli(
            ["show", "life-trip", "--store-dir", str(store.root)]
        )
        self.assertEqual(code_h, 0)
        self.assertIn("advisory_experience", out_h)
        self.assertIn("适用条件", out_h)
        self.assertIn("课程正文", out_h)
        self.assertNotIn('"schema_version"', out_h)

    def test_keys_exposes_pairs_sha_and_masks_private_summary(self):
        store = self.build_store()
        code, payload, _, err = self.run_json(
            ["keys", "self", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(
            payload["file_sha256"], ed.file_sha256(ed.entity_doc_path(store, "self"))
        )
        entries = {(e["key"], e["when"]): e for e in payload["entries"]}
        self.assertEqual(entries[("weight", "workday")]["summary"], "[private]")
        self.assertTrue(entries[("weight", "workday")]["masked"])
        self.assertIn("当前体重 70kg", entries[("weight", "")]["summary"])
        self.assertNotIn(("old", ""), entries)
        self.assertNotIn(("diet", ""), entries)
        self.assertTrue(entries[("stale", "")]["review_due"])
        self.assertNotIn("SECRET-ENTRY-BODY", json.dumps(payload, ensure_ascii=False))

        code2, payload2, _, _ = self.run_json(
            [
                "keys",
                "self",
                "--include-private",
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(code2, 0)
        entries2 = {(e["key"], e["when"]): e for e in payload2["entries"]}
        self.assertIn("SECRET-ENTRY-BODY", entries2[("weight", "workday")]["summary"])

        # 实体级 private：标题与摘要均遮蔽
        code3, payload3, _, _ = self.run_json(
            ["keys", "secret-entity", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code3, 0)
        self.assertEqual(payload3["title"], "[private]")
        self.assertEqual(payload3["entries"][0]["summary"], "[private]")
        self.assertNotIn("SECRET-ENTITY-BODY", json.dumps(payload3, ensure_ascii=False))
        code4, payload4, _, _ = self.run_json(
            [
                "keys",
                "secret-entity",
                "--include-private",
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(code4, 0)
        self.assertEqual(payload4["title"], "私密实体标题")
        self.assertIn("SECRET-ENTITY-BODY", payload4["entries"][0]["summary"])

        # 归档默认 NOT_FOUND；--include-archived 可查
        code5, payload5, _, _ = self.run_json(
            ["keys", "archived-one", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code5, 5)
        code6, payload6, _, _ = self.run_json(
            [
                "keys",
                "archived-one",
                "--include-archived",
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(code6, 0)
        self.assertEqual([e["key"] for e in payload6["entries"]], ["k"])

        code_h, out_h, _ = self.run_cli(["keys", "self", "--store-dir", str(store.root)])
        self.assertEqual(code_h, 0)
        self.assertIn("file_sha256:", out_h)
        self.assertIn("[private]", out_h)
        self.assertNotIn("SECRET-ENTRY-BODY", out_h)
        self.assertNotIn('"schema_version"', out_h)

    def test_list_filters_archived_kind_and_numbered_chinese_overview(self):
        store = self.build_store()
        code, payload, _, err = self.run_json(
            ["list", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 0, err)
        entity_ids = [e["id"] for e in payload["entities"]]
        lesson_ids = [l["id"] for l in payload["lessons"]]
        self.assertNotIn("archived-one", entity_ids)
        self.assertIn("self", entity_ids)
        self.assertIn("secret-entity", entity_ids)
        secret_item = [e for e in payload["entities"] if e["id"] == "secret-entity"][0]
        self.assertEqual(secret_item["title"], "[private]")
        self.assertEqual(secret_item["aliases"], [])
        self.assertIn("eng-old", lesson_ids)  # review_due 仍可见
        self.assertTrue(
            [l for l in payload["lessons"] if l["id"] == "eng-old"][0]["review_due"]
        )
        for excluded in ("life-expired", "life-review", "life-retired"):
            self.assertNotIn(excluded, lesson_ids)

        code2, payload2, _, _ = self.run_json(
            [
                "list",
                "--include-archived",
                "--include-private",
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(code2, 0)
        entity_ids2 = [e["id"] for e in payload2["entities"]]
        self.assertIn("archived-one", entity_ids2)
        secret2 = [e for e in payload2["entities"] if e["id"] == "secret-entity"][0]
        self.assertEqual(secret2["title"], "私密实体标题")

        code3, payload3, _, _ = self.run_json(
            ["list", "--kind", "lesson", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code3, 0)
        self.assertEqual(payload3["entities"], [])
        self.assertTrue(payload3["lessons"])
        code4, payload4, _, _ = self.run_json(
            ["list", "--kind", "entity", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code4, 0)
        self.assertEqual(payload4["lessons"], [])
        self.assertTrue(payload4["entities"])

        code_h, out_h, _ = self.run_cli(["list", "--store-dir", str(store.root)])
        self.assertEqual(code_h, 0)
        self.assertIn("实体（", out_h)
        self.assertIn("课程（", out_h)
        self.assertIn("一、", out_h)
        self.assertIn("self", out_h)
        self.assertIn("体重管理", out_h)
        self.assertIn("[private]", out_h)
        self.assertNotIn("私密实体标题", out_h)
        self.assertNotIn('"schema_version"', out_h)

    def test_search_entity_entry_review_due_json_and_human_marker(self):
        store = self.build_store()
        # 逾期实体条目（self.stale）经搜索命中：条目级与 hit 级均带 review_due
        code, payload, _, err = self.run_json(
            ["search", "REVIEW-DUE-BODY", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 0, err)
        hits = {h["id"]: h for h in payload["hits"]}
        self.assertIn("self", hits)
        self.assertTrue(hits["self"]["review_due"])
        stale = [
            e for e in hits["self"]["matched_entries"] if e["key"] == "stale"
        ][0]
        self.assertTrue(stale["review_due"])
        self.assertFalse(stale["masked"])

        # 新鲜条目：review_due False
        code2, payload2, _, _ = self.run_json(
            ["search", "当前体重", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code2, 0)
        hits2 = {h["id"]: h for h in payload2["hits"]}
        self.assertIn("self", hits2)
        self.assertFalse(hits2["self"]["review_due"])
        fresh = [
            e for e in hits2["self"]["matched_entries"] if e["key"] == "weight"
        ][0]
        self.assertFalse(fresh["review_due"])

        # 私密条目经搜索命中：review_due 字段存在但摘要仍遮蔽、正文绝不暴露
        code3, payload3, _, _ = self.run_json(
            ["search", "SECRET", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code3, 0)
        dump3 = json.dumps(payload3, ensure_ascii=False)
        self.assertNotIn("SECRET-ENTRY-BODY", dump3)
        self.assertNotIn("SECRET-ENTITY-BODY", dump3)
        self.assertNotIn("SECRET-LESSON-BODY", dump3)
        hits3 = {h["id"]: h for h in payload3["hits"]}
        masked = [
            e
            for e in hits3["self"]["matched_entries"]
            if e["key"] == "weight" and e["when"] == "workday"
        ][0]
        self.assertTrue(masked["masked"])
        self.assertEqual(masked["summary"], "[private]")
        self.assertIn("review_due", masked)
        self.assertIsInstance(masked["review_due"], bool)

        # 人类模式：条目行带 review_due 标记
        code_h, out_h, _ = self.run_cli(
            ["search", "REVIEW-DUE-BODY", "--store-dir", str(store.root)]
        )
        self.assertEqual(code_h, 0)
        stale_lines = [line for line in out_h.splitlines() if "[stale]" in line]
        self.assertTrue(stale_lines, out_h)
        self.assertTrue(
            any("review_due" in line for line in stale_lines),
            f"期望条目行带 review_due 标记: {stale_lines}",
        )

    def test_search_masking_validity_review_due_and_banner_both_modes(self):
        store = self.build_store()
        # 私有条目正文检索：命中但默认遮蔽摘要
        code, payload, out, err = self.run_json(
            ["search", "SECRET", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(payload["schema_version"], 1)
        self.assertEqual(payload["epistemic_role"], "advisory_experience")
        self.assertEqual(
            payload["authority_order"],
            "user_turn > live_code_and_tests > repo_AGENTS_md > experiencedock",
        )
        self.assertTrue(payload["draft_warning"])
        dump = json.dumps(payload, ensure_ascii=False)
        self.assertNotIn("SECRET-ENTRY-BODY", dump)
        self.assertNotIn("SECRET-ENTITY-BODY", dump)
        self.assertNotIn("SECRET-LESSON-BODY", dump)
        hits = {h["id"]: h for h in payload["hits"]}
        self.assertIn("self", hits)
        matched = hits["self"]["matched_entries"]
        self.assertTrue(matched)
        self.assertTrue(all(e["summary"] == "[private]" for e in matched))
        self.assertEqual(hits["secret-entity"]["title"], "[private]")
        self.assertEqual(hits["secret-entity"]["matched_entries"], [])
        self.assertEqual(hits["eng-private"]["title"], "[private]")
        self.assertEqual(hits["eng-private"]["summary"], "[private]")

        code2, payload2, _, _ = self.run_json(
            [
                "search",
                "SECRET",
                "--include-private",
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(code2, 0)
        dump2 = json.dumps(payload2, ensure_ascii=False)
        self.assertIn("SECRET-ENTRY-BODY", dump2)
        self.assertIn("SECRET-LESSON-BODY", dump2)
        hits2 = {h["id"]: h for h in payload2["hits"]}
        self.assertEqual(hits2["secret-entity"]["title"], "私密实体标题")
        self.assertEqual(hits2["eng-private"]["title"], "私密工程课标题")
        self.assertEqual(hits2["eng-private"]["summary"], "私密课程正文 SECRET-LESSON-BODY")

        # 时效/状态过滤
        for token in (
            "EXPIREDLESSONTOKEN",
            "NEEDSREVIEWLESSONTOKEN",
            "RETIREDLESSONTOKEN",
            "EXPIREDENTRYTOKEN",
            "NEEDSREVIEWBODY",
        ):
            code_x, payload_x, _, _ = self.run_json(
                ["search", token, "--store-dir", str(store.root), "--json"]
            )
            self.assertEqual(code_x, 0)
            self.assertEqual(payload_x["hits"], [], token)

        code3, payload3, _, _ = self.run_json(
            ["search", "REVIEWDUETOKEN", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code3, 0)
        self.assertTrue(payload3["hits"])
        self.assertTrue(payload3["hits"][0]["review_due"])
        code4, payload4, _, _ = self.run_json(
            ["search", "DEPLOYTOKEN", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code4, 0)
        self.assertFalse(payload4["hits"][0]["review_due"])

        # 归档默认排除；--include-archived 纳入
        code5, payload5, _, _ = self.run_json(
            ["search", "ARCHIVEDTOKEN", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code5, 0)
        self.assertEqual(payload5["hits"], [])
        code6, payload6, _, _ = self.run_json(
            [
                "search",
                "ARCHIVEDTOKEN",
                "--include-archived",
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(code6, 0)
        self.assertIn("archived-one", [h["id"] for h in payload6["hits"]])

        # 人类模式：横幅 + 无原始 JSON
        code_h, out_h, _ = self.run_cli(
            ["search", "REVIEWDUETOKEN", "--store-dir", str(store.root)]
        )
        self.assertEqual(code_h, 0)
        self.assertIn("advisory_experience", out_h)
        self.assertIn(
            "user_turn > live_code_and_tests > repo_AGENTS_md > experiencedock", out_h
        )
        self.assertIn("对外草稿禁带入", out_h)
        self.assertIn("eng-old", out_h)
        self.assertNotIn('"schema_version"', out_h)
        code_h2, out_h2, _ = self.run_cli(
            ["search", "SECRET", "--store-dir", str(store.root)]
        )
        self.assertEqual(code_h2, 0)
        self.assertIn("advisory_experience", out_h2)
        self.assertNotIn("SECRET-ENTRY-BODY", out_h2)
        self.assertNotIn("SECRET-ENTITY-BODY", out_h2)
        self.assertNotIn("SECRET-LESSON-BODY", out_h2)
        self.assertIn("[private]", out_h2)

    def _all_private_entity_doc(self):
        return make_entity(
            "all-private",
            title="全私密实体标题 ALLTITLE",
            aliases=["全私密别名 ALLALIAS"],
            sensitivity="normal",
            active=[
                make_entry("sec-a", sensitivity="private", body="全私密正文 ALLBODYA"),
                make_entry("sec-b", sensitivity="private", body="全私密正文 ALLBODYB"),
            ],
            history=[
                ed.EdHistoryRecord(
                    key="sec-a",
                    updated_at=ed.ed_today(),
                    reason="NORMAL-REASON-LEAK",
                    body="历史正文 ALLHISTORY",
                    sensitivity="normal",
                )
            ],
        )

    def test_all_private_entity_masked_by_default_and_revealed_with_include_private(
        self,
    ):
        store = self.build_store()
        ed.write_entity_doc(store, self._all_private_entity_doc())
        code, _, _, err = self.run_json(
            ["index", "--rebuild", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 0, err)
        # 触发器表 0 行、标题/别名不进入 triggers
        conn = sqlite3.connect(
            store.db_path.as_uri() + "?mode=ro&immutable=1", uri=True
        )
        try:
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM triggers WHERE doc_id='all-private'"
                ).fetchone()[0],
                0,
            )
            trigger_dump = json.dumps(
                conn.execute("SELECT title, aliases FROM triggers").fetchall(),
                ensure_ascii=False,
            )
        finally:
            conn.close()
        self.assertNotIn("ALLTITLE", trigger_dump)
        self.assertNotIn("ALLALIAS", trigger_dump)

        # list 默认遮蔽标题/别名
        code, listing, _, err = self.run_json(
            ["list", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 0, err)
        item = [e for e in listing["entities"] if e["id"] == "all-private"][0]
        self.assertEqual(item["title"], "[private]")
        self.assertEqual(item["aliases"], [])
        self.assertTrue(item["title_masked"])
        listing_dump = json.dumps(item, ensure_ascii=False)
        for token in ("ALLTITLE", "ALLALIAS", "全私密"):
            self.assertNotIn(token, listing_dump)
        code, listing_all, _, _ = self.run_json(
            [
                "list",
                "--include-private",
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(code, 0)
        item_all = [e for e in listing_all["entities"] if e["id"] == "all-private"][0]
        self.assertEqual(item_all["title"], "全私密实体标题 ALLTITLE")
        self.assertEqual(item_all["aliases"], ["全私密别名 ALLALIAS"])

        # show 默认整体遮蔽（含 normal 历史记录），人类模式同样不泄漏
        code, shown, _, err = self.run_json(
            ["show", "all-private", "--history", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(shown["title"], "[private]")
        self.assertEqual(shown["aliases"], [])
        self.assertTrue(shown["title_masked"])
        for entry in shown["entries"]:
            self.assertEqual(entry["body"], "[private]")
            self.assertEqual(entry["summary"], "[private]")
            self.assertTrue(entry["masked"])
        self.assertTrue(shown["history"])
        for record in shown["history"]:
            self.assertEqual(record["body"], "[private]")
            self.assertEqual(record["reason"], "[private]")
            self.assertTrue(record["masked"])
        shown_dump = json.dumps(shown, ensure_ascii=False)
        for token in (
            "ALLTITLE",
            "ALLALIAS",
            "ALLBODYA",
            "ALLBODYB",
            "ALLHISTORY",
            "NORMAL-REASON-LEAK",
            "全私密",
        ):
            self.assertNotIn(token, shown_dump)
        code_h, out_h, _ = self.run_cli(
            ["show", "all-private", "--history", "--store-dir", str(store.root)]
        )
        self.assertEqual(code_h, 0)
        for token in ("ALLTITLE", "ALLALIAS", "ALLBODYA", "ALLHISTORY"):
            self.assertNotIn(token, out_h)
        code, shown_all, _, _ = self.run_json(
            [
                "show",
                "all-private",
                "--history",
                "--include-private",
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(code, 0)
        self.assertEqual(shown_all["title"], "全私密实体标题 ALLTITLE")
        self.assertEqual(shown_all["aliases"], ["全私密别名 ALLALIAS"])
        shown_all_dump = json.dumps(shown_all, ensure_ascii=False)
        for token in ("ALLBODYA", "ALLBODYB", "ALLHISTORY", "NORMAL-REASON-LEAK"):
            self.assertIn(token, shown_all_dump)

        # keys 默认遮蔽，include-private 放行
        code, keys_view, _, err = self.run_json(
            ["keys", "all-private", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(keys_view["title"], "[private]")
        for entry in keys_view["entries"]:
            self.assertEqual(entry["summary"], "[private]")
            self.assertTrue(entry["masked"])
        code, keys_all, _, _ = self.run_json(
            [
                "keys",
                "all-private",
                "--include-private",
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(code, 0)
        self.assertEqual(keys_all["title"], "全私密实体标题 ALLTITLE")
        self.assertIn("ALLBODYA", json.dumps(keys_all["entries"], ensure_ascii=False))

        # search 默认遮蔽标题/条目且不泄漏，include-private 放行
        code, search_default, _, err = self.run_json(
            ["search", "ALLBODYA", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 0, err)
        hit = [h for h in search_default["hits"] if h["id"] == "all-private"][0]
        self.assertEqual(hit["title"], "[private]")
        self.assertTrue(hit["title_masked"])
        self.assertEqual(hit["matched_entries"], [])
        self.assertEqual(hit["summary"], "[private]")
        hit_dump = json.dumps(hit, ensure_ascii=False)
        for token in ("ALLTITLE", "ALLALIAS", "ALLBODYA", "全私密"):
            self.assertNotIn(token, hit_dump)
        code, title_search, _, _ = self.run_json(
            ["search", "ALLTITLE", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 0)
        title_hit = [h for h in title_search["hits"] if h["id"] == "all-private"][0]
        self.assertEqual(title_hit["title"], "[private]")
        self.assertNotIn(
            "全私密实体标题", json.dumps(title_hit, ensure_ascii=False)
        )
        code, search_all, _, _ = self.run_json(
            [
                "search",
                "ALLBODYA",
                "--include-private",
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(code, 0)
        hit_all = [h for h in search_all["hits"] if h["id"] == "all-private"][0]
        self.assertEqual(hit_all["title"], "全私密实体标题 ALLTITLE")
        self.assertTrue(
            any("ALLBODYA" in e["summary"] for e in hit_all["matched_entries"])
        )

        # map 排除
        code, map_payload, _, _ = self.run_json(
            ["map", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 0)
        self.assertNotIn("all-private", map_payload["map_text"])
        self.assertNotIn("ALLTITLE", map_payload["map_text"])

    def test_zero_active_entity_treated_private_conservatively(self):
        store = self.build_store()
        ed.write_entity_doc(
            store,
            make_entity(
                "empty-entity",
                title="零条目实体标题 ZEROTITLE",
                aliases=["零条目别名 ZEROALIAS"],
                sensitivity="normal",
                active=[],
            ),
        )
        code, _, _, err = self.run_json(
            ["index", "--rebuild", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 0, err)
        conn = sqlite3.connect(
            store.db_path.as_uri() + "?mode=ro&immutable=1", uri=True
        )
        try:
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM triggers WHERE doc_id='empty-entity'"
                ).fetchone()[0],
                0,
            )
        finally:
            conn.close()
        code, payload, _, _ = self.run_json(
            ["list", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 0)
        item = [e for e in payload["entities"] if e["id"] == "empty-entity"][0]
        self.assertEqual(item["title"], "[private]")
        self.assertEqual(item["aliases"], [])
        self.assertTrue(item["title_masked"])
        code, payload2, _, _ = self.run_json(
            [
                "list",
                "--include-private",
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(code, 0)
        item2 = [e for e in payload2["entities"] if e["id"] == "empty-entity"][0]
        self.assertEqual(item2["title"], "零条目实体标题 ZEROTITLE")
        self.assertEqual(item2["aliases"], ["零条目别名 ZEROALIAS"])
        code, map_payload, _, _ = self.run_json(
            ["map", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 0)
        self.assertNotIn("empty-entity", map_payload["map_text"])


# ---------- 7. CLI 漂移追赶（防手改泄漏 + 绑定地图刷新） ----------


class TestCliDriftCatchup(EdCliTestCase):
    def test_search_catches_up_hand_edit_with_no_prior_index_and_refreshes_map(self):
        store = self.build_store(index=False)
        rules = self.tmp_root / "drift-rules"
        rules.mkdir()
        map_path = rules / "experiencedock-map.mdc"
        map_path.write_text("OLD MAP\n- self — 体重管理\n", encoding="utf-8")
        self.write_registry([self.map_entry(map_path, store.root)])
        self.flip_entity_private(store, "self")

        code, payload, out, err = self.run_json(
            ["search", "体重", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 0, err)
        self.assertNotIn("体重管理", json.dumps(payload, ensure_ascii=False))
        self.assertNotIn("当前体重 70kg", json.dumps(payload, ensure_ascii=False))
        hits = {h["id"]: h for h in payload["hits"]}
        if "self" in hits:
            self.assertEqual(hits["self"]["title"], "[private]")
            self.assertEqual(hits["self"]["matched_entries"], [])

        map_text = map_path.read_text(encoding="utf-8")
        self.assertIn(ed.ED_MAP_SENTINEL, map_text)
        self.assertNotIn("self", map_text)
        self.assertNotIn("体重管理", map_text)
        self.assertIn("life-trip", map_text)

        # 索引已同步：触发器不再含私密实体
        conn = sqlite3.connect(store.db_path.as_uri() + "?mode=ro&immutable=1", uri=True)
        try:
            count = conn.execute(
                "SELECT COUNT(*) FROM triggers WHERE doc_id = 'self'"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(count, 0)

    def test_no_map_sync_suppresses_refresh_but_still_catches_up_and_masks(self):
        store = self.build_store(index=False)
        rules = self.tmp_root / "nosync-rules"
        rules.mkdir()
        map_path = rules / "experiencedock-map.mdc"
        map_path.write_text("OLD MAP\n- self — 体重管理\n", encoding="utf-8")
        self.write_registry([self.map_entry(map_path, store.root)])
        self.flip_entity_private(store, "self")
        before = map_path.read_bytes()
        state_before = hash_tree(self.xdg_dir)

        code, payload, _, err = self.run_json(
            [
                "search",
                "体重",
                "--no-map-sync",
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(code, 0, err)
        dump = json.dumps(payload, ensure_ascii=False)
        self.assertNotIn("体重管理", dump)
        self.assertNotIn("当前体重 70kg", dump)
        self.assertEqual(map_path.read_bytes(), before)
        self.assertEqual(hash_tree(self.xdg_dir), state_before)
        # 索引仍已追赶（防泄漏不依赖地图刷新）
        conn = sqlite3.connect(store.db_path.as_uri() + "?mode=ro&immutable=1", uri=True)
        try:
            count = conn.execute(
                "SELECT COUNT(*) FROM triggers WHERE doc_id = 'self'"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(count, 0)

    def test_no_map_sync_global_flag_position_on_list_keeps_map_untouched(self):
        store = self.build_store(index=True)
        rules = self.tmp_root / "global-flag-rules"
        rules.mkdir()
        map_path = rules / "experiencedock-map.mdc"
        map_path.write_text("KEEP BYTES\n", encoding="utf-8")
        self.write_registry([self.map_entry(map_path, store.root)])
        self.flip_entity_private(store, "self")
        code, payload, _, err = self.run_json(
            [
                "--no-map-sync",
                "list",
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(map_path.read_bytes(), b"KEEP BYTES\n")
        secret = [e for e in payload["entities"] if e["id"] == "secret-entity"][0]
        self.assertEqual(secret["title"], "[private]")


# ---------- 8. JSON 信封与退出码契约 ----------


class TestCliEnvelopeAndExitCodes(EdCliTestCase):
    def test_success_envelopes_carry_schema_version_1(self):
        store = self.build_store(index=True)
        fresh_root = self.tmp_root / "fresh-init"
        argv_list = [
            ["init", "--scope", "global", "--store-dir", str(fresh_root)],
            ["index", "--store-dir", str(store.root)],
            ["doctor", "--store-dir", str(store.root)],
            ["map", "--store-dir", str(store.root)],
            ["list", "--store-dir", str(store.root)],
            ["show", "self", "--store-dir", str(store.root)],
            ["keys", "self", "--store-dir", str(store.root)],
            ["search", "体重", "--store-dir", str(store.root)],
        ]
        for argv in argv_list:
            code, payload, out, err = self.run_json([*argv, "--json"])
            self.assertEqual(code, 0, f"{argv}: {err}")
            self.assertEqual(payload["schema_version"], 1, argv)
            self.assertEqual(payload["status"], "OK", argv)
            self.assertIsInstance(payload, dict)
            # 重新序列化可 round-trip
            self.assertEqual(json.loads(json.dumps(payload)), payload)

    def test_exit_code_fidelity_table_across_error_kinds(self):
        store = self.build_store(index=True)
        # NOT_FOUND：缺失 doc id
        code, payload, _, _ = self.run_json(
            ["show", "ghost-doc", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 5)
        self.assertEqual(payload["schema_version"], 1)
        self.assertEqual(payload["error"]["kind"], "NOT_FOUND")
        self.assertEqual(payload["error"]["exit_code"], 5)
        # 人类模式错误不输出 JSON
        code_h, out_h, _ = self.run_cli(
            ["show", "ghost-doc", "--store-dir", str(store.root)]
        )
        self.assertEqual(code_h, 5)
        self.assertIn("NOT_FOUND", out_h)
        self.assertIn("退出码 5", out_h)
        self.assertNotIn('"schema_version"', out_h)

        # INVALID_INPUT：坏 doc id 语法
        code2, payload2, _, _ = self.run_json(
            ["show", "Bad Id!", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code2, 7)
        self.assertEqual(payload2["error"]["kind"], "INVALID_INPUT")
        self.assertEqual(payload2["error"]["exit_code"], 7)
        code2b, payload2b, _, _ = self.run_json(
            ["keys", "Bad Id!", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code2b, 7)
        self.assertEqual(payload2b["error"]["kind"], "INVALID_INPUT")

        # SCHEMA_VERSION：store 标记版本不符
        bad_store = self.tmp_root / "bad-schema-store"
        bad_store.mkdir()
        state = bad_store / ".ed"
        state.mkdir()
        (state / "store.json").write_text(
            '{"schema_version": 99, "created_at": "2026-12-24T00:00:00Z"}\n',
            encoding="utf-8",
        )
        code3, payload3, _, _ = self.run_json(
            ["list", "--store-dir", str(bad_store), "--json"]
        )
        self.assertEqual(code3, 6)
        self.assertEqual(payload3["schema_version"], 1)
        self.assertEqual(payload3["error"]["kind"], "SCHEMA_VERSION")
        self.assertEqual(payload3["error"]["exit_code"], 6)

        # STALE_BASE：只读 CLI 不可达，走共享信封映射辅助函数验证契约值
        envelope = ed.ed_error_envelope(ed.EdStaleBaseError("STALE_BASE: demo"))
        self.assertEqual(envelope["schema_version"], 1)
        self.assertEqual(envelope["error"]["kind"], "STALE_BASE")
        self.assertEqual(envelope["error"]["exit_code"], 4)

        # USAGE_ERROR：坏 flag（带 --json 时结构化；不带时 stderr）
        code4, payload4, out4, err4 = self.run_json(
            ["list", "--bogus-flag", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code4, 2)
        self.assertEqual(payload4["schema_version"], 1)
        self.assertEqual(payload4["error"]["kind"], "USAGE_ERROR")
        self.assertEqual(payload4["error"]["exit_code"], 2)
        code5, out5, err5 = self.run_cli(
            ["list", "--bogus-flag", "--store-dir", str(store.root)]
        )
        self.assertEqual(code5, 2)
        self.assertTrue(err5.strip())
        self.assertNotIn('"schema_version"', err5)

        # 未初始化（exit 3）与错误信封形状
        code6, payload6, _, _ = self.run_json(
            ["list", "--store-dir", str(self.tmp_root / "nope"), "--json"]
        )
        self.assertEqual(code6, 3)
        self.assertEqual(set(payload6) >= {"schema_version", "error"}, True)
        self.assertEqual(
            set(payload6["error"]) >= {"kind", "exit_code", "message"}, True
        )

        # 普通 ERROR 兜底映射
        generic = ed.ed_error_envelope(ed.EdError("boom"))
        self.assertEqual(generic["error"]["kind"], "ERROR")
        self.assertEqual(generic["error"]["exit_code"], 1)


# ---------- 9. --version / --help / 未知子命令 / 写命令禁令 ----------


class TestCliEntrySurface(EdCliTestCase):
    def test_version_help_and_unknown_subcommands(self):
        code, out, err = self.run_cli(["--version"])
        self.assertEqual(code, 0, err)
        self.assertIn("experiencedock", out)

        code2, out2, err2 = self.run_cli(["--help"])
        self.assertEqual(code2, 0, err2)
        for name in ("init", "index", "doctor", "map", "list", "show", "keys", "search"):
            self.assertIn(name, out2)

        code3, out3, err3 = self.run_cli([])
        self.assertEqual(code3, 2)
        self.assertTrue(err3.strip())

        # 未知子命令：argparse 以未知子命令拒绝（exit 2）
        for forbidden in ("no-such-command",):
            code_f, out_f, err_f = self.run_cli([forbidden])
            self.assertEqual(code_f, 2, forbidden)
            self.assertTrue(err_f.strip(), forbidden)

        # 已移除的迁移子命令：argparse 按未知子命令拒绝（exit 2 + invalid choice）
        code_m, out_m, err_m = self.run_cli(["migrate-janus", "--help"])
        self.assertEqual(code_m, 2, err_m)
        self.assertIn("invalid choice", err_m)

        for name in ("upsert", "patch", "signal", "refactor", "retire", "purge", "undo"):
            code_w, out_w, err_w = self.run_cli([name, "--help"])
            self.assertEqual(code_w, 0, f"{name}: {err_w}")
            self.assertIn(name, out_w)

    def test_help_for_each_read_command_exits_zero(self):
        for name in ("init", "index", "doctor", "map", "list", "show", "keys", "search"):
            code, out, err = self.run_cli([name, "--help"])
            self.assertEqual(code, 0, f"{name}: {err}")
            self.assertIn(name, out)

    def test_subprocess_smoke_shebang_and_json_exit_code(self):
        direct = subprocess.run(
            [str(_CLI_PATH), "--version"],
            capture_output=True,
            text=True,
            env=self.clean_env(),
            cwd=str(self.workspace_dir),
            timeout=20,
        )
        self.assertEqual(direct.returncode, 0, direct.stderr)
        self.assertIn("experiencedock", direct.stdout)

        missing = self.tmp_root / "subprocess-missing"
        injected = subprocess.run(
            [
                sys.executable,
                str(_CLI_PATH),
                "list",
                "--store-dir",
                str(missing),
                "--json",
            ],
            capture_output=True,
            text=True,
            env=self.clean_env(),
            cwd=str(self.workspace_dir),
            timeout=20,
        )
        self.assertEqual(injected.returncode, 3, injected.stderr)
        payload = json.loads(injected.stdout)
        self.assertEqual(payload["schema_version"], 1)
        self.assertEqual(payload["error"]["kind"], "UNINITIALIZED_STORE")


# ---------- 10. 双模输出纪律 ----------


class TestCliOutputDiscipline(EdCliTestCase):
    def test_human_mode_never_emits_raw_json_and_json_roundtrips(self):
        store = self.build_store(index=True)
        human_commands = [
            ["init", "--store-dir", str(store.root)],
            ["index", "--store-dir", str(store.root)],
            ["doctor", "--store-dir", str(store.root)],
            ["map", "--store-dir", str(store.root)],
            ["list", "--store-dir", str(store.root)],
            ["show", "self", "--history", "--store-dir", str(store.root)],
            ["show", "life-trip", "--store-dir", str(store.root)],
            ["keys", "self", "--store-dir", str(store.root)],
            ["search", "体重", "--store-dir", str(store.root)],
        ]
        for argv in human_commands:
            code, out, err = self.run_cli(argv)
            self.assertEqual(code, 0, f"{argv}: {err}")
            self.assertTrue(out.strip(), argv)
            self.assertNotIn('"schema_version"', out, argv)
            try:
                parsed = json.loads(out)
            except ValueError:
                parsed = None
            self.assertIsNone(parsed, f"人类模式不应输出可解析 JSON: {argv}")

        json_commands = [
            ["init", "--store-dir", str(store.root)],
            ["index", "--store-dir", str(store.root)],
            ["doctor", "--store-dir", str(store.root)],
            ["map", "--store-dir", str(store.root)],
            ["list", "--store-dir", str(store.root)],
            ["show", "self", "--history", "--store-dir", str(store.root)],
            ["show", "life-trip", "--store-dir", str(store.root)],
            ["keys", "self", "--store-dir", str(store.root)],
            ["search", "体重", "--store-dir", str(store.root)],
        ]
        for argv in json_commands:
            code, out, err = self.run_cli([*argv, "--json"])
            self.assertEqual(code, 0, f"{argv}: {err}")
            payload = json.loads(out)
            self.assertEqual(payload["schema_version"], 1, argv)
            self.assertEqual(json.loads(json.dumps(payload)), payload, argv)


if __name__ == "__main__":
    unittest.main()

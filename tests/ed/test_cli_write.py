"""ExperienceDock MS6 测试：写 CLI 7 命令（upsert/patch/signal/refactor/retire/purge/undo）。

隔离 HOME / cwd / XDG_STATE_HOME / EXPERIENCEDOCK_DIR 到临时目录；进程内调用
`experiencedock.main([...])` 捕获 stdout/stderr 与退出码，辅以真实子进程崩溃模拟
（`EXPERIENCEDOCK_PURGE_FAULT=markdown_updated` 在 Markdown 删除后、SQLite/侧车
清理前硬崩溃）与钩子子进程探针。P0：守卫顺序、CAS、崩溃安全 purge 与提示 1 写路径
漂移追赶先于绑定 2B 地图刷新。
"""

from __future__ import annotations

import base64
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

from tests.ed.test_store_codec import EdTestCase, hash_tree

_REPO_ROOT = Path(__file__).resolve().parents[2]
_CLI_PATH = _REPO_ROOT / "scripts" / "experiencedock.py"
_HOOK_PATH = _REPO_ROOT / "scripts" / "experiencedock_hook.py"

PURGE_BODY_TOKEN = "PURGEUNIQUEBODY6621"
PURGE_SECRET_TOKEN = "SECRET-PURGE-BODY-5512"
PURGE_NEEDLES = (
    PURGE_BODY_TOKEN.encode("utf-8"),
    PURGE_BODY_TOKEN.lower().encode("utf-8"),
    PURGE_SECRET_TOKEN.encode("utf-8"),
    "体重管理".encode("utf-8"),
)


def _entry(key, *, when="", body="", **fields):
    data = {"key": key, "when": when, "body": body}
    data.update(fields)
    return data


class EdWriteCliTestCase(EdTestCase):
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
        self._orig_trace_hook = ed.ED_PURGE_TRACE_HOOK
        ed.ED_MAP_REFRESH_HOOK = ed._ed_default_map_refresh_hook
        ed.ED_PURGE_TRACE_HOOK = None
        self._payload_seq = 0
        self.addCleanup(self._restore_write_env)

    def _restore_write_env(self):
        ed.ED_MAP_REFRESH_HOOK = self._orig_map_hook
        ed.ED_PURGE_TRACE_HOOK = self._orig_trace_hook
        if self._orig_xdg_state is None:
            os.environ.pop("XDG_STATE_HOME", None)
        else:
            os.environ["XDG_STATE_HOME"] = self._orig_xdg_state
        if self._orig_hook_debug is None:
            os.environ.pop("EXPERIENCEDOCK_HOOK_DEBUG", None)
        else:
            os.environ["EXPERIENCEDOCK_HOOK_DEBUG"] = self._orig_hook_debug

    # ----- 公共夹具 -----

    def init_store(self, name="store"):
        store, _ = ed.init_store(scope="global", store_dir=str(self.tmp_root / name))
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
        except ValueError as exc:
            self.fail(
                f"JSON 输出不可解析（code={code}）: {exc}\nstdout={out!r}\nstderr={err!r}"
            )
        return code, payload, out, err

    def clean_env(self, extra=None):
        env = dict(os.environ)
        env.pop("EXPERIENCEDOCK_DIR", None)
        env.pop("EXPERIENCEDOCK_HOOK_DEBUG", None)
        env.pop(ed.ED_PURGE_FAULT_ENV, None)
        env["HOME"] = str(self.home_dir)
        env["XDG_STATE_HOME"] = str(self.xdg_dir)
        if extra:
            env.update(extra)
        return env

    def payload_file(self, payload, name=None):
        self._payload_seq += 1
        path = self.tmp_root / (name or f"payload-{self._payload_seq}.json")
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return str(path)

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

    def bind_map(self, store, name="map", suffix=".mdc"):
        rules = self.tmp_root / f"{name}-rules"
        rules.mkdir(parents=True, exist_ok=True)
        map_path = rules / f"experiencedock-map{suffix}"
        self.write_registry([self.map_entry(map_path, store.root.resolve())])
        return map_path

    def sha(self, store, relpath):
        return ed.file_sha256(store.root / relpath)

    def markdown_snapshot(self, store):
        snapshot = {}
        for directory in (store.entities_dir, store.lessons_dir):
            if not directory.is_dir():
                continue
            for path in sorted(directory.glob("*.md")):
                snapshot[path.relative_to(store.root).as_posix()] = path.read_bytes()
        return snapshot

    def undo_dir_snapshot(self, store):
        if not store.undo_dir.is_dir():
            return {}
        return {
            path.name: path.read_bytes()
            for path in sorted(store.undo_dir.iterdir())
            if path.is_file()
        }

    def undo_secret_hits(self, store, needle):
        """扫描整个 `.ed/undo/`：原始字节 + 逐字段 base64 解码后查 needle。"""
        hits = []
        b64_needle = base64.b64encode(needle)
        for path in sorted(store.undo_dir.rglob("*")):
            if not path.is_file():
                continue
            raw = path.read_bytes()
            if needle in raw or b64_needle in raw:
                hits.append(str(path))
                continue
            try:
                data = json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                continue
            blobs = []

            def walk(value):
                if isinstance(value, dict):
                    for item in value.values():
                        walk(item)
                elif isinstance(value, list):
                    for item in value:
                        walk(item)
                elif isinstance(value, str):
                    blobs.append(value.encode("utf-8"))
                    try:
                        blobs.append(
                            base64.b64decode(value.encode("ascii"), validate=True)
                        )
                    except (ValueError, TypeError):
                        pass

            walk(data)
            if any(needle in blob for blob in blobs):
                hits.append(str(path))
        return hits

    def assert_no_partial_undo_entries(self, store, affected):
        for path in store.undo_dir.glob("*.json"):
            if path.name == "purge-pending.json" or path.name.endswith("-pending.json"):
                continue
            data = json.loads(path.read_text(encoding="utf-8"))
            files = data.get("files") or {}
            created = data.get("created_paths") or {}
            self.assertTrue(files, f"空/半 undo 条目残留: {path.name}")
            self.assertFalse(set(files) & set(affected), path.name)
            self.assertFalse(set(created) & set(affected), path.name)

    def purge_target(self, store, target):
        code, plan, _, err = self.run_json(
            ["purge", target, "--dry-run", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 0, err)
        code, result, _, err = self.run_json(
            [
                "purge",
                target,
                "--yes",
                "--plan-token",
                plan["plan_token"],
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(code, 0, err)
        self.assertTrue(result["purged"])
        return result

    def artifact_scan(self, store, needles):
        hits = []
        for path in sorted(store.root.rglob("*")):
            if not path.is_file():
                continue
            data = path.read_bytes()
            for needle in needles:
                if needle in data:
                    hits.append((str(path), needle))
                b64 = base64.b64encode(needle)
                if b64 in data:
                    hits.append((str(path), b64))
        return hits

    def run_hook(self, store, payload, *, client="opencode", extra_env=None):
        argv = [
            sys.executable,
            str(_HOOK_PATH),
            "prompt-submit",
            "--client",
            client,
            "--stdin",
            "--store-dir",
            str(store.root),
        ]
        return subprocess.run(
            argv,
            input=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=self.clean_env(extra_env),
            cwd=str(self.workspace_dir),
            timeout=15,
        )

    def run_cli_subprocess(self, argv, extra_env=None):
        return subprocess.run(
            [sys.executable, str(_CLI_PATH), *argv],
            capture_output=True,
            text=True,
            env=self.clean_env(extra_env),
            cwd=str(self.workspace_dir),
            timeout=60,
        )

    # ----- 写命令辅助 -----

    def upsert(
        self,
        store,
        doc_id,
        payload,
        *,
        kind=None,
        base_sha=None,
        origin="user_direct",
        extra_args=(),
    ):
        argv = ["upsert", doc_id, "--from-file", self.payload_file(payload)]
        if kind is not None:
            argv += ["--kind", kind]
        if base_sha is not None:
            argv += ["--base-sha", base_sha]
        if origin is not None:
            argv += ["--origin", origin]
        argv += ["--store-dir", str(store.root), "--json", *extra_args]
        return self.run_json(argv)

    def patch(
        self,
        store,
        doc_id,
        payload,
        *,
        base_sha,
        kind=None,
        origin="user_direct",
        extra_args=(),
    ):
        argv = [
            "patch",
            doc_id,
            "--from-file",
            self.payload_file(payload),
            "--base-sha",
            base_sha,
        ]
        if kind is not None:
            argv += ["--kind", kind]
        if origin is not None:
            argv += ["--origin", origin]
        argv += ["--store-dir", str(store.root), "--json", *extra_args]
        return self.run_json(argv)

    def keys(self, store, doc_id, *extra):
        return self.run_json(
            ["keys", doc_id, "--store-dir", str(store.root), "--json", *extra]
        )

    def show(self, store, doc_id, *extra):
        return self.run_json(
            ["show", doc_id, "--store-dir", str(store.root), "--json", *extra]
        )

    def undo(self, store, *extra):
        return self.run_json(
            ["undo", "--store-dir", str(store.root), "--json", *extra]
        )

    def retire(
        self, store, doc_id, *, base_sha, key=None, when=None, origin="user_direct",
        extra_args=(),
    ):
        argv = [
            "retire",
            doc_id,
            "--base-sha",
            base_sha,
            "--origin",
            origin,
            "--store-dir",
            str(store.root),
            "--json",
        ]
        if key is not None:
            argv += ["--key", key]
        if when is not None:
            argv += ["--when", when]
        argv += list(extra_args)
        return self.run_json(argv)

    def refactor(self, store, *op_argv, extra_args=()):
        argv = [
            "refactor",
            *op_argv,
            "--store-dir",
            str(store.root),
            "--json",
            *extra_args,
        ]
        return self.run_json(argv)

    def create_entity(self, store, doc_id, entries, *, title=None, extra=None):
        payload = {"title": title or doc_id, "entries": entries}
        if extra:
            payload.update(extra)
        code, data, _, err = self.upsert(store, doc_id, payload, kind="entity")
        self.assertEqual(code, 0, err)
        return data

    def build_purge_store(self, name="purge-store"):
        store = self.init_store(name)
        created = self.create_entity(
            store,
            "self",
            [
                _entry("weight", body=f"当前体重 70kg {PURGE_BODY_TOKEN}"),
                _entry(
                    "secret",
                    sensitivity="private",
                    body=f"私密正文 {PURGE_SECRET_TOKEN}",
                ),
            ],
            title="体重管理",
            extra={"aliases": ["me"], "scopes": ["personal"]},
        )
        code, _patched, _, err = self.patch(
            store,
            "self",
            {
                "entries": [
                    _entry("weight", body=f"当前体重 69kg {PURGE_BODY_TOKEN}")
                ]
            },
            base_sha=created["file_sha256"],
        )
        self.assertEqual(code, 0, err)
        self.create_entity(
            store, "harmless", [_entry("k", body="无关正文 HARMLESS")], title="无关实体"
        )
        today = ed.ed_today()
        expires = ed.observation_expires_at(today)
        ed.save_observations(
            store,
            [
                {
                    "topic_key": "self",
                    "label": "体重管理",
                    "sessions": ["s1"],
                    "first_seen": today,
                    "last_seen": today,
                    "expires_at": expires,
                    "entity_id": "self",
                },
                {
                    "topic_key": "self:weight",
                    "label": "weight",
                    "sessions": ["s1"],
                    "first_seen": today,
                    "last_seen": today,
                    "expires_at": expires,
                    "entity_id": "self",
                    "key": "weight",
                },
                {
                    "topic_key": "unrelated",
                    "label": "无关",
                    "sessions": ["s1"],
                    "first_seen": today,
                    "last_seen": today,
                    "expires_at": expires,
                },
            ],
        )
        ed.save_stats(
            store,
            {
                "self": {
                    "helpful": 1,
                    "harmful": 0,
                    "last_feedback_at": ed.ed_now_iso(),
                },
                "unrelated": {
                    "helpful": 2,
                    "harmful": 1,
                    "last_feedback_at": ed.ed_now_iso(),
                },
            },
        )
        return store


# ---------- 1. AC3：upsert/patch/守卫/重构/undo ----------


class TestUpsertPatchAndBodies(EdWriteCliTestCase):
    def test_upsert_entity_same_pair_replace_sinks_and_when_coexists(self):
        store = self.init_store()
        code, created, _, err = self.upsert(
            store,
            "self",
            {
                "title": "体重管理",
                "entries": [
                    _entry("weight", body="v1 当前 70kg"),
                    _entry("weight", when=" Work Day ", body="工作日 71kg"),
                ],
            },
            kind="entity",
        )
        self.assertEqual(code, 0, err)
        self.assertTrue(created["created"])
        self.assertEqual(created["undo_state"], "committed")
        self.assertEqual(created["undo_slots_created"], 1)
        self.assertEqual(
            created["file_sha256"], self.sha(store, "entities/self.md")
        )

        code, keys, _, err = self.keys(store, "self")
        self.assertEqual(code, 0, err)
        pairs = {(e["key"], e["when"]) for e in keys["entries"]}
        self.assertEqual(pairs, {("weight", ""), ("weight", "work-day")})
        sha0 = keys["file_sha256"]

        code, updated, _, err = self.upsert(
            store,
            "self",
            {"entries": [_entry("weight", body="v2 当前 69kg")]},
            base_sha=sha0,
        )
        self.assertEqual(code, 0, err)
        self.assertFalse(updated["created"])
        self.assertNotEqual(updated["file_sha256"], sha0)
        self.assertEqual(
            updated["file_sha256"], self.sha(store, "entities/self.md")
        )
        self.assertNotEqual(updated["undo_entry_id"], created["undo_entry_id"])

        code, shown, _, err = self.show(store, "self", "--history")
        self.assertEqual(code, 0, err)
        by_pair = {(e["key"], e["when"]): e for e in shown["entries"]}
        self.assertEqual(by_pair[("weight", "")]["body"], "v2 当前 69kg")
        self.assertEqual(by_pair[("weight", "work-day")]["body"], "工作日 71kg")
        self.assertTrue(
            any(
                h["key"] == "weight"
                and h["when"] == ""
                and h["body"] == "v1 当前 70kg"
                for h in shown["history"]
            )
        )

    def test_entity_and_lesson_markdown_markers_roundtrip_byte_stable(self):
        store = self.init_store()
        entity_body = (
            "第一行\n## History\n---\n- [fake] (when= | source=stated)\n"
            "  缩进续行\n\n末尾"
        )
        code, created, _, err = self.upsert(
            store,
            "self",
            {"title": "对抗正文", "entries": [_entry("weight", body=entity_body)]},
            kind="entity",
        )
        self.assertEqual(code, 0, err)
        raw = ed.entity_doc_path(store, "self").read_bytes()
        parsed = ed.parse_entity_text(raw.decode("utf-8"), doc_id="self")
        self.assertEqual(ed.render_entity_text(parsed).encode("utf-8"), raw)
        code, shown, _, err = self.show(store, "self")
        self.assertEqual(code, 0, err)
        self.assertEqual(shown["entries"][0]["body"], entity_body)

        code, patched, _, err = self.patch(
            store,
            "self",
            {"entries": [_entry("note", body="附加条目")]},
            base_sha=created["file_sha256"],
        )
        self.assertEqual(code, 0, err)
        code, shown2, _, err = self.show(store, "self")
        self.assertEqual(code, 0, err)
        self.assertEqual(shown2["entries"][0]["body"], entity_body)

        lesson_applies = "适用条件第一行\n## Lesson\n---\n- [x] 伪"
        lesson_body = "## Applies When\n第一行\n\n第二行\n---\n- [x]\n中文"
        code, created_l, _, err = self.upsert(
            store,
            "deploy-check",
            {
                "title": "发布前检查",
                "domain": "engineering",
                "freshness": "evergreen",
                "applies_when": lesson_applies,
                "lesson": lesson_body,
            },
            kind="lesson",
        )
        self.assertEqual(code, 0, err)
        raw_l = ed.lesson_doc_path(store, "deploy-check").read_bytes()
        parsed_l = ed.parse_lesson_text(raw_l.decode("utf-8"), doc_id="deploy-check")
        self.assertEqual(ed.render_lesson_text(parsed_l).encode("utf-8"), raw_l)
        code, shown_l, _, err = self.show(store, "deploy-check")
        self.assertEqual(code, 0, err)
        self.assertEqual(shown_l["applies_when"], lesson_applies)
        self.assertEqual(shown_l["lesson"], lesson_body)

        code, _patched_l, _, err = self.patch(
            store,
            "deploy-check",
            {"lesson": lesson_body + "\n追加行"},
            base_sha=created_l["file_sha256"],
        )
        self.assertEqual(code, 0, err)
        code, shown_l2, _, err = self.show(store, "deploy-check")
        self.assertEqual(code, 0, err)
        self.assertEqual(shown_l2["applies_when"], lesson_applies)
        self.assertEqual(shown_l2["lesson"], lesson_body + "\n追加行")

    def test_stale_base_sha_exits_4_zero_writes(self):
        store = self.init_store()
        self.create_entity(store, "self", [_entry("weight", body="v1")])
        self.create_entity(
            store,
            "multi",
            [_entry("a", body="a"), _entry("b", body="b")],
        )
        before = hash_tree(store.root)
        code, payload, _, _ = self.patch(
            store,
            "self",
            {"entries": [_entry("weight", body="v2")]},
            base_sha="0" * 64,
        )
        self.assertEqual(code, 4)
        self.assertEqual(payload["error"]["kind"], "STALE_BASE")
        self.assertEqual(payload["error"]["exit_code"], 4)
        self.assertEqual(hash_tree(store.root), before)

        code, payload, _, _ = self.upsert(
            store,
            "self",
            {"entries": [_entry("weight", body="v2")]},
            base_sha="f" * 64,
        )
        self.assertEqual(code, 4)
        self.assertEqual(payload["error"]["kind"], "STALE_BASE")
        self.assertEqual(hash_tree(store.root), before)

        code, payload, _, _ = self.refactor(
            store, "merge-keys", "multi", "a", "b", "--base-sha", "0" * 64
        )
        self.assertEqual(code, 4)
        self.assertEqual(hash_tree(store.root), before)

        code, payload, _, _ = self.refactor(
            store,
            "split-key",
            "multi",
            "a",
            "--into",
            json.dumps([{"when": "x", "body": "sx"}]),
            "--base-sha",
            "0" * 64,
        )
        self.assertEqual(code, 4)
        self.assertEqual(hash_tree(store.root), before)

        code, payload, _, _ = self.retire(
            store, "self", base_sha="0" * 64
        )
        self.assertEqual(code, 4)
        self.assertEqual(hash_tree(store.root), before)

    def test_origin_external_and_tool_rejected_exit_7_zero_writes(self):
        store = self.init_store()
        self.create_entity(store, "self", [_entry("weight", body="v1")])
        self.create_entity(store, "multi", [_entry("a", body="a"), _entry("b", body="b")])
        sha = self.sha(store, "entities/self.md")
        multi_sha = self.sha(store, "entities/multi.md")
        before = hash_tree(store.root)
        for origin in ("external", "tool", "migrated"):
            code, payload, _, _ = self.upsert(
                store,
                "newdoc",
                {"title": "新文档", "entries": [_entry("k", body="x")]},
                kind="entity",
                origin=origin,
            )
            self.assertEqual(code, 7, origin)
            self.assertIn("ORIGIN", payload["error"]["message"])
            self.assertEqual(hash_tree(store.root), before)

            code, payload, _, _ = self.patch(
                store,
                "self",
                {"entries": [_entry("weight", body="v2")]},
                base_sha=sha,
                origin=origin,
            )
            self.assertEqual(code, 7, origin)
            self.assertEqual(hash_tree(store.root), before)

            code, payload, _, _ = self.retire(
                store, "self", base_sha=sha, origin=origin
            )
            self.assertEqual(code, 7, origin)
            self.assertEqual(hash_tree(store.root), before)

            code, payload, _, _ = self.refactor(
                store,
                "merge-keys",
                "multi",
                "a",
                "b",
                "--base-sha",
                multi_sha,
                "--origin",
                origin,
            )
            self.assertEqual(code, 7, origin)
            self.assertEqual(hash_tree(store.root), before)

            code, payload, _, _ = self.refactor(
                store,
                "split-key",
                "multi",
                "a",
                "--into",
                json.dumps([{"when": "x", "body": "sx"}]),
                "--base-sha",
                multi_sha,
                "--origin",
                origin,
            )
            self.assertEqual(code, 7, origin)
            self.assertEqual(hash_tree(store.root), before)

    def test_payload_from_file_discipline_errors_zero_writes(self):
        store = self.init_store()
        before = hash_tree(store.root)
        code, _out, err = self.run_cli(
            ["upsert", "self", "--kind", "entity", "--store-dir", str(store.root)]
        )
        self.assertEqual(code, 2)
        self.assertTrue(err.strip())

        code, payload, _, _ = self.run_json(
            [
                "upsert",
                "self",
                "--kind",
                "entity",
                "--from-file",
                str(self.tmp_root / "missing.json"),
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(code, 7)
        self.assertEqual(payload["error"]["kind"], "INVALID_INPUT")

        bad = self.tmp_root / "bad.json"
        bad.write_text("{not json", encoding="utf-8")
        code, payload, _, _ = self.run_json(
            [
                "upsert",
                "self",
                "--kind",
                "entity",
                "--from-file",
                str(bad),
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(code, 7)

        arr = self.tmp_root / "arr.json"
        arr.write_text("[1, 2]", encoding="utf-8")
        code, payload, _, _ = self.run_json(
            [
                "upsert",
                "self",
                "--kind",
                "entity",
                "--from-file",
                str(arr),
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(code, 7)

        unknown = self.payload_file({"title": "T", "bogus_field": 1})
        code, payload, _, _ = self.run_json(
            [
                "upsert",
                "self",
                "--kind",
                "entity",
                "--from-file",
                unknown,
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(code, 7)
        self.assertEqual(hash_tree(store.root), before)

    def test_refactor_split_key_and_undo(self):
        store = self.init_store()
        created = self.create_entity(
            store,
            "self",
            [
                _entry("weight", body="默认 70kg", source="stated"),
                _entry("other", body="其它"),
            ],
        )
        pre_md = self.markdown_snapshot(store)
        pre_undo = self.undo_dir_snapshot(store)
        into = json.dumps(
            [
                {"when": "workday", "body": "工作日 71kg"},
                {"when": "weekend", "body": "周末 69kg", "freshness": "review_after:30d"},
            ],
            ensure_ascii=False,
        )
        code, payload, _, err = self.refactor(
            store,
            "split-key",
            "self",
            "weight",
            "--into",
            into,
            "--base-sha",
            created["file_sha256"],
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(payload["refactor_op"], "split-key")
        self.assertNotEqual(payload["file_sha256"], created["file_sha256"])
        doc = ed.read_entity_doc(store, "self")
        pairs = {(e.key, e.when): e for e in doc.active}
        self.assertNotIn(("weight", ""), pairs)
        self.assertEqual(pairs[("weight", "workday")].body, "工作日 71kg")
        self.assertEqual(pairs[("weight", "weekend")].body, "周末 69kg")
        self.assertEqual(pairs[("weight", "weekend")].freshness, "review_after:30d")
        self.assertEqual(pairs[("weight", "weekend")].source, "stated")
        self.assertIn(("other", ""), pairs)
        self.assertTrue(
            any(
                h.key == "weight" and h.when == "" and h.body == "默认 70kg"
                for h in doc.history
            )
        )

        code, undone, _, err = self.undo(store)
        self.assertEqual(code, 0, err)
        self.assertEqual(undone["undo_state"], "applied")
        self.assertEqual(self.markdown_snapshot(store), pre_md)
        self.assertEqual(self.undo_dir_snapshot(store), pre_undo)

    def test_refactor_split_key_duplicate_and_surviving_collision_exit_7_zero_writes(self):
        store = self.init_store()
        created = self.create_entity(
            store,
            "self",
            [
                _entry("weight", body="默认 70kg"),
                _entry("weight", when="weekend", body="周末原值"),
            ],
        )
        before = hash_tree(store.root)
        duplicate = json.dumps(
            [
                {"when": "workday", "body": "上午"},
                {"when": "workday", "body": "下午"},
            ],
            ensure_ascii=False,
        )
        code, payload, _, _ = self.refactor(
            store,
            "split-key",
            "self",
            "weight",
            "--into",
            duplicate,
            "--base-sha",
            created["file_sha256"],
        )
        self.assertEqual(code, 7)
        self.assertEqual(payload["error"]["kind"], "INVALID_INPUT")
        self.assertIn("重复", payload["error"]["message"])
        self.assertEqual(hash_tree(store.root), before)

        collision = json.dumps(
            [{"when": "weekend", "body": "新周末"}], ensure_ascii=False
        )
        code, payload, _, _ = self.refactor(
            store,
            "split-key",
            "self",
            "weight",
            "--into",
            collision,
            "--base-sha",
            created["file_sha256"],
        )
        self.assertEqual(code, 7)
        self.assertEqual(payload["error"]["kind"], "INVALID_INPUT")
        self.assertIn("冲突", payload["error"]["message"])
        self.assertEqual(hash_tree(store.root), before)
        doc = ed.read_entity_doc(store, "self")
        self.assertEqual(
            [(e.key, e.when, e.body) for e in doc.active],
            [("weight", "", "默认 70kg"), ("weight", "weekend", "周末原值")],
        )
        self.assertEqual(doc.history, [])

    def test_refactor_split_key_file_input_and_when_disambiguation(self):
        store = self.init_store()
        created = self.create_entity(
            store,
            "self",
            [
                _entry("weight", when="workday", body="工作日原值"),
                _entry("weight", when="weekend", body="周末原值"),
            ],
        )
        into_file = self.tmp_root / "split.json"
        into_file.write_text(
            json.dumps(
                [
                    {"when": "workday-am", "body": "工作日上午"},
                    {"when": "workday-pm", "body": "工作日下午"},
                ],
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        before = hash_tree(store.root)
        # 多 when 变体且无默认条目：缺 --when → INVALID_INPUT 零写盘
        code, payload, _, _ = self.refactor(
            store,
            "split-key",
            "self",
            "weight",
            "--into",
            str(into_file),
            "--base-sha",
            created["file_sha256"],
        )
        self.assertEqual(code, 7)
        self.assertEqual(hash_tree(store.root), before)

        code, payload, _, err = self.refactor(
            store,
            "split-key",
            "self",
            "weight",
            "--into",
            str(into_file),
            "--when",
            "workday",
            "--base-sha",
            created["file_sha256"],
        )
        self.assertEqual(code, 0, err)
        doc = ed.read_entity_doc(store, "self")
        pairs = {(e.key, e.when): e.body for e in doc.active}
        self.assertEqual(pairs[("weight", "workday-am")], "工作日上午")
        self.assertEqual(pairs[("weight", "workday-pm")], "工作日下午")
        self.assertEqual(pairs[("weight", "weekend")], "周末原值")
        self.assertNotIn(("weight", "workday"), pairs)

    def test_refactor_merge_keys_conflicts_sink_and_undo(self):
        store = self.init_store()
        created = self.create_entity(
            store,
            "self",
            [
                _entry("weight", body="A 旧默认", updated_at="2026-12-20"),
                _entry("body-weight", body="B 新默认", updated_at="2026-12-24"),
                _entry(
                    "body-weight",
                    when="workday",
                    body="B 工作日",
                    updated_at="2026-12-24",
                ),
            ],
        )
        pre_md = self.markdown_snapshot(store)
        pre_undo = self.undo_dir_snapshot(store)
        code, payload, _, err = self.refactor(
            store,
            "merge-keys",
            "self",
            "weight",
            "body-weight",
            "--base-sha",
            created["file_sha256"],
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(payload["refactor_op"], "merge-keys")
        doc = ed.read_entity_doc(store, "self")
        self.assertTrue(all(e.key == "weight" for e in doc.active))
        by_when = {e.when: e for e in doc.active}
        self.assertEqual(by_when[""].body, "B 新默认")
        self.assertEqual(by_when["workday"].body, "B 工作日")
        self.assertTrue(
            any(
                h.key == "weight" and h.when == "" and h.body == "A 旧默认"
                for h in doc.history
            )
        )
        self.assertEqual(
            ed.resolve_effective_entry(doc, "weight", "workday").body, "B 工作日"
        )
        self.assertEqual(ed.resolve_effective_entry(doc, "weight").body, "B 新默认")

        code, undone, _, err = self.undo(store)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.markdown_snapshot(store), pre_md)
        self.assertEqual(self.undo_dir_snapshot(store), pre_undo)

    def test_refactor_move_key_conflict_and_undo(self):
        store = self.init_store()
        a = self.create_entity(
            store,
            "alpha",
            [
                _entry("weight", body="alpha 默认", updated_at="2026-12-20"),
                _entry(
                    "weight", when="workday", body="alpha 工作日", updated_at="2026-12-24"
                ),
                _entry("other", body="alpha 其它"),
            ],
        )
        b = self.create_entity(
            store,
            "beta",
            [
                _entry(
                    "weight",
                    when="workday",
                    body="beta 旧工作日",
                    updated_at="2026-12-22",
                ),
                _entry("keep", body="beta 保留"),
            ],
        )
        pre_md = self.markdown_snapshot(store)
        pre_undo = self.undo_dir_snapshot(store)
        code, payload, _, err = self.refactor(
            store,
            "move-key",
            "alpha",
            "weight",
            "--to",
            "beta",
            "--base-sha",
            a["file_sha256"],
            "--dst-base-sha",
            b["file_sha256"],
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(payload["refactor_op"], "move-key")
        self.assertEqual(len(payload["files"]), 2)
        self.assertTrue(all(f["file_sha256"] for f in payload["files"]))
        src = ed.read_entity_doc(store, "alpha")
        dst = ed.read_entity_doc(store, "beta")
        self.assertEqual([e.key for e in src.active], ["other"])
        dst_pairs = {(e.key, e.when): e.body for e in dst.active}
        self.assertEqual(dst_pairs[("weight", "")], "alpha 默认")
        self.assertEqual(dst_pairs[("weight", "workday")], "alpha 工作日")
        self.assertEqual(dst_pairs[("keep", "")], "beta 保留")
        self.assertTrue(
            any(
                h.key == "weight"
                and h.when == "workday"
                and h.body == "beta 旧工作日"
                for h in dst.history
            )
        )

        code, undone, _, err = self.undo(store)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.markdown_snapshot(store), pre_md)
        self.assertEqual(self.undo_dir_snapshot(store), pre_undo)

    def test_refactor_merge_entity_and_undo(self):
        store = self.init_store()
        a = self.create_entity(
            store,
            "alpha",
            [
                _entry("weight", body="alpha 默认", updated_at="2026-12-24"),
                _entry("note", body="alpha 备注"),
            ],
            extra={"aliases": ["a1"], "scopes": ["s1"], "legacy_ids": ["old-a"]},
        )
        b = self.create_entity(
            store,
            "beta",
            [
                _entry("weight", body="beta 旧默认", updated_at="2026-12-20"),
                _entry("keep", body="beta 保留"),
            ],
            extra={"aliases": ["b1"], "scopes": ["s2"], "legacy_ids": ["old-b"]},
        )
        code, patched, _, err = self.patch(
            store,
            "alpha",
            {"entries": [_entry("note", body="alpha 备注 v2")]},
            base_sha=a["file_sha256"],
        )
        self.assertEqual(code, 0, err)
        pre_md = self.markdown_snapshot(store)
        pre_undo = self.undo_dir_snapshot(store)
        code, payload, _, err = self.refactor(
            store,
            "merge-entity",
            "alpha",
            "--into",
            "beta",
            "--base-sha",
            patched["file_sha256"],
            "--dst-base-sha",
            b["file_sha256"],
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(payload["refactor_op"], "merge-entity")
        self.assertFalse(ed.entity_doc_path(store, "alpha").exists())
        dst = ed.read_entity_doc(store, "beta")
        self.assertEqual(dst.aliases, ["b1", "a1"])
        self.assertEqual(dst.scopes, ["s2", "s1"])
        self.assertEqual(dst.legacy_ids, ["old-b", "old-a"])
        pairs = {(e.key, e.when): e.body for e in dst.active}
        self.assertEqual(pairs[("weight", "")], "alpha 默认")
        self.assertEqual(pairs[("keep", "")], "beta 保留")
        self.assertEqual(pairs[("note", "")], "alpha 备注 v2")
        self.assertTrue(
            any(h.key == "weight" and h.body == "beta 旧默认" for h in dst.history)
        )
        self.assertTrue(
            any(h.key == "note" and h.body == "alpha 备注" for h in dst.history)
        )

        code, undone, _, err = self.undo(store)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.markdown_snapshot(store), pre_md)
        self.assertEqual(self.undo_dir_snapshot(store), pre_undo)

    def test_refactor_move_key_stale_cas_either_doc_exit_4_zero_writes(self):
        store = self.init_store()
        a = self.create_entity(
            store, "alpha", [_entry("weight", body="a"), _entry("other", body="o")]
        )
        b = self.create_entity(store, "beta", [_entry("keep", body="b")])
        before = hash_tree(store.root)
        code, payload, _, _ = self.refactor(
            store,
            "move-key",
            "alpha",
            "weight",
            "--to",
            "beta",
            "--base-sha",
            "0" * 64,
            "--dst-base-sha",
            b["file_sha256"],
        )
        self.assertEqual(code, 4)
        self.assertEqual(payload["error"]["kind"], "STALE_BASE")
        self.assertEqual(hash_tree(store.root), before)
        code, payload, _, _ = self.refactor(
            store,
            "move-key",
            "alpha",
            "weight",
            "--to",
            "beta",
            "--base-sha",
            a["file_sha256"],
            "--dst-base-sha",
            "0" * 64,
        )
        self.assertEqual(code, 4)
        self.assertEqual(payload["error"]["kind"], "STALE_BASE")
        self.assertEqual(hash_tree(store.root), before)

    def test_refactor_merge_entity_stale_cas_either_doc_exit_4_zero_writes(self):
        store = self.init_store()
        a = self.create_entity(store, "alpha", [_entry("weight", body="a")])
        b = self.create_entity(store, "beta", [_entry("keep", body="b")])
        before = hash_tree(store.root)
        code, payload, _, _ = self.refactor(
            store,
            "merge-entity",
            "alpha",
            "--into",
            "beta",
            "--base-sha",
            "0" * 64,
            "--dst-base-sha",
            b["file_sha256"],
        )
        self.assertEqual(code, 4)
        self.assertEqual(payload["error"]["kind"], "STALE_BASE")
        self.assertEqual(hash_tree(store.root), before)
        code, payload, _, _ = self.refactor(
            store,
            "merge-entity",
            "alpha",
            "--into",
            "beta",
            "--base-sha",
            a["file_sha256"],
            "--dst-base-sha",
            "0" * 64,
        )
        self.assertEqual(code, 4)
        self.assertEqual(payload["error"]["kind"], "STALE_BASE")
        self.assertEqual(hash_tree(store.root), before)

    def test_refactor_move_key_and_merge_entity_origin_external_tool_zero_writes(self):
        store = self.init_store()
        a = self.create_entity(store, "alpha", [_entry("weight", body="a")])
        b = self.create_entity(store, "beta", [_entry("keep", body="b")])
        before = hash_tree(store.root)
        for origin in ("external", "tool"):
            code, payload, _, _ = self.refactor(
                store,
                "move-key",
                "alpha",
                "weight",
                "--to",
                "beta",
                "--base-sha",
                a["file_sha256"],
                "--dst-base-sha",
                b["file_sha256"],
                "--origin",
                origin,
            )
            self.assertEqual(code, 7, origin)
            self.assertIn("ORIGIN", payload["error"]["message"])
            self.assertEqual(hash_tree(store.root), before)
            code, payload, _, _ = self.refactor(
                store,
                "merge-entity",
                "alpha",
                "--into",
                "beta",
                "--base-sha",
                a["file_sha256"],
                "--dst-base-sha",
                b["file_sha256"],
                "--origin",
                origin,
            )
            self.assertEqual(code, 7, origin)
            self.assertIn("ORIGIN", payload["error"]["message"])
            self.assertEqual(hash_tree(store.root), before)

    def test_retire_key_entity_sinks_to_history_and_lesson_key_rejected(self):
        store = self.init_store()
        created = self.create_entity(
            store,
            "self",
            [
                _entry("weight", body="v1 体重"),
                _entry("other", body="其它"),
            ],
            extra={"updated_at": "2020-01-01"},
        )
        code, payload, _, err = self.retire(
            store, "self", base_sha=created["file_sha256"], key="weight"
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(payload["retired_entry"], {"key": "weight", "when": ""})
        self.assertEqual(payload["new_status"], "active")
        self.assertNotEqual(payload["file_sha256"], created["file_sha256"])
        self.assertEqual(
            payload["file_sha256"], self.sha(store, "entities/self.md")
        )
        self.assertEqual(payload["undo_state"], "committed")
        doc = ed.read_entity_doc(store, "self")
        self.assertEqual([e.key for e in doc.active], ["other"])
        self.assertEqual(doc.updated_at, ed.ed_today())
        self.assertTrue(
            any(
                h.key == "weight"
                and h.body == "v1 体重"
                and h.reason == "retire"
                for h in doc.history
            )
        )
        code, shown, _, err = self.show(store, "self", "--history")
        self.assertEqual(code, 0, err)
        self.assertTrue(
            any(
                h["key"] == "weight" and h["reason"] == "retire"
                for h in shown["history"]
            )
        )

        code, _gl, _, err = self.upsert(
            store,
            "gamma",
            {
                "title": "Gamma",
                "domain": "life",
                "freshness": "evergreen",
                "applies_when": "w",
                "lesson": "l",
            },
            kind="lesson",
        )
        self.assertEqual(code, 0, err)
        before = hash_tree(store.root)
        code, payload, _, _ = self.retire(
            store,
            "gamma",
            base_sha=self.sha(store, "lessons/gamma.md"),
            key="weight",
        )
        self.assertEqual(code, 7)
        self.assertEqual(payload["error"]["kind"], "INVALID_INPUT")
        self.assertEqual(hash_tree(store.root), before)

    def test_refactor_merge_entity_private_sensitivity_union(self):
        store = self.init_store()
        a = self.create_entity(
            store,
            "secret",
            [_entry("k", sensitivity="private", body="秘密")],
            extra={"sensitivity": "private"},
        )
        b = self.create_entity(store, "public", [_entry("k2", body="公开")])
        map_path = self.bind_map(store, "merge-private-map")
        code, _, _, err = self.run_json(
            ["index", "--rebuild", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 0, err)
        initial_map = map_path.read_text(encoding="utf-8")
        self.assertIn("public", initial_map)
        self.assertNotIn("secret", initial_map)
        code, payload, _, err = self.refactor(
            store,
            "merge-entity",
            "secret",
            "--into",
            "public",
            "--base-sha",
            a["file_sha256"],
            "--dst-base-sha",
            b["file_sha256"],
        )
        self.assertEqual(code, 0, err)
        dst = ed.read_entity_doc(store, "public")
        self.assertEqual(dst.sensitivity, "private")
        self.assertTrue(payload["map_refreshed"])
        map_text = map_path.read_text(encoding="utf-8")
        self.assertNotIn("public", map_text)
        self.assertNotIn("secret", map_text)
        conn = sqlite3.connect(
            store.db_path.as_uri() + "?mode=ro&immutable=1", uri=True
        )
        try:
            self.assertEqual(
                conn.execute(
                    "SELECT sensitivity FROM docs WHERE kind='entity' AND doc_id='public'"
                ).fetchone()[0],
                "private",
            )
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM triggers WHERE doc_id='public'"
                ).fetchone()[0],
                0,
            )
        finally:
            conn.close()

    def test_undo_discard_pending_requires_yes_exit_2_and_yes_discards(self):
        store = self.init_store()
        self.create_entity(store, "self", [_entry("weight", body="v1")])
        path = ed.entity_doc_path(store, "self")
        change = ed.EdFileChange(
            relpath="entities/self.md",
            kind="replace",
            expected_sha=ed.file_sha256(path),
            post_text=path.read_text(encoding="utf-8"),
        )
        pending = ed.ed_undo_create_pending(store, "patch", [change])
        pending_name = f"{pending['entry_id']}-pending.json"
        self.assertTrue((store.undo_dir / pending_name).is_file())

        before = hash_tree(store.root)
        code, payload, _, err = self.run_json(
            ["undo", "--discard-pending", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 2)
        self.assertEqual(payload["status"], "USAGE_ERROR")
        self.assertTrue(payload["consent_required"])
        self.assertFalse(payload["discarded"])
        self.assertEqual(payload["entry_id"], pending["entry_id"])
        self.assertTrue(payload.get("hint"))
        rows = payload["files"]
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["relpath"], "entities/self.md")
        self.assertEqual(row["live_sha256"], ed.file_sha256(path))
        self.assertEqual(row["pre_sha"], ed.file_sha256(path))
        self.assertIsNotNone(row["intended_post_sha"])
        self.assertEqual(row["match"], "pre")
        self.assertEqual(hash_tree(store.root), before)
        self.assertTrue((store.undo_dir / pending_name).is_file())

        code_h, out_h, _err_h = self.run_cli(
            ["undo", "--discard-pending", "--store-dir", str(store.root)]
        )
        self.assertEqual(code_h, 2)
        self.assertIn("entities/self.md", out_h)
        self.assertIn("match=pre", out_h)
        self.assertIn("USAGE_ERROR", out_h)
        self.assertEqual(hash_tree(store.root), before)
        self.assertTrue((store.undo_dir / pending_name).is_file())

        code_y, out_y, _ = self.run_cli(
            ["undo", "--yes", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code_y, 2)
        self.assertEqual(hash_tree(store.root), before)

        others_before = {
            p.relative_to(store.root).as_posix(): p.read_bytes()
            for p in store.root.rglob("*")
            if p.is_file() and p.name != pending_name
        }
        code, payload, _, err = self.run_json(
            [
                "undo",
                "--discard-pending",
                "--yes",
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(code, 0, err)
        self.assertTrue(payload["discarded"])
        self.assertFalse(payload["consent_required"])
        self.assertEqual(payload["undo_slots_created"], 0)
        self.assertFalse((store.undo_dir / pending_name).exists())
        others_after = {
            p.relative_to(store.root).as_posix(): p.read_bytes()
            for p in store.root.rglob("*")
            if p.is_file()
        }
        self.assertEqual(others_after, others_before)

    def test_undo_stale_base_on_hand_edit_exits_4_zero_writes(self):
        store = self.init_store()
        created = self.create_entity(store, "self", [_entry("weight", body="v1")])
        code, patched, _, err = self.patch(
            store,
            "self",
            {"entries": [_entry("weight", body="v2")]},
            base_sha=created["file_sha256"],
        )
        self.assertEqual(code, 0, err)
        path = ed.entity_doc_path(store, "self")
        hand_text = path.read_text(encoding="utf-8").replace("v2", "v2 HAND-EDIT")
        path.write_text(hand_text, encoding="utf-8")
        before = hash_tree(store.root)
        code, payload, _, _ = self.undo(store)
        self.assertEqual(code, 4)
        self.assertEqual(payload["error"]["kind"], "STALE_BASE")
        self.assertEqual(path.read_text(encoding="utf-8"), hand_text)
        self.assertEqual(hash_tree(store.root), before)
        self.assertIn(
            patched["undo_entry_id"],
            [e["entry_id"] for e in ed.ed_undo_list_entries(store)],
        )

    def test_undo_stale_base_multifile_checks_all_files_before_writing(self):
        store = self.init_store()
        a = self.create_entity(store, "alpha", [_entry("k", body="alpha v1")])
        b = self.create_entity(store, "beta", [_entry("k", body="beta v1")])
        code, moved, _, err = self.refactor(
            store,
            "move-key",
            "alpha",
            "k",
            "--to",
            "beta",
            "--base-sha",
            a["file_sha256"],
            "--dst-base-sha",
            b["file_sha256"],
        )
        self.assertEqual(code, 0, err)
        alpha_path = ed.entity_doc_path(store, "alpha")
        beta_path = ed.entity_doc_path(store, "beta")
        beta_text = beta_path.read_text(encoding="utf-8")
        self.assertIn("beta v1", beta_text)
        beta_path.write_text(
            beta_text.replace("beta v1", "beta v1 HAND"), encoding="utf-8"
        )
        alpha_before = alpha_path.read_bytes()
        before = hash_tree(store.root)
        code, payload, _, _ = self.undo(store)
        self.assertEqual(code, 4)
        self.assertEqual(payload["error"]["kind"], "STALE_BASE")
        self.assertEqual(alpha_path.read_bytes(), alpha_before)
        self.assertEqual(hash_tree(store.root), before)

    def test_undo_happy_path_restores_and_payload_includes_resolved(self):
        store = self.init_store()
        created = self.create_entity(store, "self", [_entry("weight", body="v1")])
        code, patched, _, err = self.patch(
            store,
            "self",
            {"entries": [_entry("weight", body="v2")]},
            base_sha=created["file_sha256"],
        )
        self.assertEqual(code, 0, err)
        entry_id = patched["undo_entry_id"]
        code, payload, _, err = self.undo(store)
        self.assertEqual(code, 0, err)
        self.assertEqual(payload["undo_state"], "applied")
        self.assertEqual(payload["undo_entry_id"], entry_id)
        resolved = payload["resolved"]
        self.assertEqual(len(resolved), 1)
        self.assertEqual(resolved[0]["entry_id"], entry_id)
        self.assertEqual(resolved[0]["from_state"], "committed")
        self.assertEqual(resolved[0]["op"], "patch")
        self.assertEqual(resolved[0]["files"][0]["relpath"], "entities/self.md")
        self.assertEqual(resolved[0]["files"][0]["action"], "restored")
        self.assertEqual(ed.read_entity_doc(store, "self").active[0].body, "v1")


# ---------- 2. AC5：崩溃安全 purge CLI ----------


class TestPurgeCli(EdWriteCliTestCase):
    def test_purge_after_merge_entity_erases_other_doc_preimage_secret_from_undo_ring(
        self,
    ):
        store = self.init_store()
        secret = b"MERGE-ENTITY-SECRET-8841"
        a = self.create_entity(
            store,
            "alpha",
            [_entry("weight", body="alpha 默认 " + secret.decode("ascii"))],
            title="Alpha 实体",
        )
        b = self.create_entity(
            store, "beta", [_entry("keep", body="beta 保留正文")], title="Beta 实体"
        )
        code, _merged, _, err = self.refactor(
            store,
            "merge-entity",
            "alpha",
            "--into",
            "beta",
            "--base-sha",
            a["file_sha256"],
            "--dst-base-sha",
            b["file_sha256"],
        )
        self.assertEqual(code, 0, err)
        # 合并 undo 条目的前像同时含 alpha（含 secret）与 beta
        self.assertNotEqual(self.undo_secret_hits(store, secret), [])
        self.purge_target(store, "beta")
        # 整个 `.ed/undo/`（base64 解码后）0 命中
        self.assertEqual(self.undo_secret_hits(store, secret), [])
        self.assertEqual(self.artifact_scan(store, [secret]), [])
        self.assert_no_partial_undo_entries(store, ["entities/beta.md"])
        code, payload, _, _ = self.undo(store)
        self.assertEqual(code, 5)
        self.assertEqual(payload["error"]["kind"], "NOT_FOUND")
        self.assertFalse(ed.entity_doc_path(store, "alpha").exists())
        self.assertFalse(ed.entity_doc_path(store, "beta").exists())
        self.assertEqual(self.artifact_scan(store, [secret]), [])

    def test_purge_after_move_key_erases_source_preimage_secret_from_undo_ring(self):
        store = self.init_store()
        secret = b"MOVE-KEY-SECRET-7732"
        a = self.create_entity(
            store,
            "alpha",
            [
                _entry("k", body="移动条目 " + secret.decode("ascii")),
                _entry("keep", body="alpha keep"),
            ],
        )
        b = self.create_entity(store, "beta", [_entry("n", body="beta note")])
        code, _moved, _, err = self.refactor(
            store,
            "move-key",
            "alpha",
            "k",
            "--to",
            "beta",
            "--base-sha",
            a["file_sha256"],
            "--dst-base-sha",
            b["file_sha256"],
        )
        self.assertEqual(code, 0, err)
        self.assertNotEqual(self.undo_secret_hits(store, secret), [])
        self.purge_target(store, "beta")
        self.assertEqual(self.undo_secret_hits(store, secret), [])
        self.assertEqual(self.artifact_scan(store, [secret]), [])
        self.assert_no_partial_undo_entries(store, ["entities/beta.md"])
        code, payload, _, _ = self.undo(store)
        self.assertEqual(code, 5)
        self.assertEqual(payload["error"]["kind"], "NOT_FOUND")
        self.assertFalse(ed.entity_doc_path(store, "beta").exists())
        self.assertNotIn(
            secret.decode("ascii"),
            ed.entity_doc_path(store, "alpha").read_text(encoding="utf-8"),
        )

    def test_purge_source_after_move_key_removes_whole_entry_no_half_undo(self):
        store = self.init_store()
        secret = b"MOVE-KEY-SOURCE-SECRET-6633"
        a = self.create_entity(
            store,
            "alpha",
            [
                _entry("k", body="移动条目 " + secret.decode("ascii")),
                _entry("keep", body="alpha keep"),
            ],
        )
        b = self.create_entity(store, "beta", [_entry("n", body="beta note")])
        code, _moved, _, err = self.refactor(
            store,
            "move-key",
            "alpha",
            "k",
            "--to",
            "beta",
            "--base-sha",
            a["file_sha256"],
            "--dst-base-sha",
            b["file_sha256"],
        )
        self.assertEqual(code, 0, err)
        beta_before = ed.entity_doc_path(store, "beta").read_bytes()
        self.assertNotEqual(self.undo_secret_hits(store, secret), [])
        self.purge_target(store, "alpha")
        self.assertEqual(self.undo_secret_hits(store, secret), [])
        self.assert_no_partial_undo_entries(store, ["entities/alpha.md"])
        # 整条目删除：undo 不会回滚另一份文档（beta 不进半撤销）
        code, payload, _, _ = self.undo(store)
        self.assertEqual(code, 5)
        self.assertEqual(payload["error"]["kind"], "NOT_FOUND")
        self.assertEqual(ed.entity_doc_path(store, "beta").read_bytes(), beta_before)
        self.assertFalse(ed.entity_doc_path(store, "alpha").exists())
        self.assertIn(
            secret.decode("ascii"),
            ed.entity_doc_path(store, "beta").read_text(encoding="utf-8"),
        )

    def test_purge_dry_run_plan_token_zero_writes(self):
        store = self.build_purge_store()
        before = hash_tree(store.root)
        code, plan, _, err = self.run_json(
            ["purge", "self", "--dry-run", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 0, err)
        self.assertTrue(plan["dry_run"])
        self.assertEqual(plan["status"], "OK")
        self.assertEqual(len(plan["plan_token"]), 64)
        self.assertEqual(plan["target"]["kind"], "entity")
        self.assertEqual(plan["target"]["doc_id"], "self")
        self.assertIn("entities/self.md", plan["affected_relpaths"])
        self.assertIn("self:weight", plan["scrub_observation_keys"])
        self.assertIn("self", plan["scrub_stat_lesson_ids"])
        self.assertEqual(plan["undo_slots_created"], 0)
        self.assertEqual(hash_tree(store.root), before)

        code2, plan2, _, err2 = self.run_json(
            ["purge", "self", "--dry-run", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code2, 0, err2)
        self.assertEqual(plan2["plan_token"], plan["plan_token"])
        self.assertEqual(hash_tree(store.root), before)

        code3, obs_plan, _, err3 = self.run_json(
            [
                "purge",
                "--observation",
                "unrelated",
                "--dry-run",
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(code3, 0, err3)
        self.assertEqual(obs_plan["target"]["observation"], "unrelated")
        self.assertEqual(obs_plan["scrub_observation_keys"], ["unrelated"])
        self.assertEqual(obs_plan["affected_relpaths"], [".ed/observations.json"])
        self.assertEqual(hash_tree(store.root), before)

        code4, key_plan, _, err4 = self.run_json(
            [
                "purge",
                "self",
                "--key",
                "weight",
                "--dry-run",
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(code4, 0, err4)
        self.assertEqual(key_plan["target"]["key"], "weight")
        self.assertEqual(hash_tree(store.root), before)

    def test_purge_execute_requires_yes_and_plan_token_zero_writes(self):
        store = self.build_purge_store()
        plan = self.run_json(
            ["purge", "self", "--dry-run", "--store-dir", str(store.root), "--json"]
        )[1]
        token = plan["plan_token"]
        before = hash_tree(store.root)
        for argv in (
            ["purge", "self", "--store-dir", str(store.root), "--json"],
            ["purge", "self", "--yes", "--store-dir", str(store.root), "--json"],
            [
                "purge",
                "self",
                "--plan-token",
                token,
                "--store-dir",
                str(store.root),
                "--json",
            ],
        ):
            code, out, _err = self.run_cli(argv)
            self.assertEqual(code, 2, argv)
            payload = json.loads(out)
            self.assertEqual(payload["error"]["kind"], "USAGE_ERROR")
            self.assertEqual(hash_tree(store.root), before)

        code, payload, _, _ = self.run_json(
            [
                "purge",
                "self",
                "--yes",
                "--plan-token",
                "0" * 64,
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(code, 4)
        self.assertEqual(payload["error"]["kind"], "STALE_BASE")
        self.assertEqual(hash_tree(store.root), before)

    def test_purge_blocked_by_pending_normal_undo_exit_7_zero_writes(self):
        store = self.build_purge_store()
        plan = self.run_json(
            ["purge", "self", "--dry-run", "--store-dir", str(store.root), "--json"]
        )[1]
        path = ed.entity_doc_path(store, "self")
        change = ed.EdFileChange(
            relpath="entities/self.md",
            kind="replace",
            expected_sha=ed.file_sha256(path),
            post_text=path.read_text(encoding="utf-8"),
        )
        ed.ed_undo_create_pending(store, "patch", [change])
        before = hash_tree(store.root)
        code, payload, _, _ = self.run_json(
            [
                "purge",
                "self",
                "--yes",
                "--plan-token",
                plan["plan_token"],
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(code, 7)
        self.assertEqual(payload["error"]["kind"], "INVALID_INPUT")
        self.assertIn("INTERRUPTED_OP", payload["error"]["message"])
        self.assertEqual(hash_tree(store.root), before)

    def test_purge_interrupted_op_beats_wrong_plan_token_exit_7_zero_writes(self):
        store = self.build_purge_store()
        path = ed.entity_doc_path(store, "self")
        change = ed.EdFileChange(
            relpath="entities/self.md",
            kind="replace",
            expected_sha=ed.file_sha256(path),
            post_text=path.read_text(encoding="utf-8"),
        )
        ed.ed_undo_create_pending(store, "patch", [change])
        before = hash_tree(store.root)
        code, payload, _, _ = self.run_json(
            [
                "purge",
                "self",
                "--yes",
                "--plan-token",
                "0" * 64,
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(code, 7)
        self.assertEqual(payload["error"]["kind"], "INVALID_INPUT")
        self.assertIn("INTERRUPTED_OP", payload["error"]["message"])
        self.assertEqual(hash_tree(store.root), before)

    def test_purge_execute_full_artifact_scan_no_new_undo(self):
        store = self.build_purge_store()
        map_path = self.bind_map(store, "purge-map")
        code, _, _, err = self.run_json(
            ["index", "--rebuild", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 0, err)
        self.assertIn("self", map_path.read_text(encoding="utf-8"))
        plan = self.run_json(
            ["purge", "self", "--dry-run", "--store-dir", str(store.root), "--json"]
        )[1]
        undo_before = {p.name for p in store.undo_dir.iterdir() if p.is_file()}
        code, result, _, err = self.run_json(
            [
                "purge",
                "self",
                "--yes",
                "--plan-token",
                plan["plan_token"],
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(code, 0, err)
        self.assertTrue(result["purged"])
        self.assertEqual(result["undo_slots_created"], 0)
        self.assertIsNone(result["undo_entry_id"])
        self.assertIsNone(result["undo_state"])
        self.assertFalse(ed.entity_doc_path(store, "self").exists())
        self.assertTrue(ed.entity_doc_path(store, "harmless").is_file())
        self.assertFalse((store.undo_dir / "purge-pending.json").exists())
        undo_after = {p.name for p in store.undo_dir.iterdir() if p.is_file()}
        self.assertTrue(undo_after <= undo_before)
        map_text = map_path.read_text(encoding="utf-8")
        self.assertNotIn("self", map_text)
        self.assertNotIn("体重管理", map_text)
        self.assertIn("harmless", map_text)
        self.assertEqual(self.artifact_scan(store, PURGE_NEEDLES), [])

        conn = sqlite3.connect(
            store.db_path.as_uri() + "?mode=ro&immutable=1", uri=True
        )
        try:
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM docs WHERE doc_id='self'"
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM triggers WHERE doc_id='self'"
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM ed_fts WHERE ref='self'"
                ).fetchone()[0],
                0,
            )
        finally:
            conn.close()
        self.assertEqual(
            {o["topic_key"] for o in ed.load_observations(store)}, {"unrelated"}
        )
        self.assertEqual(set(ed.load_stats(store)), {"unrelated"})

    def test_purge_crash_between_markdown_and_db_resume_converges(self):
        store = self.build_purge_store()
        plan = self.run_json(
            ["purge", "self", "--dry-run", "--store-dir", str(store.root), "--json"]
        )[1]
        proc = self.run_cli_subprocess(
            [
                "purge",
                "self",
                "--yes",
                "--plan-token",
                plan["plan_token"],
                "--store-dir",
                str(store.root),
                "--json",
            ],
            extra_env={ed.ED_PURGE_FAULT_ENV: "markdown_updated"},
        )
        self.assertEqual(proc.returncode, ed.ED_PURGE_FAULT_EXIT_CODE, proc.stderr)
        self.assertFalse(ed.entity_doc_path(store, "self").exists())
        self.assertTrue((store.undo_dir / "purge-pending.json").is_file())
        conn = sqlite3.connect(
            store.db_path.as_uri() + "?mode=ro&immutable=1", uri=True
        )
        try:
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM docs WHERE doc_id='self'"
                ).fetchone()[0],
                1,
            )
        finally:
            conn.close()
        self.assertIn("self", {o["topic_key"] for o in ed.load_observations(store)})

        code, resumed, _, err = self.run_json(
            ["purge", "--resume", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 0, err)
        self.assertTrue(resumed["resumed"])
        self.assertTrue(resumed["clean"])
        self.assertFalse((store.undo_dir / "purge-pending.json").exists())
        self.assertEqual(self.artifact_scan(store, PURGE_NEEDLES), [])

        code, again, _, err = self.run_json(
            ["purge", "--resume", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 0, err)
        self.assertFalse(again["resumed"])
        self.assertTrue(again["clean"])

    def test_purge_crash_resume_via_doctor_resume_purge(self):
        store = self.build_purge_store("purge-store-doctor")
        plan = self.run_json(
            ["purge", "self", "--dry-run", "--store-dir", str(store.root), "--json"]
        )[1]
        proc = self.run_cli_subprocess(
            [
                "purge",
                "self",
                "--yes",
                "--plan-token",
                plan["plan_token"],
                "--store-dir",
                str(store.root),
                "--json",
            ],
            extra_env={ed.ED_PURGE_FAULT_ENV: "markdown_updated"},
        )
        self.assertEqual(proc.returncode, ed.ED_PURGE_FAULT_EXIT_CODE, proc.stderr)
        self.assertTrue((store.undo_dir / "purge-pending.json").is_file())

        code, payload, _, err = self.run_json(
            ["doctor", "--resume-purge", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 0, err)
        self.assertTrue(payload["resume_purge"]["resumed"])
        self.assertTrue(payload["clean"])
        self.assertFalse((store.undo_dir / "purge-pending.json").exists())
        self.assertEqual(self.artifact_scan(store, PURGE_NEEDLES), [])

    def test_purge_key_level_and_observation_only_cli(self):
        store = self.build_purge_store()
        code, plan, _, err = self.run_json(
            [
                "purge",
                "self",
                "--key",
                "weight",
                "--dry-run",
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(code, 0, err)
        code, result, _, err = self.run_json(
            [
                "purge",
                "self",
                "--key",
                "weight",
                "--yes",
                "--plan-token",
                plan["plan_token"],
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(code, 0, err)
        self.assertTrue(result["purged"])
        self.assertTrue(ed.entity_doc_path(store, "self").is_file())
        self.assertEqual(
            result["file_sha256"], self.sha(store, "entities/self.md")
        )
        doc = ed.read_entity_doc(store, "self")
        keys = {e.key for e in doc.active} | {h.key for h in doc.history}
        self.assertNotIn("weight", keys)
        self.assertIn("secret", keys)

        code, obs_plan, _, err = self.run_json(
            [
                "purge",
                "--observation",
                "unrelated",
                "--dry-run",
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(code, 0, err)
        markdown_before = self.markdown_snapshot(store)
        code, obs_result, _, err = self.run_json(
            [
                "purge",
                "--observation",
                "unrelated",
                "--yes",
                "--plan-token",
                obs_plan["plan_token"],
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(code, 0, err)
        self.assertTrue(obs_result["purged"])
        self.assertEqual(self.markdown_snapshot(store), markdown_before)
        self.assertNotIn(
            "unrelated", {o["topic_key"] for o in ed.load_observations(store)}
        )


# ---------- 3. AC6：signal / 时效 / 复审到期 ----------


class TestSignalAndFreshnessCli(EdWriteCliTestCase):
    def test_signal_observe_three_distinct_sessions_ready_and_zero_markdown_writes(self):
        store = self.init_store()
        self.create_entity(store, "self", [_entry("weight", body="v1")], title="体重管理")
        ed.save_observations(
            store,
            [
                {
                    "topic_key": "old-topic",
                    "label": "过期",
                    "sessions": ["s0"],
                    "first_seen": "2020-01-01",
                    "last_seen": "2020-01-01",
                    "expires_at": "2020-03-01",
                }
            ],
        )
        md_before = self.markdown_snapshot(store)
        undo_before = self.undo_dir_snapshot(store)
        sha_before = self.sha(store, "entities/self.md")

        expected = [False, False, True]
        payload = None
        expired_removed = []
        for idx, session in enumerate(("s1", "s2", "s3")):
            code, payload, _, err = self.run_json(
                [
                    "signal",
                    "--observe",
                    "trip-plan",
                    "--label",
                    "旅行",
                    "--session-id",
                    session,
                    "--store-dir",
                    str(store.root),
                    "--json",
                ]
            )
            self.assertEqual(code, 0, err)
            self.assertEqual(payload["ready_to_promote"], expected[idx])
            self.assertEqual(payload["session_count"], idx + 1)
            self.assertTrue(payload["markdown_sha256_unchanged"])
            self.assertEqual(payload["undo_slots_created"], 0)
            expired_removed.append(payload["expired_removed"])
        self.assertEqual(expired_removed, [1, 0, 0])

        code, dup, _, err = self.run_json(
            [
                "signal",
                "--observe",
                "trip-plan",
                "--label",
                "旅行",
                "--session-id",
                "s1",
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(dup["session_count"], 3)
        self.assertTrue(dup["ready_to_promote"])

        obs = {o["topic_key"]: o for o in ed.load_observations(store)}
        self.assertEqual(set(obs), {"trip-plan"})
        self.assertEqual(obs["trip-plan"]["sessions"], ["s1", "s2", "s3"])
        self.assertEqual(obs["trip-plan"]["first_seen"], ed.ed_today())
        self.assertEqual(
            obs["trip-plan"]["expires_at"],
            ed.observation_expires_at(ed.ed_today()),
        )
        self.assertEqual(self.markdown_snapshot(store), md_before)
        self.assertEqual(self.undo_dir_snapshot(store), undo_before)
        self.assertEqual(self.sha(store, "entities/self.md"), sha_before)

    def test_signal_helpful_harmful_stats_only_zero_markdown_writes(self):
        store = self.init_store()
        code, _created, _, err = self.upsert(
            store,
            "deploy-check",
            {
                "title": "发布前检查",
                "domain": "engineering",
                "freshness": "evergreen",
                "applies_when": "发布时",
                "lesson": "先跑测试",
            },
            kind="lesson",
        )
        self.assertEqual(code, 0, err)
        md_before = self.markdown_snapshot(store)
        undo_before = self.undo_dir_snapshot(store)
        obs_before = store.observations_path.read_bytes()

        code, payload, _, err = self.run_json(
            [
                "signal",
                "--helpful",
                "deploy-check",
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(payload["mode"], "helpful")
        self.assertEqual(payload["stats_entry"]["helpful"], 1)
        self.assertEqual(payload["stats_entry"]["harmful"], 0)
        self.assertTrue(payload["stats_entry"]["last_feedback_at"])

        code, payload2, _, err = self.run_json(
            [
                "signal",
                "--harmful",
                "deploy-check",
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(payload2["stats_entry"]["helpful"], 1)
        self.assertEqual(payload2["stats_entry"]["harmful"], 1)
        stats = ed.load_stats(store)
        self.assertEqual(stats["deploy-check"]["helpful"], 1)
        self.assertEqual(stats["deploy-check"]["harmful"], 1)
        self.assertEqual(self.markdown_snapshot(store), md_before)
        self.assertEqual(self.undo_dir_snapshot(store), undo_before)
        self.assertEqual(store.observations_path.read_bytes(), obs_before)

    def test_index_rebuild_preserves_sidecars(self):
        store = self.init_store()
        self.create_entity(store, "self", [_entry("weight", body="v1")])
        today = ed.ed_today()
        ed.save_observations(
            store,
            [
                {
                    "topic_key": "t1",
                    "label": "L",
                    "sessions": ["s1"],
                    "first_seen": today,
                    "last_seen": today,
                    "expires_at": ed.observation_expires_at(today),
                }
            ],
        )
        ed.save_stats(
            store,
            {
                "self": {
                    "helpful": 3,
                    "harmful": 1,
                    "last_feedback_at": ed.ed_now_iso(),
                }
            },
        )
        obs_bytes = store.observations_path.read_bytes()
        stats_bytes = store.stats_path.read_bytes()
        code, payload, _, err = self.run_json(
            ["index", "--rebuild", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(store.observations_path.read_bytes(), obs_bytes)
        self.assertEqual(store.stats_path.read_bytes(), stats_bytes)

    def test_valid_until_never_in_map_and_expired_hidden_without_writes(self):
        store = self.init_store()
        self.create_entity(
            store,
            "future-ent",
            [_entry("k", body="未来有效 FUTUREENTTOKEN", valid_until="2099-01-01")],
            title="未来实体",
        )
        self.create_entity(
            store,
            "past-ent",
            [_entry("k", body="过期正文 PASTENTTOKEN", valid_until="2020-01-01")],
            title="过期实体",
        )
        self.upsert(
            store,
            "future-lesson",
            {
                "title": "未来课程 FUTURELESSONTOKEN",
                "domain": "life",
                "freshness": "evergreen",
                "valid_until": "2099-01-01",
                "applies_when": "w",
                "lesson": "l",
            },
            kind="lesson",
        )
        self.upsert(
            store,
            "past-lesson",
            {
                "title": "过期课程 PASTLESSONTOKEN",
                "domain": "life",
                "freshness": "evergreen",
                "valid_until": "2020-01-01",
                "applies_when": "w",
                "lesson": "l",
            },
            kind="lesson",
        )
        map_path = self.bind_map(store, "valid-map")
        code, _, _, err = self.run_json(
            ["index", "--rebuild", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 0, err)
        map_text = map_path.read_text(encoding="utf-8")
        for excluded in ("future-ent", "past-ent", "future-lesson", "past-lesson"):
            self.assertNotIn(excluded, map_text, excluded)

        md_before = self.markdown_snapshot(store)
        undo_before = self.undo_dir_snapshot(store)
        code, fut, _, _ = self.run_json(
            ["search", "FUTUREENTTOKEN", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 0)
        self.assertEqual([h["id"] for h in fut["hits"]], ["future-ent"])
        code, past, _, _ = self.run_json(
            ["search", "PASTENTTOKEN", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(past["hits"], [])
        code, fut_l, _, _ = self.run_json(
            ["search", "FUTURELESSONTOKEN", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 0)
        self.assertEqual([h["id"] for h in fut_l["hits"]], ["future-lesson"])
        code, past_l, _, _ = self.run_json(
            ["search", "PASTLESSONTOKEN", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(past_l["hits"], [])

        hit = self.run_hook(
            store, {"prompt": "FUTURELESSONTOKEN", "cwd": str(self.workspace_dir)}
        )
        self.assertEqual(hit.returncode, 0)
        self.assertIn(b"future-lesson", hit.stdout)
        miss = self.run_hook(
            store, {"prompt": "PASTLESSONTOKEN", "cwd": str(self.workspace_dir)}
        )
        self.assertEqual(miss.returncode, 0)
        self.assertEqual(miss.stdout, b"")
        self.assertEqual(self.markdown_snapshot(store), md_before)
        self.assertEqual(self.undo_dir_snapshot(store), undo_before)

    def test_overdue_engineering_lesson_hook_drops_show_search_doctor_flag(self):
        store = self.init_store()
        code, _created, _, err = self.upsert(
            store,
            "eng-old",
            {
                "title": "过时工程课 OVERDUEENGTOKEN",
                "domain": "engineering",
                "freshness": "review_after:30d",
                "updated_at": "2020-01-01",
                "applies_when": "旧场景",
                "lesson": "过时工程建议 OVERDUEENGBODY",
            },
            kind="lesson",
        )
        self.assertEqual(code, 0, err)
        map_path = self.bind_map(store, "overdue-map")
        code, _, _, err = self.run_json(
            ["index", "--rebuild", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 0, err)
        self.assertNotIn("eng-old", map_path.read_text(encoding="utf-8"))

        hit = self.run_hook(
            store, {"prompt": "OVERDUEENGTOKEN", "cwd": str(self.workspace_dir)}
        )
        self.assertEqual(hit.returncode, 0)
        self.assertEqual(hit.stdout, b"")

        code, shown, _, err = self.show(store, "eng-old")
        self.assertEqual(code, 0, err)
        self.assertTrue(shown["review_due"])
        code, searched, _, err = self.run_json(
            ["search", "OVERDUEENGTOKEN", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 0, err)
        self.assertEqual([h["id"] for h in searched["hits"]], ["eng-old"])
        self.assertTrue(searched["hits"][0]["review_due"])
        code, doctor, _, err = self.run_json(
            ["doctor", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 0, err)
        self.assertTrue(
            any(item["doc_id"] == "eng-old" for item in doctor["review_due"])
        )


# ---------- 4. 提示 1 具名测试：写路径漂移追赶先于绑定 2B 地图刷新 ----------


class TestDriftCatchupBeforeMapRefresh(EdWriteCliTestCase):
    def test_write_path_drift_catchup_before_map_refresh(self):
        store = self.init_store()
        self.create_entity(store, "alpha", [_entry("k", body="alpha 正文")], title="Alpha")
        self.create_entity(store, "beta", [_entry("k", body="beta 正文")], title="Beta")
        map_path = self.bind_map(store, "hint1-write")
        code, _, _, err = self.run_json(
            ["index", "--rebuild", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 0, err)
        self.assertIn("alpha", map_path.read_text(encoding="utf-8"))
        self.assertIn("beta", map_path.read_text(encoding="utf-8"))

        # (1) 外部手改文档 A 为 sensitivity: private（绕过引擎）
        doc = ed.read_entity_doc(store, "alpha")
        doc.sensitivity = "private"
        ed.entity_doc_path(store, "alpha").write_text(
            ed.render_entity_text(doc), encoding="utf-8"
        )
        self.assertTrue(ed.ed_detect_doc_drift(store))

        # (2) 不运行任何读命令，直接对文档 B 执行写命令；记录写路径调用接缝
        calls = []
        original_prepare = ed.ed_prepare_read

        def spy(store_arg, **kwargs):
            calls.append(dict(kwargs))
            return original_prepare(store_arg, **kwargs)

        ed.ed_prepare_read = spy
        try:
            code, payload, _, err = self.patch(
                store,
                "beta",
                {"entries": [_entry("k", body="beta 正文 v2")]},
                base_sha=self.sha(store, "entities/beta.md"),
            )
        finally:
            ed.ed_prepare_read = original_prepare
        self.assertEqual(code, 0, err)
        self.assertTrue(payload["map_refreshed"])
        # 写路径先经统一入口的 lock_already_held 变体追赶漂移，再刷新地图
        self.assertTrue(calls)
        self.assertTrue(calls[0].get("lock_already_held"))
        self.assertEqual(calls[0].get("map_reason"), "post_write")

        # (3) 绑定 2B 地图不再收录 A
        map_text = map_path.read_text(encoding="utf-8")
        self.assertNotIn("alpha", map_text)
        self.assertIn("beta", map_text)
        self.assertEqual(ed.ed_detect_doc_drift(store), [])
        conn = sqlite3.connect(
            store.db_path.as_uri() + "?mode=ro&immutable=1", uri=True
        )
        try:
            self.assertEqual(
                conn.execute(
                    "SELECT sensitivity FROM docs WHERE kind='entity' AND doc_id='alpha'"
                ).fetchone()[0],
                "private",
            )
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM triggers WHERE doc_id='alpha'"
                ).fetchone()[0],
                0,
            )
        finally:
            conn.close()

    def test_write_path_drift_catchup_retired_lesson_before_map_refresh(self):
        store = self.init_store()
        self.upsert(
            store,
            "gamma",
            {
                "title": "Gamma 课程",
                "domain": "life",
                "freshness": "evergreen",
                "applies_when": "w",
                "lesson": "l",
            },
            kind="lesson",
        )
        self.create_entity(store, "beta", [_entry("k", body="beta")], title="Beta")
        map_path = self.bind_map(store, "hint1-retired")
        code, _, _, err = self.run_json(
            ["index", "--rebuild", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 0, err)
        self.assertIn("gamma", map_path.read_text(encoding="utf-8"))

        doc = ed.read_lesson_doc(store, "gamma")
        doc.status = "retired"
        ed.lesson_doc_path(store, "gamma").write_text(
            ed.render_lesson_text(doc), encoding="utf-8"
        )
        self.assertTrue(ed.ed_detect_doc_drift(store))

        code, payload, _, err = self.patch(
            store,
            "beta",
            {"entries": [_entry("k", body="beta v2")]},
            base_sha=self.sha(store, "entities/beta.md"),
        )
        self.assertEqual(code, 0, err)
        map_text = map_path.read_text(encoding="utf-8")
        self.assertNotIn("gamma", map_text)
        self.assertIn("beta", map_text)
        self.assertEqual(ed.ed_detect_doc_drift(store), [])

    def test_index_drift_catchup_before_map_refresh(self):
        store = self.init_store()
        self.create_entity(store, "alpha", [_entry("k", body="alpha")], title="Alpha")
        self.create_entity(store, "beta", [_entry("k", body="beta")], title="Beta")
        map_path = self.bind_map(store, "hint1-index")
        code, _, _, err = self.run_json(
            ["index", "--rebuild", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 0, err)
        self.assertIn("alpha", map_path.read_text(encoding="utf-8"))

        doc = ed.read_entity_doc(store, "alpha")
        doc.sensitivity = "private"
        ed.entity_doc_path(store, "alpha").write_text(
            ed.render_entity_text(doc), encoding="utf-8"
        )
        self.assertTrue(ed.ed_detect_doc_drift(store))

        code, payload, _, err = self.run_json(
            ["index", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 0, err)
        self.assertTrue(payload["map_refreshed"])
        map_text = map_path.read_text(encoding="utf-8")
        self.assertNotIn("alpha", map_text)
        self.assertIn("beta", map_text)
        self.assertEqual(ed.ed_detect_doc_drift(store), [])

    def test_purge_step6_drift_catchup_before_map_refresh(self):
        store = self.init_store()
        self.create_entity(store, "alpha", [_entry("k", body="alpha")], title="Alpha")
        self.create_entity(store, "beta", [_entry("k", body="beta")], title="Beta")
        self.upsert(
            store,
            "gamma",
            {
                "title": "Gamma 课程",
                "domain": "life",
                "freshness": "evergreen",
                "applies_when": "w",
                "lesson": "l",
            },
            kind="lesson",
        )
        map_path = self.bind_map(store, "hint1-purge")
        code, _, _, err = self.run_json(
            ["index", "--rebuild", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 0, err)
        initial = map_path.read_text(encoding="utf-8")
        for doc_id in ("alpha", "beta", "gamma"):
            self.assertIn(doc_id, initial)

        doc = ed.read_entity_doc(store, "alpha")
        doc.sensitivity = "private"
        ed.entity_doc_path(store, "alpha").write_text(
            ed.render_entity_text(doc), encoding="utf-8"
        )
        self.assertTrue(ed.ed_detect_doc_drift(store))

        code, plan, _, err = self.run_json(
            ["purge", "gamma", "--dry-run", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 0, err)
        code, result, _, err = self.run_json(
            [
                "purge",
                "gamma",
                "--yes",
                "--plan-token",
                plan["plan_token"],
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(code, 0, err)
        self.assertTrue(result["purged"])
        map_text = map_path.read_text(encoding="utf-8")
        self.assertNotIn("alpha", map_text)
        self.assertNotIn("gamma", map_text)
        self.assertIn("beta", map_text)
        self.assertEqual(ed.ed_detect_doc_drift(store), [])


# ---------- 5. 守卫/退出码保真表与 F1 链 ----------


class TestGuardFidelityAndF1Chain(EdWriteCliTestCase):
    def test_interrupted_op_beats_stale_base_through_cli(self):
        store = self.init_store()
        self.create_entity(store, "self", [_entry("weight", body="v1")])
        path = ed.entity_doc_path(store, "self")
        change = ed.EdFileChange(
            relpath="entities/self.md",
            kind="replace",
            expected_sha=ed.file_sha256(path),
            post_text=path.read_text(encoding="utf-8"),
        )
        ed.ed_undo_create_pending(store, "patch", [change])
        before = hash_tree(store.root)
        code, payload, _, _ = self.patch(
            store,
            "self",
            {"entries": [_entry("weight", body="v2")]},
            base_sha="0" * 64,
        )
        self.assertEqual(code, 7)
        self.assertEqual(payload["error"]["kind"], "INVALID_INPUT")
        self.assertIn("INTERRUPTED_OP", payload["error"]["message"])
        self.assertEqual(hash_tree(store.root), before)

        code, _discarded, _, err = self.run_json(
            [
                "undo",
                "--discard-pending",
                "--yes",
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(code, 0, err)
        before2 = hash_tree(store.root)
        code, payload, _, _ = self.patch(
            store,
            "self",
            {"entries": [_entry("weight", body="v2")]},
            base_sha="0" * 64,
        )
        self.assertEqual(code, 4)
        self.assertEqual(payload["error"]["kind"], "STALE_BASE")
        self.assertEqual(hash_tree(store.root), before2)

    def test_undo_too_large_two_large_docs_then_third_huge_write_exit_7(self):
        store = self.init_store()
        two_mb = "big" + " " * (2 * 1024 * 1024)
        four_mb = "huge" + " " * (4 * 1024 * 1024)
        # 两个大文档：各自的替换前像约 2MB → base64 约 2.7MB < 5MB，写入被接受
        for doc_id, body in (("big-one", two_mb), ("big-two", two_mb)):
            code, created, _, err = self.upsert(
                store,
                doc_id,
                {"title": doc_id, "entries": [_entry("k", body=body)]},
                kind="entity",
            )
            self.assertEqual(code, 0, err)
            code, patched, _, err = self.patch(
                store,
                doc_id,
                {"entries": [_entry("k", body=body + " v2")]},
                base_sha=created["file_sha256"],
            )
            self.assertEqual(code, 0, err)
            self.assertEqual(patched["undo_state"], "committed")

        code, created3, _, err = self.upsert(
            store,
            "big-three",
            {"title": "big-three", "entries": [_entry("k", body=four_mb)]},
            kind="entity",
        )
        self.assertEqual(code, 0, err)
        before = hash_tree(store.root)
        code, payload, _, _ = self.patch(
            store,
            "big-three",
            {"entries": [_entry("k", body="small update")]},
            base_sha=created3["file_sha256"],
        )
        self.assertEqual(code, 7)
        self.assertEqual(payload["error"]["kind"], "INVALID_INPUT")
        self.assertIn("UNDO_TOO_LARGE", payload["error"]["message"])
        self.assertEqual(hash_tree(store.root), before)
        self.assertEqual(ed.ed_undo_pending_entry_paths(store), [])

    def test_f1_chain_keys_patch_reports_new_sha_then_old_sha_goes_stale(self):
        store = self.init_store()
        created = self.create_entity(store, "self", [_entry("weight", body="v1")])
        code, keys, _, err = self.keys(store, "self")
        self.assertEqual(code, 0, err)
        sha0 = keys["file_sha256"]
        self.assertEqual(sha0, created["file_sha256"])

        code, patched, _, err = self.patch(
            store,
            "self",
            {"entries": [_entry("weight", body="v2")]},
            base_sha=sha0,
        )
        self.assertEqual(code, 0, err)
        sha1 = patched["file_sha256"]
        self.assertNotEqual(sha1, sha0)
        self.assertEqual(sha1, self.sha(store, "entities/self.md"))
        self.assertEqual(patched["undo_state"], "committed")
        self.assertEqual(patched["undo_slots_created"], 1)

        after_first = hash_tree(store.root)
        code, payload, _, _ = self.patch(
            store,
            "self",
            {"entries": [_entry("weight", body="v3")]},
            base_sha=sha0,
        )
        self.assertEqual(code, 4)
        self.assertEqual(payload["error"]["kind"], "STALE_BASE")
        self.assertEqual(hash_tree(store.root), after_first)

        # 人类模式同样打印新 file_sha256 与 undo 状态
        code_h, out_h, err_h = self.run_cli(
            [
                "patch",
                "self",
                "--from-file",
                self.payload_file({"entries": [_entry("weight", body="v3")]}),
                "--base-sha",
                sha1,
                "--store-dir",
                str(store.root),
            ]
        )
        self.assertEqual(code_h, 0, err_h)
        new_sha = self.sha(store, "entities/self.md")
        self.assertNotEqual(new_sha, sha1)
        self.assertIn(f"file_sha256: {new_sha}", out_h)
        self.assertIn("undo 状态: committed", out_h)

    def test_write_commands_uninitialized_store_exit_3(self):
        missing = str(self.tmp_root / "missing-store")
        cases = [
            [
                "upsert",
                "self",
                "--kind",
                "entity",
                "--from-file",
                self.payload_file({"title": "x"}),
            ],
            [
                "patch",
                "self",
                "--from-file",
                self.payload_file({}),
                "--base-sha",
                "0" * 64,
            ],
            ["signal", "--helpful", "lesson-x"],
            [
                "refactor",
                "split-key",
                "self",
                "k",
                "--into",
                "[]",
                "--base-sha",
                "0" * 64,
            ],
            ["refactor", "merge-keys", "self", "a", "b", "--base-sha", "0" * 64],
            [
                "refactor",
                "move-key",
                "a",
                "k",
                "--to",
                "b",
                "--base-sha",
                "0" * 64,
                "--dst-base-sha",
                "0" * 64,
            ],
            [
                "refactor",
                "merge-entity",
                "a",
                "--into",
                "b",
                "--base-sha",
                "0" * 64,
                "--dst-base-sha",
                "0" * 64,
            ],
            ["retire", "self", "--base-sha", "0" * 64],
            ["purge", "self", "--dry-run"],
            ["undo"],
        ]
        for argv in cases:
            code, payload, _, _ = self.run_json(
                [*argv, "--store-dir", missing, "--json"]
            )
            self.assertEqual(code, 3, argv)
            self.assertEqual(payload["error"]["kind"], "UNINITIALIZED_STORE", argv)
        self.assertFalse((self.tmp_root / "missing-store").exists())


# ---------- 6. --no-map-sync 与 --store-dir ----------


class TestNoMapSyncAndStoreDir(EdWriteCliTestCase):
    def test_guarded_write_commands_honor_no_map_sync_and_store_dir(self):
        store = self.init_store()
        self.create_entity(store, "alpha", [_entry("a", body="alpha v1")], title="Alpha")
        self.create_entity(store, "beta", [_entry("k", body="beta v1")], title="Beta")
        self.upsert(
            store,
            "gamma",
            {
                "title": "Gamma",
                "domain": "life",
                "freshness": "evergreen",
                "applies_when": "w",
                "lesson": "l",
            },
            kind="lesson",
        )
        map_path = self.bind_map(store, "nomap-guarded")
        code, _, _, err = self.run_json(
            ["index", "--rebuild", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 0, err)
        baseline = map_path.read_bytes()

        def check_unchanged():
            self.assertEqual(map_path.read_bytes(), baseline)

        # 1) upsert 新建：全局位置 --store-dir / --no-map-sync
        payload_path = self.payload_file(
            {
                "title": "New",
                "entries": [_entry("k", body="v1"), _entry("m", body="m1")],
            }
        )
        code, payload, _, err = self.run_json(
            [
                "--store-dir",
                str(store.root),
                "--no-map-sync",
                "upsert",
                "newdoc",
                "--kind",
                "entity",
                "--from-file",
                payload_path,
                "--json",
            ]
        )
        self.assertEqual(code, 0, err)
        self.assertFalse(payload["map_refreshed"])
        check_unchanged()

        # 2) upsert 现有（加条目）
        code, payload, _, err = self.upsert(
            store,
            "newdoc",
            {"entries": [_entry("n", body="n1")]},
            base_sha=self.sha(store, "entities/newdoc.md"),
            extra_args=("--no-map-sync",),
        )
        self.assertEqual(code, 0, err)
        self.assertFalse(payload["map_refreshed"])
        check_unchanged()

        # 3) patch
        code, payload, _, err = self.patch(
            store,
            "newdoc",
            {"entries": [_entry("k", body="v2")]},
            base_sha=self.sha(store, "entities/newdoc.md"),
            extra_args=("--no-map-sync",),
        )
        self.assertEqual(code, 0, err)
        self.assertFalse(payload["map_refreshed"])
        check_unchanged()

        # 4) split-key
        into = json.dumps(
            [{"when": "x", "body": "sx"}, {"when": "y", "body": "sy"}],
            ensure_ascii=False,
        )
        code, payload, _, err = self.refactor(
            store,
            "split-key",
            "newdoc",
            "k",
            "--into",
            into,
            "--base-sha",
            self.sha(store, "entities/newdoc.md"),
            extra_args=("--no-map-sync",),
        )
        self.assertEqual(code, 0, err)
        self.assertFalse(payload["map_refreshed"])
        check_unchanged()

        # 5) merge-keys
        code, payload, _, err = self.refactor(
            store,
            "merge-keys",
            "newdoc",
            "k",
            "m",
            "--base-sha",
            self.sha(store, "entities/newdoc.md"),
            extra_args=("--no-map-sync",),
        )
        self.assertEqual(code, 0, err)
        self.assertFalse(payload["map_refreshed"])
        check_unchanged()

        # 6) move-key
        code, payload, _, err = self.refactor(
            store,
            "move-key",
            "newdoc",
            "k",
            "--to",
            "alpha",
            "--base-sha",
            self.sha(store, "entities/newdoc.md"),
            "--dst-base-sha",
            self.sha(store, "entities/alpha.md"),
            extra_args=("--no-map-sync",),
        )
        self.assertEqual(code, 0, err)
        self.assertFalse(payload["map_refreshed"])
        check_unchanged()

        # 7) merge-entity
        code, payload, _, err = self.refactor(
            store,
            "merge-entity",
            "newdoc",
            "--into",
            "beta",
            "--base-sha",
            self.sha(store, "entities/newdoc.md"),
            "--dst-base-sha",
            self.sha(store, "entities/beta.md"),
            extra_args=("--no-map-sync",),
        )
        self.assertEqual(code, 0, err)
        self.assertFalse(payload["map_refreshed"])
        check_unchanged()
        self.assertFalse(ed.entity_doc_path(store, "newdoc").exists())

        # 8) retire entity + lesson
        code, payload, _, err = self.retire(
            store,
            "alpha",
            base_sha=self.sha(store, "entities/alpha.md"),
            extra_args=("--no-map-sync",),
        )
        self.assertEqual(code, 0, err)
        self.assertFalse(payload["map_refreshed"])
        check_unchanged()
        code, payload, _, err = self.retire(
            store,
            "gamma",
            base_sha=self.sha(store, "lessons/gamma.md"),
            extra_args=("--no-map-sync",),
        )
        self.assertEqual(code, 0, err)
        self.assertFalse(payload["map_refreshed"])
        check_unchanged()

        # 9) undo ×2（还原 gamma 与 alpha）
        for _ in range(2):
            code, payload, _, err = self.undo(store, "--no-map-sync")
            self.assertEqual(code, 0, err)
            self.assertFalse(payload["map_refreshed"])
            check_unchanged()
        self.assertEqual(ed.read_entity_doc(store, "alpha").status, "active")
        self.assertEqual(ed.read_lesson_doc(store, "gamma").status, "active")
        self.assertFalse((self.home_dir / ".experiencedock").exists())

    def test_purge_signal_and_discard_pending_honor_no_map_sync_and_store_dir(self):
        store = self.init_store()
        self.create_entity(store, "self", [_entry("weight", body="purge me PURGEBODY")], title="体重管理")
        self.upsert(
            store,
            "gamma",
            {
                "title": "Gamma",
                "domain": "life",
                "freshness": "evergreen",
                "applies_when": "w",
                "lesson": "l",
            },
            kind="lesson",
        )
        map_path = self.bind_map(store, "nomap-misc")
        code, _, _, err = self.run_json(
            ["index", "--rebuild", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 0, err)
        baseline = map_path.read_bytes()

        code, payload, _, err = self.run_json(
            [
                "signal",
                "--observe",
                "topic-1",
                "--label",
                "L",
                "--session-id",
                "s1",
                "--store-dir",
                str(store.root),
                "--no-map-sync",
                "--json",
            ]
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(map_path.read_bytes(), baseline)
        code, payload, _, err = self.run_json(
            [
                "signal",
                "--helpful",
                "gamma",
                "--store-dir",
                str(store.root),
                "--no-map-sync",
                "--json",
            ]
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(map_path.read_bytes(), baseline)

        code, plan, _, err = self.run_json(
            [
                "purge",
                "gamma",
                "--dry-run",
                "--store-dir",
                str(store.root),
                "--no-map-sync",
                "--json",
            ]
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(map_path.read_bytes(), baseline)
        code, payload, _, err = self.run_json(
            [
                "purge",
                "gamma",
                "--yes",
                "--plan-token",
                plan["plan_token"],
                "--store-dir",
                str(store.root),
                "--no-map-sync",
                "--json",
            ]
        )
        self.assertEqual(code, 0, err)
        self.assertFalse(payload["map_refreshed"])
        self.assertEqual(map_path.read_bytes(), baseline)
        self.assertFalse(ed.lesson_doc_path(store, "gamma").exists())

        code, payload, _, err = self.run_json(
            [
                "purge",
                "--resume",
                "--store-dir",
                str(store.root),
                "--no-map-sync",
                "--json",
            ]
        )
        self.assertEqual(code, 0, err)
        self.assertFalse(payload["resumed"])
        self.assertEqual(map_path.read_bytes(), baseline)

        path = ed.entity_doc_path(store, "self")
        change = ed.EdFileChange(
            relpath="entities/self.md",
            kind="replace",
            expected_sha=ed.file_sha256(path),
            post_text=path.read_text(encoding="utf-8"),
        )
        ed.ed_undo_create_pending(store, "patch", [change])
        code, payload, _, err = self.run_json(
            [
                "undo",
                "--discard-pending",
                "--yes",
                "--store-dir",
                str(store.root),
                "--no-map-sync",
                "--json",
            ]
        )
        self.assertEqual(code, 0, err)
        self.assertTrue(payload["discarded"])
        self.assertEqual(map_path.read_bytes(), baseline)
        self.assertFalse((self.home_dir / ".experiencedock").exists())


if __name__ == "__main__":
    unittest.main()

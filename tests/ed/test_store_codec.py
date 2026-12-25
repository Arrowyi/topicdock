"""ExperienceDock L1–L2 测试：store 寻址/初始化/侧车与无损 2 空格缩进 Markdown 编解码。

每个测试隔离 HOME / cwd / EXPERIENCEDOCK_DIR 到临时目录，收尾恢复并断言
真实 HOME 顶层条目无变更、真实 HOME 未新建 .experiencedock。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

import experiencedock as ed

_REAL_HOME = Path.home()


def hash_tree(root: Path) -> str:
    """目录字节指纹：相对路径 + 文件内容 SHA-256（含目录条目，空目录亦敏感）。"""
    root = Path(root)
    digest = hashlib.sha256()
    if not root.exists():
        return "MISSING"
    for path in sorted(root.rglob("*"), key=lambda p: p.relative_to(root).as_posix()):
        rel = path.relative_to(root).as_posix()
        if path.is_dir():
            digest.update(b"D:" + rel.encode("utf-8") + b"\n")
        else:
            content = path.read_bytes()
            digest.update(
                b"F:" + rel.encode("utf-8") + b":" + hashlib.sha256(content).hexdigest().encode() + b"\n"
            )
    return digest.hexdigest()


def path_state(path: Path) -> str:
    """路径状态指纹：缺失 / 文件内容哈希 / 目录递归内容哈希。"""
    path = Path(path)
    if not path.exists():
        return "MISSING"
    if path.is_file():
        return "FILE:" + hashlib.sha256(path.read_bytes()).hexdigest()
    return "DIR:" + hash_tree(path)


def take_real_home_snapshot(home: Path) -> dict:
    """快照 HOME 顶层条目 + `.experiencedock` 存在性与递归内容指纹。"""
    home = Path(home)
    store_path = home / ".experiencedock"
    return {
        "entries": sorted(os.listdir(home)),
        "store_exists": store_path.exists(),
        "store_state": path_state(store_path),
    }


def real_home_guard_diff(home: Path, snapshot: dict) -> list:
    """对比 HOME 快照，返回差异描述列表（空列表 = 无变更）。"""
    home = Path(home)
    diffs = []
    if sorted(os.listdir(home)) != snapshot["entries"]:
        diffs.append("真实 HOME 顶层条目发生变更")
    store_path = home / ".experiencedock"
    if store_path.exists() != snapshot["store_exists"]:
        diffs.append("~/.experiencedock 存在性发生变更")
    elif snapshot["store_exists"] and path_state(store_path) != snapshot["store_state"]:
        diffs.append("~/.experiencedock 嵌套树内容发生变更")
    return diffs


class EdTestCase(unittest.TestCase):
    """隔离 HOME / cwd / EXPERIENCEDOCK_DIR 到临时目录，收尾断言真实 HOME 无变更。

    真实 `~/.experiencedock` 若预先存在，则递归比对整棵树的路径+内容指纹，
    检测嵌套写入（顶层 listdir 无法发现的污染）。
    """

    def setUp(self) -> None:
        self.real_home = _REAL_HOME
        self._real_home_snapshot = take_real_home_snapshot(self.real_home)
        self._orig_cwd = os.getcwd()
        self._orig_home = os.environ.get("HOME")
        self._orig_ed_dir = os.environ.pop("EXPERIENCEDOCK_DIR", None)
        self.tmp_root = Path(tempfile.mkdtemp(prefix="experiencedock-ed-")).resolve()
        self.home_dir = self.tmp_root / "home"
        self.home_dir.mkdir()
        self.workspace_dir = self.tmp_root / "workspace"
        self.workspace_dir.mkdir()
        os.environ["HOME"] = str(self.home_dir)
        os.chdir(self.workspace_dir)
        self.addCleanup(self._restore)

    def _restore(self) -> None:
        os.chdir(self._orig_cwd)
        if self._orig_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = self._orig_home
        if self._orig_ed_dir is None:
            os.environ.pop("EXPERIENCEDOCK_DIR", None)
        else:
            os.environ["EXPERIENCEDOCK_DIR"] = self._orig_ed_dir
        shutil.rmtree(self.tmp_root, ignore_errors=True)
        diffs = real_home_guard_diff(self.real_home, self._real_home_snapshot)
        self.assertEqual(diffs, [], f"测试污染真实 HOME: {diffs}")

    def init_local(self, path=None):
        store, _ = ed.init_store(scope="local", path=path)
        return store


# ---------- 语料构建器（独立于被测实现的 dataclass 构造） ----------


def make_entity_doc():
    return ed.EdEntityDoc(
        id="self",
        title="本人",
        updated_at="2026-12-24",
        status="active",
        sensitivity="normal",
        aliases=["me", "我自己"],
        scopes=["personal"],
        legacy_ids=["old-self"],
        active=[
            ed.EdEntry(
                key="weight",
                updated_at="2026-12-24",
                when="",
                source="stated",
                origin="user_direct",
                sensitivity="normal",
                status="active",
                freshness="evergreen",
                valid_until="none",
                body="当前体重 70kg\n\n## History\n---\n- [x] 伪条目\n  缩进行\n\n中文正文",
            ),
            ed.EdEntry(
                key="weight",
                updated_at="2026-12-23",
                when="workday",
                source="inferred",
                origin="confirmed",
                sensitivity="private",
                status="candidate",
                freshness="review_after:30d",
                valid_until="2027-01-01",
                body="工作日体重登记",
            ),
        ],
        history=[
            ed.EdHistoryRecord(
                key="weight",
                updated_at="2026-12-20",
                reason="user corrected earlier value",
                body="旧值 71kg\n\n## History\n- [x] 伪历史",
                when="",
                source="stated",
                origin="user_direct",
                sensitivity="private",
                status="active",
                freshness="evergreen",
                valid_until="none",
            )
        ],
    )


def make_lesson(
    *,
    lesson_id="deploy-check",
    domain="engineering",
    freshness="review_after:180d",
    status="active",
):
    return ed.EdLesson(
        id=lesson_id,
        title="发布前先跑活代码验证",
        updated_at="2026-12-24",
        domain=domain,
        status=status,
        source="stated",
        origin="confirmed",
        sensitivity="normal",
        freshness=freshness,
        aliases=["发布检查"],
        scopes=["repo:example"],
        entities=["self"],
        verify_target="make test",
        from_topicdock="topicdock:abcd",
        see_knowledgedock="kd-slug",
        valid_until="none",
        applies_when="改到发布脚本时\n\n## Lesson\n---\n- [x] 假的",
        lesson="## Applies When\n第一行\n\n第二行\n---\n- [x]\n中文",
        history="旧版本正文\n---\n## Lesson",
    )


ADVERSARIAL_ENTITY_TEXT = (
    "---\n"
    "id: self\n"
    "kind: entity\n"
    "status: active\n"
    "sensitivity: normal\n"
    "title: \"手写: 对抗\"\n"
    "aliases: [a, \"b c\"]\n"
    "scopes: []\n"
    "legacy_ids: []\n"
    "updated_at: 2026-12-24\n"
    "---\n"
    "\n"
    "## Active\n"
    "- [weight] (when= | source=stated | origin=user_direct | sensitivity=normal | status=active | freshness=evergreen | valid_until=none | updated_at=2026-12-24)\n"
    "  真实第一行\n"
    "  ## History\n"
    "  ---\n"
    "  - [x]\n"
    "  \n"
    "  末尾\n"
    "- [weight] (when=workday | source=inferred | origin=confirmed | sensitivity=private | status=candidate | freshness=review_after:30d | valid_until=2027-01-01 | updated_at=2026-12-01)\n"
    "  工作日\n"
    "## History\n"
    "- [weight] (when= | source=stated | origin=user_direct | sensitivity=private | status=active | freshness=evergreen | valid_until=none | updated_at=2026-12-10)\n"
    "  reason: 手工修正\n"
    "  旧正文\n"
    "  ## History\n"
)


ADVERSARIAL_LESSON_TEXT = (
    "---\n"
    "id: adv-lesson\n"
    "kind: lesson\n"
    "domain: life\n"
    "status: candidate\n"
    "source: inferred\n"
    "origin: confirmed\n"
    "sensitivity: private\n"
    "title: 对抗课程\n"
    "updated_at: 2026-12-24\n"
    "---\n"
    "\n"
    "## Applies When\n"
    "  触发条件\n"
    "  ## Lesson\n"
    "  ---\n"
    "## Lesson\n"
    "  正文\n"
    "  ## Applies When\n"
    "  - [x]\n"
    "  \n"
    "## History\n"
    "  旧正文\n"
    "  ## Lesson\n"
)


def lesson_text_without_freshness(domain):
    return "\n".join(
        [
            "---",
            "id: fresh-test",
            "kind: lesson",
            f"domain: {domain}",
            "status: active",
            "source: stated",
            "origin: user_direct",
            "sensitivity: normal",
            "title: 新鲜度测试",
            "updated_at: 2026-12-24",
            "---",
            "",
            "## Applies When",
            "  任意",
            "## Lesson",
            "  正文",
            "",
        ]
    )


def make_observation(topic_key, expires_at, *, sessions=("ses-1",), label="偏好"):
    return {
        "topic_key": topic_key,
        "label": label,
        "sessions": list(sessions),
        "first_seen": "2026-12-01",
        "last_seen": "2026-12-24",
        "expires_at": expires_at,
    }


# ---------- 1. 寻址优先级 ----------


class TestResolutionPrecedence(EdTestCase):
    def test_default_global_root_without_env_or_explicit(self):
        store = ed.resolve_store()
        self.assertEqual(store.root, self.home_dir / ".experiencedock")
        self.assertEqual(store.source, "global_default")
        self.assertFalse(store.is_initialized())

    def test_env_wins_over_default(self):
        env_dir = self.tmp_root / "from-env"
        os.environ[ed.ED_ENV_STORE_DIR] = str(env_dir)
        store = ed.resolve_store()
        self.assertEqual(store.root, env_dir.resolve())
        self.assertEqual(store.source, "env")

    def test_explicit_wins_over_env(self):
        env_dir = self.tmp_root / "from-env"
        explicit_dir = self.tmp_root / "explicit"
        os.environ[ed.ED_ENV_STORE_DIR] = str(env_dir)
        store = ed.resolve_store(explicit_dir=explicit_dir)
        self.assertEqual(store.root, explicit_dir.resolve())
        self.assertEqual(store.source, "explicit")

    def test_no_upward_discovery_from_subdir(self):
        local_store, _ = ed.init_store(scope="local")
        self.assertEqual(local_store.root, self.workspace_dir / ".experiencedock")
        sub = self.workspace_dir / "a" / "b"
        sub.mkdir(parents=True)
        os.chdir(sub)
        store = ed.resolve_store()
        self.assertEqual(store.root, self.home_dir / ".experiencedock")
        self.assertEqual(store.source, "global_default")
        explicit = ed.resolve_store(explicit_dir=local_store.root)
        self.assertEqual(explicit.root, local_store.root)
        self.assertEqual(explicit.source, "explicit")

    def test_resolution_is_read_only(self):
        before = hash_tree(self.home_dir)
        ed.resolve_store()
        self.assertEqual(hash_tree(self.home_dir), before)
        self.assertEqual(sorted(os.listdir(self.home_dir)), [])

    def test_home_parameter_overrides_path_home(self):
        alt_home = self.tmp_root / "alt-home"
        alt_home.mkdir()
        store = ed.resolve_store(home=alt_home)
        self.assertEqual(store.root, alt_home.resolve() / ".experiencedock")


# ---------- 2. 未初始化 / init / 布局 ----------


class TestStoreInitAndLayout(EdTestCase):
    def test_uninitialized_operations_raise(self):
        bare = self.tmp_root / "bare"
        bare.mkdir()
        store = ed.resolve_store(explicit_dir=bare)
        with self.assertRaises(ed.EdUninitializedStoreError):
            ed.require_initialized(store)
        with self.assertRaises(ed.EdUninitializedStoreError):
            ed.load_observations(store)
        with self.assertRaises(ed.EdUninitializedStoreError):
            ed.load_stats(store)

    def test_init_creates_exact_layout_and_marker(self):
        store, created = ed.init_store(scope="local")
        self.assertTrue(created)
        self.assertEqual(store.root, self.workspace_dir / ".experiencedock")
        self.assertTrue(store.entities_dir.is_dir())
        self.assertTrue(store.lessons_dir.is_dir())
        self.assertTrue(store.state_dir.is_dir())
        self.assertTrue(store.undo_dir.is_dir())
        marker = json.loads(store.marker_path.read_text(encoding="utf-8"))
        self.assertEqual(marker["schema_version"], 1)
        self.assertRegex(
            marker["created_at"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$"
        )
        self.assertEqual(set(marker), {"schema_version", "created_at"})
        obs = json.loads(store.observations_path.read_text(encoding="utf-8"))
        self.assertEqual(obs, {"schema_version": 1, "observations": []})
        stats = json.loads(store.stats_path.read_text(encoding="utf-8"))
        self.assertEqual(stats, {"schema_version": 1, "stats": {}})
        self.assertEqual(sorted(os.listdir(self.home_dir)), [])

    def test_operations_pass_after_init(self):
        store = self.init_local()
        self.assertIs(ed.require_initialized(store), store)
        self.assertTrue(store.is_initialized())
        self.assertEqual(ed.load_observations(store), [])
        self.assertEqual(ed.load_stats(store), {})

    def test_init_is_idempotent_layout_created_once(self):
        store, created = ed.init_store(scope="local")
        self.assertTrue(created)
        snapshot = hash_tree(store.root)
        store2, created2 = ed.init_store(scope="local")
        self.assertFalse(created2)
        self.assertEqual(store2.root, store.root)
        self.assertEqual(hash_tree(store.root), snapshot)

    def test_explicit_store_dir_wins_for_init(self):
        other = self.tmp_root / "other-project"
        other.mkdir()
        custom = self.tmp_root / "custom-store"
        store, created = ed.init_store(scope="local", path=other, store_dir=custom)
        self.assertTrue(created)
        self.assertEqual(store.root, custom.resolve())
        self.assertTrue((custom / ".ed" / "store.json").is_file())
        self.assertEqual(list(other.iterdir()), [])

    def test_init_global_uses_home_default_root(self):
        store, created = ed.init_store(scope="global")
        self.assertTrue(created)
        self.assertEqual(store.root, self.home_dir / ".experiencedock")
        self.assertTrue((self.home_dir / ".experiencedock" / ".ed" / "store.json").is_file())

    def test_init_local_with_path_initializes_under_path(self):
        project = self.tmp_root / "project"
        project.mkdir()
        store, created = ed.init_store(scope="local", path=project)
        self.assertTrue(created)
        self.assertEqual(store.root, project.resolve() / ".experiencedock")
        self.assertEqual(list(self.workspace_dir.iterdir()), [])

    def test_init_invalid_scope_rejected_zero_writes(self):
        project = self.tmp_root / "project"
        project.mkdir()
        before = hash_tree(project)
        with self.assertRaises(ed.EdInvalidInputError):
            ed.init_store(scope="bogus", path=project)
        self.assertEqual(hash_tree(project), before)

    def test_init_global_rejects_explicit_path_zero_writes(self):
        project = self.tmp_root / "project"
        project.mkdir()
        before = hash_tree(project)
        with self.assertRaises(ed.EdInvalidInputError):
            ed.init_store(scope="global", path=project)
        self.assertEqual(hash_tree(project), before)

    def test_init_refuses_corrupt_marker_fail_closed(self):
        root = self.workspace_dir / ".experiencedock"
        state = root / ".ed"
        state.mkdir(parents=True)
        (state / "store.json").write_text("{oops", encoding="utf-8")
        before = hash_tree(root)
        with self.assertRaises(ed.EdInvalidInputError):
            ed.init_store(scope="local")
        self.assertEqual(hash_tree(root), before)
        self.assertFalse((root / "entities").exists())
        self.assertFalse((root / "lessons").exists())

    def test_init_refuses_foreign_schema_version_fail_closed(self):
        root = self.workspace_dir / ".experiencedock"
        state = root / ".ed"
        state.mkdir(parents=True)
        (state / "store.json").write_text(
            '{"schema_version": 2, "created_at": "2026-12-24T00:00:00Z"}',
            encoding="utf-8",
        )
        before = hash_tree(root)
        with self.assertRaises(ed.EdSchemaVersionError):
            ed.init_store(scope="local")
        self.assertEqual(hash_tree(root), before)
        self.assertFalse((root / "entities").exists())

    def test_invalid_utf8_marker_fail_soft_and_structured_error(self):
        root = self.workspace_dir / ".experiencedock"
        state = root / ".ed"
        state.mkdir(parents=True)
        (state / "store.json").write_bytes(b"\xff\xfe\x00invalid")
        store = ed.resolve_store(explicit_dir=root)
        before = hash_tree(root)
        self.assertFalse(store.is_initialized())
        with self.assertRaises(ed.EdInvalidInputError):
            ed.require_initialized(store)
        with self.assertRaises(ed.EdInvalidInputError):
            ed.init_store(scope="local")
        with self.assertRaises(ed.EdInvalidInputError):
            ed.init_store(scope="local", store_dir=root)
        self.assertEqual(hash_tree(root), before)
        self.assertFalse((root / "entities").exists())


# ---------- 3. 编解码往返 ----------


class TestCodecRoundTrip(EdTestCase):
    def test_entity_roundtrip_byte_exact(self):
        doc = make_entity_doc()
        text = ed.render_entity_text(doc)
        parsed = ed.parse_entity_text(text, doc_id="self")
        self.assertEqual(parsed, doc)
        self.assertEqual(ed.render_entity_text(parsed), text)
        self.assertEqual(ed.parse_entity_text(ed.render_entity_text(parsed)), parsed)

    def test_entity_frontmatter_fields(self):
        doc = make_entity_doc()
        text = ed.render_entity_text(doc)
        for line in (
            "id: self",
            "kind: entity",
            "status: active",
            "sensitivity: normal",
            "title: 本人",
            "aliases: [me, 我自己]",
            "scopes: [personal]",
            "legacy_ids: [old-self]",
            "updated_at: 2026-12-24",
        ):
            self.assertIn(line + "\n", text)
        self.assertIn("\n## Active\n", text)
        self.assertIn("\n## History\n", text)

    def test_entity_body_literal_structural_lines_stay_indented(self):
        text = ed.render_entity_text(make_entity_doc())
        # 正文里的字面 ## History / --- / - [x] 一律被 2 空格缩进，不落列 0
        self.assertIn("  ## History\n", text)
        self.assertIn("  ---\n", text)
        self.assertIn("  - [x] 伪条目\n", text)
        self.assertIn("  - [x] 伪历史\n", text)
        self.assertNotIn("\n- [x]", text)
        # 空正文行渲染为空行（不带缩进），下一行字面 ## History 仍缩进 2 空格
        self.assertIn("  当前体重 70kg\n\n  ## History\n", text)
        # 不能出现落列 0 的伪条目
        for line in text.split("\n"):
            if line.startswith("## "):
                self.assertIn(line, ("## Active", "## History"))
            if line.startswith("- ["):
                self.assertTrue(line.startswith("- [weight]"), line)

    def test_entity_leading_whitespace_body_line_preserved(self):
        doc = ed.EdEntityDoc(
            id="self",
            title="t",
            updated_at="2026-12-24",
            active=[
                ed.EdEntry(
                    key="k",
                    updated_at="2026-12-24",
                    body="  两个前导空格\n    四个前导空格\n普通行",
                )
            ],
        )
        text = ed.render_entity_text(doc)
        self.assertIn("    两个前导空格\n", text)
        self.assertIn("      四个前导空格\n", text)
        parsed = ed.parse_entity_text(text, doc_id="self")
        self.assertEqual(parsed, doc)
        self.assertEqual(ed.render_entity_text(parsed), text)

    def test_lesson_roundtrip_byte_exact(self):
        lesson = make_lesson()
        text = ed.render_lesson_text(lesson)
        parsed = ed.parse_lesson_text(text, doc_id="deploy-check")
        self.assertEqual(parsed, lesson)
        self.assertEqual(ed.render_lesson_text(parsed), text)
        self.assertEqual(ed.parse_lesson_text(ed.render_lesson_text(parsed)), parsed)

    def test_lesson_body_literal_structural_lines(self):
        text = ed.render_lesson_text(make_lesson())
        self.assertIn("  ## Lesson\n", text)
        self.assertIn("  ## Applies When\n", text)
        self.assertIn("  ---\n", text)
        for line in text.split("\n"):
            if line.startswith("## "):
                self.assertIn(line, ("## Applies When", "## Lesson", "## History"))

    def test_lesson_history_section_optional(self):
        lesson = make_lesson()
        lesson.history = ""
        text = ed.render_lesson_text(lesson)
        self.assertNotIn("## History", text)
        parsed = ed.parse_lesson_text(text, doc_id="deploy-check")
        self.assertEqual(parsed, lesson)

    def test_store_doc_write_read_roundtrip(self):
        store = self.init_local()
        entity = make_entity_doc()
        entity_path = ed.write_entity_doc(store, entity)
        self.assertEqual(entity_path, store.entities_dir / "self.md")
        self.assertEqual(ed.read_entity_doc(store, "self"), entity)
        lesson = make_lesson()
        lesson_path = ed.write_lesson_doc(store, lesson)
        self.assertEqual(lesson_path, store.lessons_dir / "deploy-check.md")
        self.assertEqual(ed.read_lesson_doc(store, "deploy-check"), lesson)
        self.assertEqual(ed.read_entity_doc(store, "self"), entity)

    def test_adversarial_entity_col0_only_rule(self):
        doc = ed.parse_entity_text(ADVERSARIAL_ENTITY_TEXT, doc_id="self")
        self.assertEqual(doc.title, "手写: 对抗")
        self.assertEqual(doc.aliases, ["a", "b c"])
        self.assertEqual(len(doc.active), 2)
        first, second = doc.active
        self.assertEqual(
            first.body, "真实第一行\n## History\n---\n- [x]\n\n末尾"
        )
        self.assertEqual(second.when, "workday")
        self.assertEqual(second.sensitivity, "private")
        self.assertEqual(second.freshness, "review_after:30d")
        self.assertEqual(second.valid_until, "2027-01-01")
        self.assertEqual(len(doc.history), 1)
        record = doc.history[0]
        self.assertEqual(record.sensitivity, "private")
        self.assertEqual(record.reason, "手工修正")
        self.assertEqual(record.body, "旧正文\n## History")
        self.assertEqual(ed.parse_entity_text(ed.render_entity_text(doc)), doc)

    def test_adversarial_lesson_col0_only_rule(self):
        lesson = ed.parse_lesson_text(ADVERSARIAL_LESSON_TEXT, doc_id="adv-lesson")
        self.assertEqual(lesson.domain, "life")
        self.assertEqual(lesson.applies_when, "触发条件\n## Lesson\n---")
        self.assertEqual(lesson.lesson, "正文\n## Applies When\n- [x]\n")
        self.assertEqual(lesson.history, "旧正文\n## Lesson")
        self.assertEqual(lesson.freshness, "evergreen")
        self.assertEqual(ed.parse_lesson_text(ed.render_lesson_text(lesson)), lesson)

    def test_aliases_and_scopes_lossless_special_characters(self):
        special = [
            "a,b",
            "don't",
            'say "hi"',
            "back\\slash",
            "[me]",
            "x]y[z",
            "",
            "中文别名",
            "key: value",
            "hash # tag",
            " pad ",
            "combo, [a] \"q\" 's' \\ # : ",
        ]
        entity = ed.EdEntityDoc(
            id="self",
            title='标题: 含, [方括号] "引号" \'单引号\' \\ #井号',
            updated_at="2026-12-24",
            aliases=list(special),
            scopes=list(special),
        )
        text = ed.render_entity_text(entity)
        parsed = ed.parse_entity_text(text, doc_id="self")
        self.assertEqual(parsed, entity)
        self.assertEqual(ed.render_entity_text(parsed), text)
        lesson = make_lesson()
        lesson.aliases = list(special)
        lesson.scopes = list(special)
        lesson.title = entity.title
        lesson_text = ed.render_lesson_text(lesson)
        lesson_parsed = ed.parse_lesson_text(lesson_text, doc_id="deploy-check")
        self.assertEqual(lesson_parsed, lesson)
        self.assertEqual(ed.render_lesson_text(lesson_parsed), lesson_text)

    def test_special_character_lists_store_write_read_roundtrip(self):
        special = [
            "a,b",
            "don't",
            'say "hi"',
            "back\\slash",
            "[me]",
            "",
            "中文",
            "key: value",
            "hash # tag",
            " combo ",
        ]
        store = self.init_local()
        entity = ed.EdEntityDoc(
            id="self",
            title="t",
            updated_at="2026-12-24",
            aliases=list(special),
            scopes=list(special),
        )
        ed.write_entity_doc(store, entity)
        self.assertEqual(ed.read_entity_doc(store, "self"), entity)
        lesson = make_lesson()
        lesson.aliases = list(special)
        lesson.scopes = list(special)
        ed.write_lesson_doc(store, lesson)
        self.assertEqual(ed.read_lesson_doc(store, "deploy-check"), lesson)

    def test_entity_carriage_return_lists_disk_roundtrip(self):
        store = self.init_local()
        special = [
            "carriage\rreturn",
            "crlf\r\nvalue",
            "mix\r, [a] \"q\"",
            "中文\r别名",
        ]
        entity = ed.EdEntityDoc(
            id="self",
            title="t",
            updated_at="2026-12-24",
            aliases=list(special),
            scopes=list(special),
        )
        ed.write_entity_doc(store, entity)
        read_back = ed.read_entity_doc(store, "self")
        self.assertEqual(read_back, entity)
        self.assertEqual(read_back.aliases, special)
        self.assertEqual(read_back.scopes, special)

    def test_lesson_carriage_return_lists_disk_roundtrip(self):
        store = self.init_local()
        special = [
            "carriage\rreturn",
            "crlf\r\nvalue",
            "mix\r: key # tag",
            "中文\r别名",
        ]
        lesson = make_lesson()
        lesson.aliases = list(special)
        lesson.scopes = list(special)
        ed.write_lesson_doc(store, lesson)
        read_back = ed.read_lesson_doc(store, "deploy-check")
        self.assertEqual(read_back, lesson)
        self.assertEqual(read_back.aliases, special)
        self.assertEqual(read_back.scopes, special)

    def test_parse_rejects_unindented_body_line(self):
        text = ADVERSARIAL_ENTITY_TEXT.replace("  真实第一行\n", "真实第一行\n", 1)
        with self.assertRaises(ed.EdInvalidInputError):
            ed.parse_entity_text(text)

    def test_parse_rejects_missing_or_duplicate_sections(self):
        text = ed.render_entity_text(make_entity_doc())
        with self.assertRaises(ed.EdInvalidInputError):
            ed.parse_entity_text(text.replace("## Active\n", "## Something\n"))
        with self.assertRaises(ed.EdInvalidInputError):
            ed.parse_entity_text(text + "## Active\n")

    def test_parse_rejects_frontmatter_kind_mismatch(self):
        text = ed.render_entity_text(make_entity_doc()).replace(
            "kind: entity", "kind: lesson"
        )
        with self.assertRaises(ed.EdInvalidInputError):
            ed.parse_entity_text(text)
        lesson_text = ed.render_lesson_text(make_lesson()).replace(
            "kind: lesson", "kind: entity"
        )
        with self.assertRaises(ed.EdInvalidInputError):
            ed.parse_lesson_text(lesson_text)

    def test_parse_rejects_frontmatter_id_mismatch_and_bad_yaml(self):
        text = ed.render_entity_text(make_entity_doc())
        with self.assertRaises(ed.EdInvalidInputError):
            ed.parse_entity_text(text, doc_id="other")
        broken = text.replace("title: 本人\n", "not a key line\n")
        with self.assertRaises(ed.EdInvalidInputError):
            ed.parse_entity_text(broken)


# ---------- 4. when 规范化与标识符校验 ----------


class TestNormalizationAndValidation(EdTestCase):
    def test_when_normalization_matrix(self):
        self.assertEqual(ed.normalize_when(""), "")
        self.assertEqual(ed.normalize_when("   "), "")
        self.assertEqual(ed.normalize_when("Work Day"), "work-day")
        self.assertEqual(ed.normalize_when("  WORK\t  DAY  "), "work-day")
        self.assertEqual(ed.normalize_when("WORKDAY"), "workday")
        self.assertEqual(ed.normalize_when("工作日"), "工作日")
        self.assertEqual(ed.normalize_when("a_b.c-d"), "a_b.c-d")
        self.assertEqual(ed.normalize_when("x " * 4), "x-x-x-x")

    def test_when_invalid_rejected(self):
        for value in ("bad/when", "-leading", "a" * 33, "work!", "a b c d e f g h i j k l m n o p q", 123, None):
            with self.assertRaises(ed.EdInvalidInputError, msg=repr(value)):
                ed.normalize_when(value)

    def test_doc_id_and_key_grammar(self):
        for value in ("a", "self", "0abc", "a" * 64, "x-y-z9"):
            self.assertEqual(ed.validate_doc_id(value), value)
        for value in ("A", "a_b", "中文", "", "-ab", "a" * 65, "a b", "a.b", "a\n"):
            with self.assertRaises(ed.EdInvalidInputError, msg=repr(value)):
                ed.validate_doc_id(value)
        for value in ("a", "weight", "a.b-c_d", "a" * 64, "0k"):
            self.assertEqual(ed.validate_key(value), value)
        for value in ("A", "中文", "", "-k", "k k", "k/slash", "k" * 65, "k\n"):
            with self.assertRaises(ed.EdInvalidInputError, msg=repr(value)):
                ed.validate_key(value)

    def test_entry_validation_rejects_bad_fields(self):
        base = dict(key="weight", updated_at="2026-12-24")
        for over in (
            {"key": "Bad Key"},
            {"when": "bad/when"},
            {"source": "external"},
            {"origin": "tool"},
            {"sensitivity": "secret"},
            {"status": "retired"},
            {"freshness": "sometimes"},
            {"valid_until": "2026-13-40"},
            {"updated_at": "not-a-date"},
            {"updated_at": ""},
        ):
            kwargs = dict(base)
            kwargs.update(over)
            with self.assertRaises(ed.EdInvalidInputError, msg=repr(over)):
                ed.validate_entry(ed.EdEntry(**kwargs))

    def test_entry_header_parse_rejects_malformed_or_bad_enum(self):
        bad = (
            "- [weight] (when= | source=stated)\n",
            "- [weight] (when= | source=external | origin=user_direct | sensitivity=normal | status=active | freshness=evergreen | valid_until=none | updated_at=2026-12-24)\n",
            "- [Bad Key] (when= | source=stated | origin=user_direct | sensitivity=normal | status=active | freshness=evergreen | valid_until=none | updated_at=2026-12-24)\n",
        )
        for header in bad:
            text = (
                "---\n"
                "id: self\n"
                "kind: entity\n"
                "status: active\n"
                "sensitivity: normal\n"
                "title: t\n"
                "aliases: []\n"
                "scopes: []\n"
                "legacy_ids: []\n"
                "updated_at: 2026-12-24\n"
                "---\n"
                "\n"
                "## Active\n" + header
            )
            with self.assertRaises(ed.EdInvalidInputError, msg=header):
                ed.parse_entity_text(text)

    def test_validation_happens_before_render(self):
        doc = make_entity_doc()
        doc.active[0].key = "Bad Key"
        with self.assertRaises(ed.EdInvalidInputError):
            ed.render_entity_text(doc)
        lesson = make_lesson()
        lesson.domain = "bogus"
        with self.assertRaises(ed.EdInvalidInputError):
            ed.render_lesson_text(lesson)


# ---------- 5. (key, when) 语义与展示视图 ----------


class TestKeyWhenSemantics(EdTestCase):
    def _base_doc(self):
        return ed.EdEntityDoc(
            id="self",
            title="本人",
            updated_at="2026-12-24",
            active=[
                ed.EdEntry(
                    key="weight",
                    updated_at="2026-12-20",
                    sensitivity="private",
                    body="旧值 71kg",
                )
            ],
        )

    def test_same_pair_replaces_and_sinks_old_value_with_reason(self):
        doc = self._base_doc()
        new_entry = ed.EdEntry(
            key="weight", updated_at="2026-12-24", sensitivity="normal", body="新值 70kg"
        )
        updated = ed.apply_entry_change(doc, new_entry, "用户纠正体重")
        self.assertEqual(len(updated.active), 1)
        self.assertEqual(updated.active[0].body, "新值 70kg")
        self.assertEqual(updated.active[0].sensitivity, "normal")
        # 原 doc 未被原地修改
        self.assertEqual(doc.active[0].body, "旧值 71kg")
        self.assertEqual(len(updated.history), 1)
        record = updated.history[0]
        self.assertEqual(record.key, "weight")
        self.assertEqual(record.when, "")
        self.assertEqual(record.sensitivity, "private")
        self.assertEqual(record.body, "旧值 71kg")
        self.assertEqual(record.reason, "用户纠正体重")
        self.assertEqual(record.updated_at, "2026-12-20")
        # 往返稳定
        text = ed.render_entity_text(updated)
        self.assertEqual(ed.parse_entity_text(text, doc_id="self"), updated)
        self.assertEqual(ed.render_entity_text(ed.parse_entity_text(text)), text)

    def test_different_when_coexists_and_replaces_independently(self):
        doc = self._base_doc()
        workday = ed.EdEntry(
            key="weight", when="workday", updated_at="2026-12-24", body="工作日值"
        )
        doc2 = ed.apply_entry_change(doc, workday, "新增场景")
        self.assertEqual(len(doc2.active), 2)
        self.assertEqual(doc2.history, [])
        self.assertEqual([(e.key, e.when) for e in doc2.active], [("weight", ""), ("weight", "workday")])
        second_workday = ed.EdEntry(
            key="weight", when="workday", updated_at="2026-12-25", body="工作日新值"
        )
        doc3 = ed.apply_entry_change(doc2, second_workday, "场景值更新")
        self.assertEqual(len(doc3.active), 2)
        self.assertEqual(doc3.active[0].body, "旧值 71kg")
        self.assertEqual(doc3.active[1].body, "工作日新值")
        self.assertEqual(len(doc3.history), 1)
        self.assertEqual(doc3.history[0].when, "workday")
        self.assertEqual(doc3.history[0].body, "工作日值")
        self.assertEqual(doc3.history[0].reason, "场景值更新")

    def test_apply_normalizes_when_for_identity(self):
        doc = self._base_doc()
        first = ed.EdEntry(
            key="weight", when="  Workday  ", updated_at="2026-12-24", body="一"
        )
        doc2 = ed.apply_entry_change(doc, first, "首次")
        self.assertEqual(doc2.active[1].when, "workday")
        second = ed.EdEntry(
            key="weight", when="WORKDAY", updated_at="2026-12-25", body="二"
        )
        doc3 = ed.apply_entry_change(doc2, second, "替换")
        self.assertEqual(len(doc3.active), 2)
        self.assertEqual(doc3.active[1].body, "二")
        self.assertEqual(len(doc3.history), 1)
        self.assertEqual(doc3.history[0].when, "workday")

    def test_apply_rejects_empty_or_multiline_reason_and_bad_entry(self):
        doc = self._base_doc()
        entry = ed.EdEntry(key="weight", updated_at="2026-12-24", body="x")
        for reason in ("", "   ", "line1\nline2", "a\rb", 123):
            with self.assertRaises(ed.EdInvalidInputError, msg=repr(reason)):
                ed.apply_entry_change(doc, entry, reason)
        bad_entry = ed.EdEntry(key="Bad Key", updated_at="2026-12-24")
        with self.assertRaises(ed.EdInvalidInputError):
            ed.apply_entry_change(doc, bad_entry, "ok")

    def test_display_view_orders_default_first_and_marks_conditionals(self):
        doc = ed.EdEntityDoc(
            id="self",
            title="t",
            updated_at="2026-12-24",
            active=[
                ed.EdEntry(key="weight", when="workday", updated_at="2026-12-24", body="w1"),
                ed.EdEntry(key="sleep", updated_at="2026-12-24", body="s"),
                ed.EdEntry(key="weight", updated_at="2026-12-24", body="d"),
                ed.EdEntry(key="weight", when="travel", updated_at="2026-12-24", body="w2"),
            ],
        )
        rows = ed.build_active_view(doc)
        self.assertEqual(
            [(r.key, r.when, r.marker) for r in rows],
            [
                ("weight", "", ""),
                ("weight", "travel", "[when: travel]"),
                ("weight", "workday", "[when: workday]"),
                ("sleep", "", ""),
            ],
        )
        self.assertEqual(rows[0].entry.body, "d")
        self.assertEqual(rows[1].entry.body, "w2")
        self.assertEqual(rows[2].entry.body, "w1")

    def test_resolve_effective_entry_conditional_overrides_default(self):
        doc = ed.EdEntityDoc(
            id="self",
            title="t",
            updated_at="2026-12-24",
            active=[
                ed.EdEntry(key="weight", updated_at="2026-12-24", body="default"),
                ed.EdEntry(key="weight", when="workday", updated_at="2026-12-24", body="conditional"),
                ed.EdEntry(key="sleep", updated_at="2026-12-24", body="sleep-default"),
            ],
        )
        self.assertEqual(ed.resolve_effective_entry(doc, "weight", "workday").body, "conditional")
        self.assertEqual(ed.resolve_effective_entry(doc, "weight", "other").body, "default")
        self.assertEqual(ed.resolve_effective_entry(doc, "weight").body, "default")
        self.assertEqual(ed.resolve_effective_entry(doc, "sleep", "workday").body, "sleep-default")
        self.assertIsNone(ed.resolve_effective_entry(doc, "missing", "workday"))


# ---------- 6. lesson freshness 缺省 ----------


class TestLessonFreshnessDefaults(EdTestCase):
    def test_absent_freshness_defaults_by_domain(self):
        engineering = ed.parse_lesson_text(
            lesson_text_without_freshness("engineering"), doc_id="fresh-test"
        )
        self.assertEqual(engineering.freshness, "review_after:180d")
        life = ed.parse_lesson_text(lesson_text_without_freshness("life"), doc_id="fresh-test")
        self.assertEqual(life.freshness, "evergreen")
        collab = ed.parse_lesson_text(
            lesson_text_without_freshness("collab"), doc_id="fresh-test"
        )
        self.assertEqual(collab.freshness, "evergreen")

    def test_renderer_always_emits_explicit_freshness(self):
        for domain, expected in (
            ("engineering", "review_after:180d"),
            ("life", "evergreen"),
            ("collab", "evergreen"),
        ):
            lesson = ed.parse_lesson_text(
                lesson_text_without_freshness(domain), doc_id="fresh-test"
            )
            text = ed.render_lesson_text(lesson)
            expected_line = (
                f'freshness: "{expected}"\n'
                if ":" in expected
                else f"freshness: {expected}\n"
            )
            self.assertIn(expected_line, text)
            self.assertEqual(ed.parse_lesson_text(text, doc_id="fresh-test"), lesson)

    def test_explicit_freshness_preserved_and_invalid_rejected(self):
        lesson = make_lesson(domain="engineering", freshness="review_after:30d")
        self.assertEqual(ed.parse_lesson_text(ed.render_lesson_text(lesson)), lesson)
        bad_text = lesson_text_without_freshness("engineering").replace(
            "status: active\n", "status: active\nfreshness: sometimes\n"
        )
        with self.assertRaises(ed.EdInvalidInputError):
            ed.parse_lesson_text(bad_text, doc_id="fresh-test")

    def test_edlesson_dataclass_default_freshness_matches_domain(self):
        lesson = ed.EdLesson(id="x", title="t", updated_at="2026-12-24", domain="life")
        self.assertEqual(lesson.freshness, "evergreen")
        lesson2 = ed.EdLesson(id="x", title="t", updated_at="2026-12-24", domain="engineering")
        self.assertEqual(lesson2.freshness, "review_after:180d")

    def test_falsey_invalid_freshness_rejected_zero_writes(self):
        store = self.init_local()
        ed.write_lesson_doc(store, make_lesson())
        before = hash_tree(store.root)
        for bad in (None, False, 0):
            direct = ed.EdLesson(
                id="x",
                title="t",
                updated_at="2026-12-24",
                domain="engineering",
                freshness=bad,
            )
            self.assertEqual(direct.freshness, bad)
            with self.assertRaises(ed.EdInvalidInputError, msg=repr(bad)):
                ed.validate_lesson(direct)
            lesson = make_lesson()
            lesson.freshness = bad
            with self.assertRaises(ed.EdInvalidInputError, msg=repr(bad)):
                ed.render_lesson_text(lesson)
            with self.assertRaises(ed.EdInvalidInputError, msg=repr(bad)):
                ed.write_lesson_doc(store, lesson)
            self.assertEqual(hash_tree(store.root), before)


# ---------- 7. 侧车 ----------


class TestSidecars(EdTestCase):
    def test_missing_sidecar_file_tolerated_as_empty(self):
        store = self.init_local()
        store.observations_path.unlink()
        store.stats_path.unlink()
        self.assertEqual(ed.load_observations(store), [])
        self.assertEqual(ed.load_stats(store), {})

    def test_observations_save_load_roundtrip_atomic(self):
        store = self.init_local()
        observations = [
            make_observation("self:weight", "2027-01-20", sessions=("s1", "s2")),
            make_observation("self:sleep", "2027-02-01"),
        ]
        ed.save_observations(store, observations)
        self.assertEqual(ed.load_observations(store), observations)
        raw = json.loads(store.observations_path.read_text(encoding="utf-8"))
        self.assertEqual(raw["schema_version"], 1)
        self.assertEqual(len(raw["observations"]), 2)
        leftovers = [p.name for p in store.state_dir.iterdir() if p.name.endswith(".tmp")]
        self.assertEqual(leftovers, [])

    def test_observation_optional_entity_and_key_fields(self):
        store = self.init_local()
        obs = dict(
            make_observation("self:weight", "2027-01-20"),
            entity_id="self",
            key="weight",
        )
        ed.save_observations(store, [obs])
        self.assertEqual(ed.load_observations(store), [obs])

    def test_observation_expires_at_and_ttl_constant(self):
        self.assertEqual(ed.ED_OBSERVATION_TTL_DAYS, 60)
        expected = (date(2026, 12, 24) + timedelta(days=60)).isoformat()
        self.assertEqual(ed.observation_expires_at("2026-12-24"), expected)
        self.assertEqual(ed.observation_expires_at("2026-02-01"), "2026-04-02")

    def test_purge_expired_observations_boundary(self):
        observations = [
            make_observation("expired", "2026-12-23"),
            make_observation("today", "2026-12-24"),
            make_observation("future", "2027-01-01"),
        ]
        kept = ed.purge_expired_observations(observations, today="2026-12-24")
        self.assertEqual([o["topic_key"] for o in kept], ["today", "future"])

    def test_maintain_observations_purges_only_expired_and_skips_write_when_clean(self):
        store = self.init_local()
        observations = [
            make_observation("expired", "2026-12-23"),
            make_observation("today", "2026-12-24"),
            make_observation("future", "2027-01-01"),
        ]
        ed.save_observations(store, observations)
        kept, removed = ed.maintain_observations(store, today="2026-12-24")
        self.assertEqual(removed, 1)
        self.assertEqual([o["topic_key"] for o in kept], ["today", "future"])
        self.assertEqual(ed.load_observations(store), kept)
        before = store.observations_path.read_bytes()
        kept2, removed2 = ed.maintain_observations(store, today="2026-12-24")
        self.assertEqual(removed2, 0)
        self.assertEqual(kept2, kept)
        self.assertEqual(store.observations_path.read_bytes(), before)

    def test_stats_save_load_roundtrip(self):
        store = self.init_local()
        stats = {
            "deploy-check": {
                "helpful": 3,
                "harmful": 1,
                "last_feedback_at": "2026-12-24T10:00:00Z",
            }
        }
        ed.save_stats(store, stats)
        self.assertEqual(ed.load_stats(store), stats)
        raw = json.loads(store.stats_path.read_text(encoding="utf-8"))
        self.assertEqual(raw, {"schema_version": 1, "stats": stats})
        leftovers = [p.name for p in store.state_dir.iterdir() if p.name.endswith(".tmp")]
        self.assertEqual(leftovers, [])

    def test_sidecar_schema_version_mismatch_structured_error_zero_writes(self):
        store = self.init_local()
        bad_obs = '{"schema_version": 2, "observations": []}'
        store.observations_path.write_text(bad_obs, encoding="utf-8")
        before = hash_tree(store.root)
        with self.assertRaises(ed.EdSchemaVersionError):
            ed.load_observations(store)
        self.assertEqual(hash_tree(store.root), before)
        bad_stats = '{"schema_version": 99, "stats": {}}'
        store.stats_path.write_text(bad_stats, encoding="utf-8")
        before = hash_tree(store.root)
        with self.assertRaises(ed.EdSchemaVersionError):
            ed.load_stats(store)
        self.assertEqual(hash_tree(store.root), before)

    def test_invalid_utf8_sidecars_structured_error_zero_writes(self):
        store = self.init_local()
        store.observations_path.write_bytes(b"\xff\xfe\x00invalid")
        before = hash_tree(store.root)
        with self.assertRaises(ed.EdInvalidInputError):
            ed.load_observations(store)
        self.assertEqual(hash_tree(store.root), before)
        with self.assertRaises(ed.EdInvalidInputError):
            ed.maintain_observations(store, today="2026-12-24")
        self.assertEqual(hash_tree(store.root), before)
        store.stats_path.write_bytes(b"\xff\xfe\x00invalid")
        before = hash_tree(store.root)
        with self.assertRaises(ed.EdInvalidInputError):
            ed.load_stats(store)
        self.assertEqual(hash_tree(store.root), before)

    def test_sidecar_corrupt_or_wrong_shape_rejected_zero_writes(self):
        store = self.init_local()
        cases = [
            "{oops",
            "[]",
            '{"observations": []}',
            '{"schema_version": "1", "observations": []}',
            '{"schema_version": 1, "observations": {}}',
            '{"schema_version": 1, "observations": [], "extra": 1}',
        ]
        for text in cases:
            store.observations_path.write_text(text, encoding="utf-8")
            before = hash_tree(store.root)
            with self.assertRaises(ed.EdInvalidInputError, msg=text):
                ed.load_observations(store)
            self.assertEqual(hash_tree(store.root), before)
        stat_cases = [
            "{oops",
            "[]",
            '{"schema_version": 1}',
            '{"schema_version": 1, "stats": []}',
            '{"schema_version": 1, "stats": {}, "extra": 1}',
            '{"schema_version": 1, "stats": {"BadId": {"helpful": 1, "harmful": 0, "last_feedback_at": "x"}}}',
            '{"schema_version": 1, "stats": {"ok-id": {"helpful": true, "harmful": 0, "last_feedback_at": "x"}}}',
            '{"schema_version": 1, "stats": {"ok-id": {"helpful": -1, "harmful": 0, "last_feedback_at": "x"}}}',
            '{"schema_version": 1, "stats": {"ok-id": {"helpful": 1, "harmful": 0}}}',
            '{"schema_version": 1, "stats": {"ok-id": {"helpful": 1, "harmful": 0, "last_feedback_at": ""}}}',
        ]
        for text in stat_cases:
            store.stats_path.write_text(text, encoding="utf-8")
            before = hash_tree(store.root)
            with self.assertRaises(ed.EdInvalidInputError, msg=text):
                ed.load_stats(store)
            self.assertEqual(hash_tree(store.root), before)

    def test_observation_validation_rejects_bad_entries_zero_writes(self):
        store = self.init_local()
        ed.save_observations(store, [make_observation("ok", "2027-01-01")])
        before = hash_tree(store.root)
        bad_items = [
            "not-a-dict",
            {k: v for k, v in make_observation("x", "2027-01-01").items() if k != "label"},
            dict(make_observation("x", "2027-01-01"), label=""),
            dict(make_observation("x", "2027-01-01"), sessions="ses-1"),
            dict(make_observation("x", "2027-01-01"), sessions=[""]),
            dict(make_observation("x", "2027-01-01"), expires_at="2027-13-01"),
            dict(make_observation("x", "2027-01-01"), first_seen="bad"),
            dict(make_observation("x", "2027-01-01"), entity_id="Bad_Id"),
            dict(make_observation("x", "2027-01-01"), key="Bad Key"),
            dict(make_observation("x", "2027-01-01"), unknown="字段"),
        ]
        for item in bad_items:
            with self.assertRaises(ed.EdInvalidInputError, msg=repr(item)):
                ed.save_observations(store, [make_observation("ok", "2027-01-01"), item])
            self.assertEqual(hash_tree(store.root), before)

    def test_stats_validation_rejects_bad_entries_zero_writes(self):
        store = self.init_local()
        ed.save_stats(store, {"ok": {"helpful": 1, "harmful": 0, "last_feedback_at": "x"}})
        before = hash_tree(store.root)
        for bad in (
            "not-a-dict",
            {"Bad Id": {"helpful": 1, "harmful": 0, "last_feedback_at": "x"}},
            {"ok": "nope"},
            {"ok": {"helpful": "3", "harmful": 0, "last_feedback_at": "x"}},
            {"ok": {"helpful": True, "harmful": 0, "last_feedback_at": "x"}},
            {"ok": {"helpful": 1, "harmful": 0}},
            {"ok": {"helpful": 1, "harmful": 0, "last_feedback_at": 5}},
        ):
            with self.assertRaises(ed.EdInvalidInputError, msg=repr(bad)):
                ed.save_stats(store, bad)
            self.assertEqual(hash_tree(store.root), before)

    def test_sidecar_mutations_never_touch_markdown_codec_surface(self):
        store = self.init_local()
        ed.write_entity_doc(store, make_entity_doc())
        before = hash_tree(store.entities_dir) + hash_tree(store.lessons_dir)
        ed.save_observations(store, [make_observation("self:weight", "2027-01-01")])
        ed.save_stats(store, {"self": {"helpful": 1, "harmful": 0, "last_feedback_at": "x"}})
        ed.maintain_observations(store, today="2026-12-24")
        self.assertEqual(
            hash_tree(store.entities_dir) + hash_tree(store.lessons_dir), before
        )


# ---------- 8. 零写盘保证 ----------


class TestZeroWriteGuarantees(EdTestCase):
    def test_uninitialized_store_ops_leave_bare_dir_identical(self):
        bare = self.tmp_root / "bare"
        bare.mkdir()
        store = ed.resolve_store(explicit_dir=bare)
        before = hash_tree(bare)
        operations = [
            lambda: ed.require_initialized(store),
            lambda: ed.load_observations(store),
            lambda: ed.save_observations(store, [make_observation("x", "2027-01-01")]),
            lambda: ed.load_stats(store),
            lambda: ed.save_stats(store, {}),
            lambda: ed.maintain_observations(store, today="2026-12-24"),
            lambda: ed.write_entity_doc(store, make_entity_doc()),
            lambda: ed.read_entity_doc(store, "self"),
            lambda: ed.write_lesson_doc(store, make_lesson()),
            lambda: ed.read_lesson_doc(store, "deploy-check"),
        ]
        for op in operations:
            with self.assertRaises(ed.EdUninitializedStoreError):
                op()
            self.assertEqual(hash_tree(bare), before)

    def test_doc_write_rejections_leave_store_identical(self):
        store = self.init_local()
        ed.write_entity_doc(store, make_entity_doc())
        ed.write_lesson_doc(store, make_lesson())
        before = hash_tree(store.root)

        bad_doc = make_entity_doc()
        bad_doc.id = "Bad Id"
        with self.assertRaises(ed.EdInvalidInputError):
            ed.write_entity_doc(store, bad_doc)

        bad_key = make_entity_doc()
        bad_key.active[0].key = "Bad Key"
        with self.assertRaises(ed.EdInvalidInputError):
            ed.write_entity_doc(store, bad_key)

        bad_when = make_entity_doc()
        bad_when.active[0].when = "bad/when"
        with self.assertRaises(ed.EdInvalidInputError):
            ed.write_entity_doc(store, bad_when)

        bad_lesson = make_lesson()
        bad_lesson.updated_at = "not-a-date"
        with self.assertRaises(ed.EdInvalidInputError):
            ed.write_lesson_doc(store, bad_lesson)

        bad_lesson_domain = make_lesson()
        bad_lesson_domain.domain = "bogus"
        with self.assertRaises(ed.EdInvalidInputError):
            ed.write_lesson_doc(store, bad_lesson_domain)

        with self.assertRaises(ed.EdInvalidInputError):
            ed.entity_doc_path(store, "Bad Id")
        with self.assertRaises(ed.EdInvalidInputError):
            ed.lesson_doc_path(store, "Bad Id")

        self.assertEqual(hash_tree(store.root), before)

    def test_init_rejections_leave_store_identical(self):
        store = self.init_local()
        ed.write_entity_doc(store, make_entity_doc())
        before = hash_tree(store.root)
        with self.assertRaises(ed.EdInvalidInputError):
            ed.init_store(scope="bogus", store_dir=store.root)
        self.assertEqual(hash_tree(store.root), before)
        with self.assertRaises(ed.EdInvalidInputError):
            ed.init_store(scope="global", path=self.workspace_dir)
        self.assertEqual(hash_tree(store.root), before)
        self.assertEqual(sorted(os.listdir(self.home_dir)), [])


# ---------- 9. 真实 HOME 递归守卫 ----------


class TestRealHomeMutationGuard(EdTestCase):
    def test_guard_detects_nested_mutation_in_sandbox_fake_home(self):
        fake_home = self.tmp_root / "fake-real-home"
        nested = fake_home / ".experiencedock" / "entities"
        nested.mkdir(parents=True)
        target = nested / "self.md"
        target.write_text("original", encoding="utf-8")
        snapshot = take_real_home_snapshot(fake_home)
        self.assertEqual(real_home_guard_diff(fake_home, snapshot), [])
        # 仅改嵌套文件内容：顶层条目不变，仍须被递归指纹发现
        target.write_text("mutated", encoding="utf-8")
        diffs = real_home_guard_diff(fake_home, snapshot)
        self.assertTrue(diffs)
        self.assertTrue(any(".experiencedock" in d for d in diffs))
        # 恢复原字节 → 无差异
        target.write_text("original", encoding="utf-8")
        self.assertEqual(real_home_guard_diff(fake_home, snapshot), [])
        # 新增嵌套文件亦被检测
        (nested / "extra.md").write_text("x", encoding="utf-8")
        self.assertTrue(real_home_guard_diff(fake_home, snapshot))

    def test_guard_detects_created_store_when_initially_absent(self):
        fake_home = self.tmp_root / "fake-real-home-absent"
        fake_home.mkdir()
        snapshot = take_real_home_snapshot(fake_home)
        self.assertEqual(real_home_guard_diff(fake_home, snapshot), [])
        (fake_home / ".experiencedock").mkdir()
        diffs = real_home_guard_diff(fake_home, snapshot)
        self.assertTrue(diffs)
        self.assertTrue(any(".experiencedock" in d for d in diffs))


if __name__ == "__main__":
    unittest.main()

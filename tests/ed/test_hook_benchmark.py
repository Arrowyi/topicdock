"""ExperienceDock AC10 基准：1,000 条合成记录下冷启动钩子 p95 ≤80ms 与硬超时。

仅 Python 3.13 门禁（控制器接受 Python 3.9 响亮跳过）；测量数字输出到 stderr
供控制器记录。全部在临时目录隔离运行，绝不接触真实 HOME/状态目录。
"""

from __future__ import annotations

import json
import math
import sqlite3
import subprocess
import sys
import time
import unittest
from pathlib import Path

import experiencedock as ed

from tests.ed.test_hook_and_map import EdHookMapTestCase, _HOOK_PATH
from tests.ed.test_index_guards_purge import make_entry, make_entity, make_lesson


@unittest.skipUnless(
    sys.version_info >= (3, 13),
    "AC10 性能/硬超时基准仅 Python 3.13 门禁；Python 3.9 响亮跳过（控制器接受）",
)
class TestEdHookBenchmark(EdHookMapTestCase):
    def build_thousand_trigger_store(self):
        store, _ = ed.init_store(
            scope="global", store_dir=str(self.tmp_root / "bench-store")
        )
        # 250 实体 × 3 活跃条目 = 750 触发器；250 课程 = 250 触发器；合计 1,000。
        for index in range(250):
            entries = [
                make_entry(
                    "weight" if index % 5 == 0 else f"pref-{index % 7}-{slot}",
                    updated_at="2026-12-24",
                    when="" if slot == 0 else f"slot-{slot}",
                    body=f"合成实体正文 {index}-{slot} body token",
                )
                for slot in range(3)
            ]
            aliases = [f"alias{index}", "体重" if index % 5 == 0 else f"topic{index}"]
            doc = make_entity(
                f"entity-{index:03d}",
                title=f"合成实体标题 {index:03d} 日常设定",
                aliases=aliases,
                active=entries,
            )
            ed.write_entity_doc(store, doc)
        for index in range(250):
            if index % 2 == 0:
                lesson = make_lesson(
                    f"lesson-eng-{index:03d}",
                    title=f"合成工程课 {index:03d} 部署避坑记录",
                    aliases=[f"engtoken{index}", "deploy-check" if index % 10 == 0 else f"eng{index}"],
                    domain="engineering",
                    freshness="evergreen",
                    lesson=f"合成工程正文 {index} body token",
                )
            else:
                lesson = make_lesson(
                    f"lesson-life-{index:03d}",
                    title=f"合成生活课 {index:03d} 长期习惯提醒",
                    aliases=[f"lifetoken{index}", "hydration" if index % 10 == 1 else f"life{index}"],
                    domain="life",
                    freshness="evergreen",
                    lesson=f"合成生活正文 {index} body token",
                )
            ed.write_lesson_doc(store, lesson)
        ed.ed_index_rebuild(store)
        return store

    def _run_cold_hook(self, store, prompt):
        payload = json.dumps(
            {"prompt": prompt, "cwd": str(self.workspace_dir)},
            ensure_ascii=False,
        ).encode("utf-8")
        started = time.perf_counter()
        proc = subprocess.run(
            [
                sys.executable,
                str(_HOOK_PATH),
                "prompt-submit",
                "--client",
                "opencode",
                "--stdin",
                "--store-dir",
                str(store.root),
            ],
            input=payload,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=self.clean_hook_env(),
            cwd=str(self.workspace_dir),
            timeout=10,
        )
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        return proc, elapsed_ms

    def test_cold_hook_p95_under_80ms_with_1000_triggers(self):
        store = self.build_thousand_trigger_store()
        conn = sqlite3.connect(
            store.db_path.as_uri() + "?mode=ro&immutable=1", uri=True
        )
        try:
            count = conn.execute("SELECT COUNT(*) FROM triggers").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(count, 1000)
        prompt = "请帮我看看 hydration、体重 与 deploy-check 的建议"
        times = []
        first_out = None
        for _ in range(25):
            proc, elapsed_ms = self._run_cold_hook(store, prompt)
            self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
            if first_out is None:
                first_out = proc.stdout.decode("utf-8")
            times.append(elapsed_ms)
        self.assertTrue(first_out)
        self.assertLessEqual(len(first_out), 400)
        ordered = sorted(times)
        p50 = ordered[len(ordered) // 2]
        p95 = ordered[min(len(ordered) - 1, math.ceil(0.95 * len(ordered)) - 1)]
        average = sum(times) / len(times)
        sys.stderr.write(
            f"\n[AC10 benchmark] triggers=1000 cold_n={len(times)} "
            f"p50={p50:.1f}ms p95={p95:.1f}ms max={ordered[-1]:.1f}ms "
            f"avg={average:.1f}ms\n"
        )
        self.assertLessEqual(p95, 80.0, f"p95={p95:.1f}ms 超过 80ms 门禁")

    def test_stdin_never_closing_times_out_fail_open_within_500ms(self):
        store = self.build_thousand_trigger_store()
        started = time.perf_counter()
        proc = subprocess.Popen(
            [
                sys.executable,
                str(_HOOK_PATH),
                "prompt-submit",
                "--client",
                "trae",
                "--stdin",
                "--store-dir",
                str(store.root),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=self.clean_hook_env(),
            cwd=str(self.workspace_dir),
        )
        try:
            # 不写入、不关闭 stdin：保持管道打开以模拟永不结束的慢输入
            returncode = proc.wait(timeout=5)
            elapsed_ms = (time.perf_counter() - started) * 1000.0
            stdout = proc.stdout.read()
            stderr = proc.stderr.read()
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass
            try:
                proc.stdout.close()
                proc.stderr.close()
            except OSError:
                pass
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
        sys.stderr.write(
            f"\n[AC10 timeout] stdin-open hard-timeout "
            f"elapsed={elapsed_ms:.1f}ms exit={returncode} stdout_bytes={len(stdout)}\n"
        )
        self.assertEqual(returncode, 0, stderr.decode("utf-8", "replace"))
        self.assertEqual(stdout, b"")
        self.assertLessEqual(
            elapsed_ms, 500.0, f"硬超时 {elapsed_ms:.1f}ms 超过 500ms 门禁"
        )


if __name__ == "__main__":
    unittest.main()

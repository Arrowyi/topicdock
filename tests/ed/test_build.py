"""experiencedock 构建测试：三产物构建、共享切片 SHA 一致、跨产品零耦合与 CLI 骨架。

被测对象是拼接产物 scripts/<tool>.py（构建产物，gitignore；tests/__init__.py
在分片较新时自动重建，测试不假设产物已提交）。
"""

from __future__ import annotations

import re
import subprocess
import sys
import unittest
from pathlib import Path

import build

_REPO_ROOT = Path(__file__).resolve().parents[2]
_TOOL_NAMES = ("topicdock", "knowledgedock", "experiencedock")
_SHA_LINE_RE = re.compile(r'^SHARED_SLICE_SHA = "([0-9a-f]{64})"$', re.MULTILINE)


class TestThreeProductBuild(unittest.TestCase):
    def test_all_products_build_with_executable_bit(self):
        for tool in _TOOL_NAMES:
            output = build.build(tool)
            self.assertTrue(output.is_file(), output)
            self.assertTrue(output.stat().st_mode & 0o111, f"{tool} 应带可执行位")

    def test_shared_slice_sha_identical_across_products(self):
        shas = {}
        for tool in _TOOL_NAMES:
            text = build.output_path(tool).read_text(encoding="utf-8")
            match = _SHA_LINE_RE.search(text)
            self.assertIsNotNone(match, f"{tool} 缺少 SHARED_SLICE_SHA 行")
            shas[tool] = match.group(1)
        self.assertEqual(len(set(shas.values())), 1, shas)
        self.assertEqual(shas["experiencedock"], build.shared_slice_sha())

    def test_cross_product_import_is_zero(self):
        for tool in _TOOL_NAMES:
            text = build.output_path(tool).read_text(encoding="utf-8")
            for other in _TOOL_NAMES:
                if other == tool:
                    continue
                pattern = rf"^(import|from)\s+{other}\b"
                self.assertIsNone(
                    re.search(pattern, text, re.MULTILINE),
                    f"{tool} 不得导入 {other}",
                )

    def test_check_all_exits_zero(self):
        result = subprocess.run(
            [
                sys.executable,
                str(_REPO_ROOT / "scripts" / "build.py"),
                "--tool",
                "all",
                "--check",
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_stub_cli_no_args_exits_usage_error(self):
        cli = _REPO_ROOT / "scripts" / "experiencedock.py"
        result = subprocess.run(
            [sys.executable, str(cli)], capture_output=True, text=True
        )
        self.assertEqual(result.returncode, 2)
        self.assertTrue(result.stderr.strip())

    def test_stub_cli_version_prints_name_and_exits_zero(self):
        cli = _REPO_ROOT / "scripts" / "experiencedock.py"
        result = subprocess.run(
            [sys.executable, str(cli), "--version"], capture_output=True, text=True
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("experiencedock", result.stdout)


if __name__ == "__main__":
    unittest.main()

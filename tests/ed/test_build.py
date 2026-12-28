"""experiencedock 构建测试：三产物构建、共享切片 SHA 一致、跨产品零耦合与 CLI 骨架。

被测对象是拼接产物 scripts/<tool>.py（构建产物，gitignore；tests/__init__.py
在分片较新时自动重建，测试不假设产物已提交）。
"""

from __future__ import annotations

import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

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


class TestManifestCompleteness(unittest.TestCase):
    """清单与磁盘 1:1：engine/、hook/、protocols/ 多出或缺失切片均 fail-closed，
    且不覆盖已有产物。"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.shared_dir = root / "shared"
        self.tools_dir = root / "tools"
        self.scripts_dir = root / "scripts"
        self.adapters_dir = root / "adapters"
        self.tool = "topicdock"
        for directory in (
            self.shared_dir, self.tools_dir, self.scripts_dir, self.adapters_dir
        ):
            directory.mkdir(parents=True)
        (self.adapters_dir / "launcher.py").write_text(
            "# external launcher splice\n", encoding="utf-8"
        )
        for name in build._SHARED_MANIFEST:
            (self.shared_dir / name).write_text(
                f"# shared {name}\n", encoding="utf-8"
            )
        self.engine_dir = self.tools_dir / self.tool / "engine"
        self.engine_dir.mkdir(parents=True)
        for name in build._TOOL_MANIFESTS[self.tool]:
            (self.engine_dir / name).write_text(
                f"# engine {name}\n", encoding="utf-8"
            )
        self.hook_dir = self.tools_dir / self.tool / "hook"
        self.hook_dir.mkdir(parents=True)
        for name in build._HOOK_MANIFEST:
            (self.hook_dir / name).write_text(
                f"# hook {name}\n", encoding="utf-8"
            )
        self.protocols_dir = self.tools_dir / self.tool / "protocols"
        self.protocols_dir.mkdir(parents=True)
        declared = set()
        for splices in build._ENGINE_PROTOCOL_SPLICES.values():
            declared.update(proto for proto, _anchor in splices)
        if self.tool == build._HOOK_TOOL:
            declared.update(build._HOOK_PROTOCOL_SPLICES)
        for name in sorted(declared):
            (self.protocols_dir / name).write_text(
                f"# protocol {name}\n", encoding="utf-8"
            )
        self.output = self.scripts_dir / f"{self.tool}.py"
        self.output.write_bytes(b"existing output\n")
        self.hook_output = self.scripts_dir / build._HOOK_OUTPUT_NAME
        patcher = mock.patch.multiple(
            build,
            _SHARED_DIR=self.shared_dir,
            _TOOLS_DIR=self.tools_dir,
            _SCRIPTS_DIR=self.scripts_dir,
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _assert_both_modes_fail(self):
        with self.assertRaises(SystemExit) as ctx:
            build.build(self.tool)
        self.assertNotEqual(ctx.exception.code, 0)
        self.assertEqual(
            self.output.read_bytes(), b"existing output\n", "失败时不得覆盖已有产物"
        )
        message = str(ctx.exception)
        with self.assertRaises(SystemExit) as check_ctx:
            build.build(self.tool, check=True)
        self.assertNotEqual(check_ctx.exception.code, 0)
        self.assertEqual(
            self.output.read_bytes(), b"existing output\n", "check 失败不得改写产物"
        )
        return message, str(check_ctx.exception)

    def test_unlisted_engine_file_fails_build_and_check(self):
        (self.engine_dir / "zz_extra.py").write_text("# stray\n", encoding="utf-8")
        message, check_message = self._assert_both_modes_fail()
        for text in (message, check_message):
            self.assertIn(str(self.engine_dir), text)
            self.assertIn("未列入清单", text)
            self.assertIn("zz_extra.py", text)

    def test_missing_engine_file_fails_build_and_check(self):
        (self.engine_dir / "store.py").unlink()
        message, check_message = self._assert_both_modes_fail()
        for text in (message, check_message):
            self.assertIn(str(self.engine_dir), text)
            self.assertIn("磁盘缺失", text)
            self.assertIn("store.py", text)

    def test_unlisted_shared_file_fails_build_and_check(self):
        (self.shared_dir / "zz_extra.py").write_text("# stray\n", encoding="utf-8")
        message, check_message = self._assert_both_modes_fail()
        for text in (message, check_message):
            self.assertIn(str(self.shared_dir), text)
            self.assertIn("未列入清单", text)
            self.assertIn("zz_extra.py", text)

    def test_duplicate_manifest_entry_fails_build_and_check(self):
        duplicated_manifest = build._TOOL_MANIFESTS[self.tool] + ("store.py",)
        with mock.patch.dict(
            build._TOOL_MANIFESTS, {self.tool: duplicated_manifest}
        ):
            message, check_message = self._assert_both_modes_fail()
        for text in (message, check_message):
            self.assertIn(str(self.engine_dir), text)
            self.assertIn("重复", text)
            self.assertIn("store.py", text)

    def test_unlisted_hook_file_fails_build_and_check(self):
        (self.hook_dir / "zz_extra.py").write_text("# stray\n", encoding="utf-8")
        message, check_message = self._assert_both_modes_fail()
        for text in (message, check_message):
            self.assertIn(str(self.hook_dir), text)
            self.assertIn("未列入清单", text)
            self.assertIn("zz_extra.py", text)
        self.assertFalse(self.hook_output.exists(), "失败时不得写出 hook 产物")

    def test_missing_hook_file_fails_build_and_check(self):
        (self.hook_dir / "guard_kernel.py").unlink()
        message, check_message = self._assert_both_modes_fail()
        for text in (message, check_message):
            self.assertIn(str(self.hook_dir), text)
            self.assertIn("磁盘缺失", text)
            self.assertIn("guard_kernel.py", text)
        self.assertFalse(self.hook_output.exists())

    def test_unlisted_protocol_file_fails_build_and_check(self):
        (self.protocols_dir / "zz_extra.py").write_text("# stray\n", encoding="utf-8")
        message, check_message = self._assert_both_modes_fail()
        for text in (message, check_message):
            self.assertIn(str(self.protocols_dir), text)
            self.assertIn("未列入清单", text)
            self.assertIn("zz_extra.py", text)

    def test_missing_protocol_file_fails_build_and_check(self):
        (self.protocols_dir / "host_env.py").unlink()
        message, check_message = self._assert_both_modes_fail()
        for text in (message, check_message):
            self.assertIn(str(self.protocols_dir), text)
            self.assertIn("磁盘缺失", text)
            self.assertIn("host_env.py", text)

    def test_hook_syntax_error_fails_before_replacing_either_artifact(self):
        (self.hook_dir / "guard_kernel.py").write_text(
            "def broken(:\n", encoding="utf-8"
        )
        with self.assertRaises(SyntaxError):
            build.build(self.tool)
        self.assertEqual(
            self.output.read_bytes(),
            b"existing output\n",
            "hook 语法错误不得替换已有引擎产物",
        )
        self.assertFalse(self.hook_output.exists(), "语法错误不得写出 hook 产物")

    def test_check_fails_when_hook_output_missing(self):
        build.build(self.tool)
        build.build(self.tool, check=True)
        self.assertTrue(self.hook_output.is_file())
        self.hook_output.unlink()
        with self.assertRaises(SystemExit) as ctx:
            build.build(self.tool, check=True)
        self.assertEqual(ctx.exception.code, 1)

    def test_unrelated_adapters_file_does_not_fail_build(self):
        (self.adapters_dir / "new_adapter.py").write_text(
            "# unrelated\n", encoding="utf-8"
        )
        output = build.build(self.tool)
        self.assertTrue(output.is_file(), output)
        self.assertTrue(self.hook_output.is_file(), self.hook_output)
        build.build(self.tool, check=True)


if __name__ == "__main__":
    unittest.main()

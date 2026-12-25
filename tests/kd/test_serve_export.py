"""KnowledgeDock M9 `knowledgedock serve` + `knowledgedock export` 测试（隔离 HOME/cwd/env）。

覆盖：AC12 矩阵（默认绑定 127.0.0.1、Host 头白名单 403、0 CORS 头、路径穿越
403/404、`assets/media/**` CSP + nosniff、`/api/search` FTS5 JSON）、`--lan`
横幅与 LAN-IP 白名单、请求级漂移追赶（外部编辑后下一请求即刷新）、E1 单文件
书籍导出（SVG/栅格一律 script-inert data URI `<img>`、无原始资产 `<svg>`、
>2 MB 告警、阅读序导航、0 `fetch(`/storage/module）、`--site` 可移植目录、
`--zip` SSOT 备份 + manifest-sha256 校验（不含 `.kd/`）、退出码（未知书 5、
互斥误用 2、未初始化 3、无 bulk import 命令）。

所有 socket 测试只用本机回环临时端口（`--port 0`），不访问外部网络；每个测试
隔离 HOME / cwd / KNOWLEDGEDOCK_DIR，收尾断言真实 HOME 顶层条目无变更。
"""

from __future__ import annotations

import base64
import builtins
import contextlib
import hashlib
import http.client
import io
import json
import os
import re
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.parse
import zipfile
from pathlib import Path
from unittest import mock

import knowledgedock as kd

_REAL_HOME = Path.home()

CAPTURE_ID_1 = "20261221-101500-ab12"


# ---- fixture builders ----


def make_doc_text(
    *,
    k_uid="k-uid-1",
    title="测试标题",
    category="python",
    tags=("alpha", "beta"),
    summary="一句话摘要",
    valid_for="通用",
    status="curated",
    updated_at="2026-12-22",
    legacy=None,
    body="正文第一段。",
):
    lines = ["---", f"k_uid: {k_uid}", f"title: {title}", "tags:"]
    lines.extend(f"  - {tag}" for tag in tags)
    lines.extend(
        [
            f"category: {category}",
            f"summary: {summary}",
            f"valid_for: {valid_for}",
            f"status: {status}",
            f"updated_at: {updated_at}",
        ]
    )
    if legacy:
        lines.append(
            "legacy_slugs: [" + ", ".join(f'"{slug}"' for slug in legacy) + "]"
        )
    lines.extend(["---", "", body])
    return "\n".join(lines)


def make_book_text(
    *,
    book_id="bk",
    title="测试书",
    category="python",
    summary="一本测试书",
    updated_at="2026-12-22",
    entries=(("doc-a", "", "第一章", ""),),
    intro="这是导言。",
):
    lines = [
        "---",
        f"book_id: {book_id}",
        f"title: {title}",
        f"category: {category}",
        f"summary: {summary}",
        f"updated_at: {updated_at}",
        "---",
        "",
        intro,
        "",
        "## 阅读目录",
        "",
    ]
    for ordinal, (slug, heading, display, gloss) in enumerate(entries, 1):
        target = slug
        if heading:
            target += f"#{heading}"
        if display:
            target += f"|{display}"
        line = f"{ordinal}. [[{target}]]"
        if gloss:
            line += f" — {gloss}"
        lines.append(line)
    return "\n".join(lines) + "\n"


def make_capture_text(
    *,
    captured_at="2026-12-22T10:15:00",
    target_slug="doc-a",
    target_k_uid="k-uid-doc-a",
    source_hint="聊天记录",
    core="核心内容",
    examples="示例段落",
    confusion="困惑点",
):
    return "\n".join(
        [
            "---",
            f"captured_at: {captured_at}",
            f"target_slug: {target_slug}",
            f"target_k_uid: {target_k_uid}",
            f"source_hint: {source_hint}",
            "---",
            "",
            "## Core",
            "",
            core,
            "",
            "## Examples",
            "",
            examples,
            "",
            "## Confusion",
            "",
            confusion,
            "",
        ]
    )


# ---- loopback HTTP / 子进程 serve 辅助 ----


def http_request(port, method, path, host=None):
    """对 127.0.0.1:<port> 发单次请求；host 给定则显式只发该 Host 头。"""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        if host is None:
            conn.request(method, path)
        else:
            conn.putrequest(method, path, skip_host=True)
            conn.putheader("Host", host)
            conn.endheaders()
        resp = conn.getresponse()
        body = resp.read()
        headers = resp.getheaders()
        return resp.status, headers, body
    finally:
        conn.close()


def header_value(headers, name):
    target = name.lower()
    for key, value in headers:
        if key.lower() == target:
            return value
    return None


def cors_header_names(headers):
    return [key for key, _value in headers if key.lower().startswith("access-control-")]


def raw_http_request(port, request_bytes, timeout=10.0):
    """原始 socket 请求（用于重复 Host 等 http.client 不便构造的线格式）。"""
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sock:
        sock.sendall(request_bytes)
        chunks = []
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
    return b"".join(chunks)


def parse_raw_response(data):
    head, _sep, body = data.partition(b"\r\n\r\n")
    lines = head.decode("iso-8859-1").split("\r\n")
    status = int(lines[0].split(" ", 2)[1])
    headers = []
    for line in lines[1:]:
        if ":" in line:
            name, _, value = line.partition(":")
            headers.append((name.strip(), value.strip()))
    return status, headers, body


class _ServeProcess:
    """`knowledgedock serve --json` 子进程句柄（原始管道读写，select 控时）。"""

    def __init__(self, proc):
        self.proc = proc
        self.stdout_buf = bytearray()
        self.stderr_buf = bytearray()
        self.start_payload = None
        self.port = None

    def _fd(self, which):
        return (
            self.proc.stdout.fileno()
            if which == "out"
            else self.proc.stderr.fileno()
        )

    def _pump(self, which, timeout):
        fd = self._fd(which)
        ready, _, _ = select.select([fd], [], [], timeout)
        if not ready:
            return False
        chunk = os.read(fd, 65536)
        if not chunk:
            return False
        buf = self.stdout_buf if which == "out" else self.stderr_buf
        buf.extend(chunk)
        return True

    def read_stdout_line(self, timeout=15.0):
        deadline = time.monotonic() + timeout
        while b"\n" not in self.stdout_buf:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            if not self._pump("out", remaining):
                return None
        index = self.stdout_buf.index(b"\n")
        line = bytes(self.stdout_buf[: index + 1])
        del self.stdout_buf[: index + 1]
        return line

    def drain_stderr(self, timeout=0.6):
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if not self._pump("err", min(remaining, 0.05)):
                break
        return self.stderr_buf.decode("utf-8", "replace")

    def stderr_text(self):
        return self.stderr_buf.decode("utf-8", "replace")

    def stop(self, timeout=10.0):
        if self.proc.poll() is None:
            self.proc.send_signal(signal.SIGINT)
            try:
                self.proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=timeout)
        for which in ("out", "err"):
            while self._pump(which, 0.05):
                pass
        self._close_pipes()
        return self.proc.returncode

    def _close_pipes(self):
        for stream in (self.proc.stdout, self.proc.stderr):
            try:
                if stream is not None:
                    stream.close()
            except OSError:
                pass

    def kill(self):
        if self.proc.poll() is None:
            self.proc.kill()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        self._close_pipes()


class KdServeExportTestCase(unittest.TestCase):
    """隔离 HOME / cwd / env，收尾终止子进程并断言真实 HOME 无变更。"""

    def setUp(self) -> None:
        self._real_home_entries = sorted(os.listdir(_REAL_HOME))
        self._real_had_kd = (_REAL_HOME / ".knowledgedock").exists()
        self._real_had_agents = (_REAL_HOME / ".agents").exists()
        self._orig_cwd = os.getcwd()
        self._orig_home = os.environ.get("HOME")
        self._orig_env_store = os.environ.pop(kd.KD_ENV_STORE_DIR, None)
        self._procs = []
        self.tmp_root = Path(
            tempfile.mkdtemp(prefix="knowledgedock-kd-serve-export-")
        ).resolve()
        self.home_dir = self.tmp_root / "home"
        self.home_dir.mkdir()
        self.workspace_dir = self.tmp_root / "workspace"
        self.workspace_dir.mkdir()
        self.inputs_dir = self.tmp_root / "inputs"
        self.inputs_dir.mkdir()
        os.environ["HOME"] = str(self.home_dir)
        os.chdir(self.workspace_dir)
        self.addCleanup(self._restore)

    def _restore(self) -> None:
        for handle in self._procs:
            try:
                handle.kill()
            except Exception:
                pass
        os.chdir(self._orig_cwd)
        if self._orig_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = self._orig_home
        if self._orig_env_store is None:
            os.environ.pop(kd.KD_ENV_STORE_DIR, None)
        else:
            os.environ[kd.KD_ENV_STORE_DIR] = self._orig_env_store
        shutil.rmtree(self.tmp_root, ignore_errors=True)
        self.assertEqual(sorted(os.listdir(_REAL_HOME)), self._real_home_entries)
        self.assertEqual((_REAL_HOME / ".knowledgedock").exists(), self._real_had_kd)
        self.assertEqual((_REAL_HOME / ".agents").exists(), self._real_had_agents)

    # ---- 运行与构造辅助 ----

    def run_main(self, argv):
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                code = kd.main(list(argv))
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 1
        return code, buf.getvalue()

    def run_json(self, argv, expected_code=0):
        code, out = self.run_main(argv)
        self.assertEqual(code, expected_code, out)
        try:
            payload = json.loads(out)
        except ValueError:
            self.fail(f"输出不是合法 JSON: {out!r}")
        self.assertEqual(payload.get("schema_version"), 1, out)
        return payload

    def make_store(self):
        store, _created = kd.initialize_store(
            self.workspace_dir / kd.KD_STORE_DIRNAME
        )
        return store

    def write_doc(self, store, slug, **kwargs):
        kwargs.setdefault("k_uid", f"k-uid-{slug}")
        path = store.docs_dir / f"{slug}.md"
        path.write_text(make_doc_text(**kwargs), encoding="utf-8")
        return path

    def write_book(self, store, book_id="bk", **kwargs):
        path = store.books_dir / f"{book_id}.md"
        path.write_text(make_book_text(book_id=book_id, **kwargs), encoding="utf-8")
        return path

    def write_capture(self, store, slug, capture_id=CAPTURE_ID_1, **kwargs):
        slug_dir = store.captures_dir / slug
        slug_dir.mkdir(parents=True, exist_ok=True)
        path = slug_dir / f"{capture_id}.md"
        kwargs.setdefault("target_slug", slug)
        kwargs.setdefault("target_k_uid", f"k-uid-{slug}")
        path.write_text(make_capture_text(**kwargs), encoding="utf-8")
        return path

    def write_asset(self, store, relpath, data: bytes):
        path = store.root / relpath
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def start_serve(self, store, *extra_args):
        env = dict(os.environ)
        env["HOME"] = str(self.home_dir)
        env.pop(kd.KD_ENV_STORE_DIR, None)
        cmd = [
            sys.executable,
            str(Path(kd.__file__).resolve()),
            "serve",
            "--port",
            "0",
            "--json",
            "--store-dir",
            str(store.root),
            *extra_args,
        ]
        proc = subprocess.Popen(
            cmd,
            cwd=str(self.workspace_dir),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
        handle = _ServeProcess(proc)
        self._procs.append(handle)
        line = handle.read_stdout_line(timeout=20.0)
        if not line:
            handle.kill()
            self.fail(
                "knowledgedock serve 未在限时内报告监听地址; stderr="
                + repr(handle.stderr_text())
            )
        payload = json.loads(line.decode("utf-8"))
        self.assertEqual(payload.get("schema_version"), 1, payload)
        self.assertEqual(payload.get("status"), "OK", payload)
        handle.start_payload = payload
        handle.port = int(payload["port"])
        return handle


# ---- AC12 静态根约束 / 白名单单元测试（无 socket） ----


class TestServeSecurityUnits(KdServeExportTestCase):
    def test_host_allowlist_unit(self):
        allow = kd._kd_host_allowed
        for good in (
            "localhost",
            "localhost:8765",
            "127.0.0.1",
            "127.0.0.1:8765",
            "[::1]",
            "[::1]:8765",
        ):
            self.assertTrue(allow(good), good)
        for bad in (
            "evil.example",
            "evil.example:8765",
            "localhost.evil.com",
            "127.0.0.1.evil.com",
            "127.0.0.1@evil.com",
            "localhost/path",
            "localhost evil",
            "",
            None,
            "192.168.1.50:8765",
        ):
            self.assertFalse(allow(bad), repr(bad))
        self.assertTrue(allow("192.168.1.50:8765", ("192.168.1.50",)))
        self.assertTrue(allow("192.168.1.50", ("192.168.1.50",)))
        self.assertFalse(allow("192.168.1.51", ("192.168.1.50",)))
        self.assertFalse(allow("evil.example", ("192.168.1.50",)))

    def test_static_target_confinement_and_media_flag(self):
        site = self.tmp_root / "site"
        (site / "docs").mkdir(parents=True)
        (site / "assets" / "media" / "doc-a").mkdir(parents=True)
        (site / "index.html").write_text("<html>index</html>", encoding="utf-8")
        (site / "docs" / "a.html").write_text("<html>a</html>", encoding="utf-8")
        svg = site / "assets" / "media" / "doc-a" / "x.svg"
        svg.write_text("<svg></svg>", encoding="utf-8")
        secret = self.tmp_root / "secret.txt"
        secret.write_text("TOP-SECRET", encoding="utf-8")
        os.symlink(str(secret), str(site / "escape.txt"))

        status, target, media = kd._kd_serve_static_target(site, "/")
        self.assertEqual(status, "ok")
        self.assertEqual(target, (site / "index.html").resolve())
        self.assertFalse(media)
        status, target, media = kd._kd_serve_static_target(site, "/docs/a.html")
        self.assertEqual((status, media), ("ok", False))
        self.assertEqual(target, (site / "docs" / "a.html").resolve())
        status, target, media = kd._kd_serve_static_target(
            site, "/assets/media/doc-a/x.svg"
        )
        self.assertEqual((status, media), ("ok", True))
        self.assertEqual(target, svg.resolve())

        for bad_path in (
            "/../secret.txt",
            "/%2e%2e/secret.txt",
            "/assets/../../secret.txt",
            "/..%2fdocs%2fa.html",
            "/%2e%2e/.kd/knowledgedock.db",
            "/assets/media/%2e%2e/%2e%2e/secret.txt",
            "//etc/passwd",
            "/./docs/a.html",
            "/escape.txt",
            "http://127.0.0.1/",
        ):
            status, target, _media = kd._kd_serve_static_target(site, bad_path)
            self.assertEqual(status, "forbidden", bad_path)
            self.assertIsNone(target, bad_path)

        status, _target, _media = kd._kd_serve_static_target(site, "/%ff")
        self.assertEqual(status, "bad")
        for missing in ("/missing.html", "/docs/", "/docs"):
            status, _target, _media = kd._kd_serve_static_target(site, missing)
            self.assertEqual(status, "not_found", missing)

    def test_default_bind_address_is_loopback(self):
        store = self.make_store()
        server = kd._kd_build_serve_server(store, kd.KD_SERVE_DEFAULT_HOST, 0, ())
        try:
            self.assertEqual(server.server_address[0], "127.0.0.1")
            self.assertGreater(server.server_address[1], 0)
        finally:
            server.server_close()
        lan_server = kd._kd_build_serve_server(
            store, kd.KD_SERVE_LAN_HOST, 0, ("192.168.1.50",)
        )
        try:
            self.assertEqual(lan_server.server_address[0], "0.0.0.0")
            self.assertEqual(lan_server.kd_lan_ips, ("192.168.1.50",))
        finally:
            lan_server.server_close()


# ---- AC12 真实回环 socket 矩阵 ----


class TestServeSecurityMatrix(KdServeExportTestCase):
    SVG_BYTES = (
        b'<svg xmlns="http://www.w3.org/2000/svg">'
        b"<script>alert('xss')</script>"
        b'<rect width="10" height="10"/></svg>'
    )

    def build_store(self):
        store = self.make_store()
        self.write_asset(store, "assets/doc-a/x.svg", self.SVG_BYTES)
        self.write_doc(
            store,
            "doc-a",
            title="知识图谱入门",
            summary="向量检索与知识图谱",
            body=(
                "知识图谱与向量检索是第一章正文。\n\n"
                "![图示](assets/doc-a/x.svg)\n"
            ),
        )
        return store

    def test_ac12_default_bind_host_allowlist_and_zero_cors(self):
        store = self.build_store()
        handle = self.start_serve(store)
        payload = handle.start_payload
        self.assertEqual(payload["host"], "127.0.0.1")
        self.assertFalse(payload["lan"])
        self.assertEqual(payload["lan_ips"], [])
        self.assertEqual(payload["port"], handle.port)
        self.assertTrue(
            payload["url"].startswith(f"http://127.0.0.1:{handle.port}/"), payload
        )

        status, headers, body = http_request(handle.port, "GET", "/")
        self.assertEqual(status, 200, body[:200])
        self.assertIn(b"KnowledgeDock", body)
        self.assertEqual(cors_header_names(headers), [])

        status, headers, body = http_request(handle.port, "GET", "/docs/doc-a.html")
        self.assertEqual(status, 200)
        self.assertIn("知识图谱入门".encode("utf-8"), body)
        self.assertEqual(cors_header_names(headers), [])

        # 默认（含端口）Host 放行；DNS rebinding / 陌生 Host 一律 403
        for good_host in (
            f"127.0.0.1:{handle.port}",
            f"localhost:{handle.port}",
            "localhost",
            f"[::1]:{handle.port}",
        ):
            status, headers, _body = http_request(
                handle.port, "GET", "/", host=good_host
            )
            self.assertEqual(status, 200, good_host)
            self.assertEqual(cors_header_names(headers), [], good_host)
        for bad_host in (
            "evil.example",
            f"evil.example:{handle.port}",
            f"127.0.0.1.evil.com:{handle.port}",
            f"localhost.evil.com:{handle.port}",
            "192.168.1.50:8765",
        ):
            status, headers, _body = http_request(
                handle.port, "GET", "/", host=bad_host
            )
            self.assertEqual(status, 403, bad_host)
            self.assertEqual(cors_header_names(headers), [], bad_host)
        status, _headers, _body = http_request(
            handle.port, "GET", "/api/search?q=x", host="evil.example"
        )
        self.assertEqual(status, 403)

        # 缺失 Host 头也 fail closed
        conn = http.client.HTTPConnection("127.0.0.1", handle.port, timeout=10)
        try:
            conn.putrequest("GET", "/", skip_host=True)
            conn.endheaders()
            resp = conn.getresponse()
            self.assertEqual(resp.status, 403)
            resp.read()
        finally:
            conn.close()

        self.assertEqual(handle.stop(), 0)
        self.assertEqual(bytes(handle.stdout_buf), b"")
        self.assertNotIn("Traceback", handle.stderr_text())

    def test_ac12_path_confinement_blocks_traversal_and_ssot(self):
        store = self.build_store()
        handle = self.start_serve(store)
        traversal_paths = (
            "/../docs/doc-a.md",
            "/../.kd/knowledgedock.db",
            "/%2e%2e/docs/doc-a.md",
            "/%2e%2e/.kd/knowledgedock.db",
            "/%2e%2e%2f.kd%2fknowledgedock.db",
            "/assets/../../.kd/knowledgedock.db",
            "/assets/media/%2e%2e/%2e%2e/docs/doc-a.md",
            "//etc/passwd",
        )
        for path in traversal_paths:
            status, headers, body = http_request(handle.port, "GET", path)
            self.assertIn(status, (403, 404), f"{path} -> {status}")
            self.assertNotIn(b"k_uid", body, path)
            self.assertNotIn(b"SQLite format 3", body, path)
            self.assertNotIn(b"root:", body, path)
            self.assertEqual(cors_header_names(headers), [], path)
        # 站点根之外的真实源文件（docs/*.md）不经静态服务暴露
        status, _headers, body = http_request(handle.port, "GET", "/docs/doc-a.md")
        self.assertEqual(status, 404)
        self.assertNotIn(b"k_uid", body)
        self.assertEqual(handle.stop(), 0)

    def test_ac12_media_csp_and_api_search_json(self):
        store = self.build_store()
        handle = self.start_serve(store)

        status, headers, body = http_request(
            handle.port, "GET", "/assets/media/doc-a/x.svg"
        )
        self.assertEqual(status, 200)
        self.assertEqual(
            header_value(headers, "Content-Security-Policy"),
            "sandbox; default-src 'none'",
        )
        self.assertEqual(header_value(headers, "X-Content-Type-Options"), "nosniff")
        self.assertEqual(header_value(headers, "Content-Type"), "image/svg+xml")
        self.assertEqual(body, self.SVG_BYTES)
        self.assertEqual(cors_header_names(headers), [])

        query = urllib.parse.quote("知识图谱")
        status, headers, body = http_request(
            handle.port, "GET", f"/api/search?q={query}"
        )
        self.assertEqual(status, 200, body[:300])
        self.assertEqual(cors_header_names(headers), [])
        self.assertIn("application/json", header_value(headers, "Content-Type"))
        result = json.loads(body.decode("utf-8"))
        self.assertEqual(result["schema_version"], 1)
        self.assertEqual(result["status"], "OK")
        self.assertEqual(result["epistemic_role"], "reference_only")
        self.assertNotIn("store_root", result)
        cards = result["results"]
        self.assertGreaterEqual(len(cards), 1)
        self.assertLessEqual(len(cards), 5)
        card = cards[0]
        for key in (
            "kind",
            "slug",
            "title",
            "category",
            "status",
            "updated_at",
            "valid_for",
            "pending_captures",
            "score",
            "tier",
            "matched_terms",
        ):
            self.assertIn(key, card, result)
        self.assertEqual(card["slug"], "doc-a")

        # 空结果不是错误
        status, _headers, body = http_request(
            handle.port, "GET", "/api/search?q=" + urllib.parse.quote("zzzznope")
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body.decode("utf-8"))["results"], [])

        # 参数错误 / 超长 q / 未知 API 全部 JSON 错误，不崩溃
        status, _headers, body = http_request(handle.port, "GET", "/api/search")
        self.assertEqual(status, 400)
        error = json.loads(body.decode("utf-8"))
        self.assertEqual(error["schema_version"], 1)
        self.assertIn("error", error)
        long_q = urllib.parse.quote("啊" * (kd.KD_SERVE_SEARCH_MAX_Q + 10))
        status, _headers, body = http_request(
            handle.port, "GET", f"/api/search?q={long_q}"
        )
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body.decode("utf-8"))["schema_version"], 1)
        status, _headers, body = http_request(handle.port, "GET", "/api/unknown")
        self.assertEqual(status, 404)
        error = json.loads(body.decode("utf-8"))
        self.assertEqual(error["status"], "NOT_FOUND")
        status, headers, body = http_request(
            handle.port, "POST", "/api/search?q=x"
        )
        self.assertEqual(status, 405)
        self.assertEqual(header_value(headers, "Allow"), "GET, HEAD")
        self.assertEqual(json.loads(body.decode("utf-8"))["schema_version"], 1)
        self.assertEqual(cors_header_names(headers), [])

        # 超过词数上限 → 400；FTS 元字符查询被安全引号包裹、不崩溃
        many_terms = " ".join(
            f"w{i}" for i in range(kd.KD_SERVE_SEARCH_MAX_TERMS + 1)
        )
        status, _headers, body = http_request(
            handle.port,
            "GET",
            "/api/search?q=" + urllib.parse.quote(many_terms),
        )
        self.assertEqual(status, 400)
        error = json.loads(body.decode("utf-8"))
        self.assertEqual(error["schema_version"], 1)
        self.assertIn("error", error)
        for raw_q in ('" OR NEAR("知识" *) --', '"*()', "NEAR(AND OR NOT"):
            status, _headers, body = http_request(
                handle.port, "GET", "/api/search?q=" + urllib.parse.quote(raw_q)
            )
            self.assertEqual(status, 200, raw_q)
            parsed = json.loads(body.decode("utf-8"))
            self.assertEqual(parsed["schema_version"], 1, raw_q)
            self.assertIsInstance(parsed["results"], list, raw_q)

        # 错误之后服务仍然存活
        status, _headers, _body = http_request(handle.port, "GET", "/")
        self.assertEqual(status, 200)
        self.assertEqual(handle.stop(), 0)

    def test_unsupported_methods_all_return_405_json(self):
        store = self.build_store()
        handle = self.start_serve(store)
        port = handle.port
        for method in (
            "POST",
            "PUT",
            "DELETE",
            "PATCH",
            "OPTIONS",
            "TRACE",
            "CONNECT",
            "FOO",
        ):
            raw = (
                f"{method} / HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{port}\r\n"
                "Connection: close\r\n"
                "\r\n"
            ).encode("ascii")
            status, headers, body = parse_raw_response(
                raw_http_request(port, raw)
            )
            self.assertEqual(status, 405, method)
            self.assertEqual(header_value(headers, "Allow"), "GET, HEAD", method)
            self.assertEqual(cors_header_names(headers), [], method)
            self.assertIn(
                "application/json", header_value(headers, "Content-Type"), method
            )
            payload = json.loads(body.decode("utf-8"))
            self.assertEqual(payload["schema_version"], 1, method)
            self.assertEqual(payload["status"], "USAGE_ERROR", method)
        status, _headers, _body = http_request(port, "GET", "/")
        self.assertEqual(status, 200)
        self.assertEqual(handle.stop(), 0)

    def test_duplicate_host_header_rejected(self):
        store = self.build_store()
        handle = self.start_serve(store)
        port = handle.port
        for second_host in (f"127.0.0.1:{port}", "evil.example"):
            raw = (
                "GET / HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{port}\r\n"
                f"Host: {second_host}\r\n"
                "Connection: close\r\n"
                "\r\n"
            ).encode("ascii")
            status, headers, _body = parse_raw_response(
                raw_http_request(port, raw)
            )
            self.assertEqual(status, 403, second_host)
            self.assertEqual(cors_header_names(headers), [])
        self.assertEqual(handle.stop(), 0)

    def test_serve_drift_flush_on_request(self):
        store = self.make_store()
        self.write_doc(store, "doc-a", title="漂移测试", body="初始正文ABC")
        handle = self.start_serve(store)
        status, _headers, body = http_request(handle.port, "GET", "/docs/doc-a.html")
        self.assertEqual(status, 200)
        self.assertIn("初始正文ABC".encode("utf-8"), body)

        # 外部编辑器直接改写源 Markdown（绕过 knowledgedock CLI）
        self.write_doc(store, "doc-a", title="漂移测试", body="外部编辑后的正文XYZ")
        status, _headers, body = http_request(handle.port, "GET", "/docs/doc-a.html")
        self.assertEqual(status, 200)
        self.assertIn("外部编辑后的正文XYZ".encode("utf-8"), body)
        self.assertNotIn("初始正文ABC".encode("utf-8"), body)

        # 外部新建文档 → 下一请求即可访问
        self.write_doc(store, "doc-new", title="新文档", body="新页面内容QQQ")
        status, _headers, body = http_request(handle.port, "GET", "/docs/doc-new.html")
        self.assertEqual(status, 200)
        self.assertIn("新页面内容QQQ".encode("utf-8"), body)
        self.assertEqual(handle.stop(), 0)

    def test_lan_bind_banner_and_allowlist(self):
        store = self.build_store()
        handle = self.start_serve(store, "--lan")
        payload = handle.start_payload
        self.assertEqual(payload["host"], "0.0.0.0")
        self.assertTrue(payload["lan"])
        self.assertIsInstance(payload["lan_ips"], list)
        self.assertGreater(payload["port"], 0)
        banner = handle.drain_stderr()
        self.assertIn("0.0.0.0", banner)
        self.assertIn("lan", banner.lower())
        self.assertIn("Host", banner)

        port = handle.port
        for good_host in (f"127.0.0.1:{port}", f"localhost:{port}"):
            status, _headers, _body = http_request(port, "GET", "/", host=good_host)
            self.assertEqual(status, 200, good_host)
        status, _headers, _body = http_request(
            port, "GET", "/", host="evil.example"
        )
        self.assertEqual(status, 403)
        status, _headers, _body = http_request(
            port, "GET", "/", host=f"203.0.113.9:{port}"
        )
        self.assertEqual(status, 403)
        if payload["lan_ips"]:
            lan_host = f"{payload['lan_ips'][0]}:{port}"
            status, _headers, _body = http_request(
                port, "GET", "/", host=lan_host
            )
            self.assertEqual(status, 200, lan_host)
        self.assertEqual(handle.stop(), 0)


# ---- E1 / --site / --zip 导出 ----


class TestExportBookE1(KdServeExportTestCase):
    SVG_BYTES = (
        b'<svg xmlns="http://www.w3.org/2000/svg">'
        b"<script>alert('xss')</script>"
        b'<foreignObject><body onload="alert(1)"></body></foreignObject>'
        b'<rect width="10" height="10"/></svg>'
    )
    PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00\x01\x02\x03" * 8

    def build_store(self, png_bytes=None):
        store = self.make_store()
        self.write_asset(store, "assets/doc-a/diagram.svg", self.SVG_BYTES)
        self.write_asset(
            store, "assets/doc-a/pixel.png", png_bytes or self.PNG_BYTES
        )
        self.write_doc(
            store,
            "doc-a",
            title="第一章 知识图谱",
            body=(
                "第一章正文内容。\n\n"
                "![架构图](assets/doc-a/diagram.svg)\n\n"
                "![像素图](assets/doc-a/pixel.png)\n\n"
                "参考 [[doc-b]]。"
            ),
        )
        self.write_doc(
            store,
            "doc-b",
            title="第二章 向量检索",
            body="第二章正文内容 <script>alert(9)</script>",
        )
        self.write_book(
            store,
            "bk",
            title="知识书",
            summary="一本书",
            entries=(
                ("doc-a", "", "第一章", "图谱"),
                ("doc-b", "", "第二章", ""),
            ),
        )
        return store

    def _scan_static_safety(self, text, expect_mermaid_svg=False):
        self.assertNotIn("<script", text.lower())
        self.assertNotIn("<iframe", text.lower())
        self.assertNotIn("alert('xss')", text)
        self.assertNotIn("alert(1)", text)
        self.assertNotIn("onload=", text.lower())
        self.assertNotIn("<foreignobject", text.lower())
        if not expect_mermaid_svg:
            self.assertEqual(text.lower().count("<svg"), 0)
        self.assertNotIn("fetch(", text)
        self.assertNotIn("sessionStorage", text)
        self.assertNotIn("localStorage", text)
        self.assertNotIn('type="module"', text)
        self.assertNotIn("javascript:", text.lower())
        for tag in re.findall(r"<[^>]+>", text):
            self.assertIsNone(
                re.search(r"\son[a-z]+\s*=", tag, re.IGNORECASE),
                f"unexpected inline handler in {tag!r}",
            )
        for name, value in re.findall(r'(href|src)="([^"]*)"', text):
            lowered = value.strip().lower()
            if name == "src" and lowered.startswith("data:image/"):
                continue
            self.assertFalse(
                lowered.startswith(("javascript:", "data:", "vbscript:")),
                f"blocked URL emitted: {value!r}",
            )

    def test_e1_book_export_inert_data_uri_and_navigation(self):
        store = self.build_store()
        out = self.tmp_root / "out" / "book.html"
        payload = self.run_json(
            [
                "export",
                "--book",
                "bk",
                "--out",
                str(out),
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(payload["mode"], "book")
        self.assertEqual(payload["book_id"], "bk")
        self.assertEqual(payload["chapters"], 2)
        self.assertEqual(payload["images_embedded"], 2)
        self.assertEqual(payload["path"], str(out.resolve()))
        self.assertEqual(payload["bytes"], out.stat().st_size)
        self.assertEqual(payload["warnings"], [])

        text = out.read_text(encoding="utf-8")
        self._scan_static_safety(text)
        # 外部资产 SVG 的原始 XML/脚本从未进入 HTML；以 base64 data URI <img> 嵌入
        self.assertIn("data:image/svg+xml;base64,", text)
        self.assertIn(
            base64.b64encode(self.SVG_BYTES).decode("ascii"), text
        )
        self.assertIn("data:image/png;base64,", text)
        self.assertIn(
            base64.b64encode(self.PNG_BYTES).decode("ascii"), text
        )
        img_tags = re.findall(r'<img class="kd-image" src="([^"]*)"', text)
        self.assertEqual(len(img_tags), 2)
        for src in img_tags:
            self.assertTrue(src.startswith("data:image/"), src)

        # 阅读序导航 + 章节锚点 + 转义默认
        self.assertIn('<nav class="kd-book-nav">', text)
        self.assertIn('href="#doc-a"', text)
        self.assertIn('href="#doc-b"', text)
        self.assertIn('id="doc-a"', text)
        self.assertIn('id="doc-b"', text)
        self.assertIn("知识书", text)
        self.assertIn("第一章 知识图谱", text)
        self.assertIn("第二章 向量检索", text)
        self.assertIn("第一章正文内容", text)
        self.assertIn("&lt;script&gt;alert(9)&lt;/script&gt;", text)
        # 书内 WikiLink 改为本文件锚点
        self.assertNotIn('href="docs/doc-b.html"', text)

    def test_e1_link_policy_headings_mermaid_and_out_of_book(self):
        store = self.make_store()
        self.write_doc(store, "doc-outside", title="书外文档", body="书外正文")
        self.write_doc(
            store,
            "doc-a",
            title="第一章",
            body=(
                "## 小节\n\n甲小节。\n\n"
                "章节链接 [[doc-b#结语要点]]，书外链接 [[doc-outside]]。\n\n"
                "```mermaid\n"
                "flowchart LR\n"
                '  A["入口 [[doc-b]]"] --> B["终点"]\n'
                '  B --> C["外部 [[doc-outside]]"]\n'
                "```\n\n"
                "## 细节小节\n\n细节内容。\n"
            ),
        )
        self.write_doc(
            store,
            "doc-b",
            title="第二章",
            body="## 结语要点\n\n结语内容。\n\n## 小节\n\n乙小节。\n",
        )
        self.write_book(
            store,
            "bk",
            title="链接策略书",
            entries=(
                ("doc-a", "", "第一章", ""),
                ("doc-b", "结语要点", "第二章", ""),
            ),
        )
        out = self.tmp_root / "out" / "links.html"
        payload = self.run_json(
            [
                "export",
                "--book",
                "bk",
                "--out",
                str(out),
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(payload["chapters"], 2)
        text = out.read_text(encoding="utf-8")
        self._scan_static_safety(text, expect_mermaid_svg=True)

        # 章内限定标题 id：同名标题跨章不冲突；标题片段保留为 #h:<slug>:<anchor>
        self.assertIn('id="h:doc-a:小节"', text)
        self.assertIn('id="h:doc-b:小节"', text)
        self.assertIn('id="h:doc-b:结语要点"', text)
        self.assertNotIn('id="小节"', text)
        self.assertIn('href="#h:doc-b:结语要点"', text)
        # WikiLink 标题链接 + 目录条目 heading 导航各一处
        self.assertGreaterEqual(text.count('href="#h:doc-b:结语要点"'), 2)
        self.assertIn(
            '<a class="kd-link" href="#h:doc-b:结语要点">第二章</a>', text
        )
        # Mermaid 可点击节点：书内章节同样重写为页内锚点；书外节点降级为非链接
        self.assertIn('<a class="kd-mermaid-link" href="#doc-b">', text)
        self.assertEqual(text.count('<a class="kd-mermaid-link"'), 1)
        # 书外目标降级为非导航文本，不留任何 docs/*.html 相对死链
        self.assertNotIn('href="docs/', text)
        self.assertNotIn('href="#doc-outside"', text)
        self.assertIn('<span class="kd-dangling">doc-outside</span>', text)

    def test_e1_heading_ids_injective_and_dash_slug_collisions(self):
        # 直接单元：`h:<namespace>:<anchor>` 对含 `--` 的 slug/anchor 仍单射
        html_a, map_a = kd._kd_export_qualify_headings('<h2 id="b--c">t</h2>', "a")
        html_b, map_b = kd._kd_export_qualify_headings(
            '<h2 id="c">t</h2>', "a--b"
        )
        self.assertEqual(map_a, {"b--c": "h:a:b--c"})
        self.assertEqual(map_b, {"c": "h:a--b:c"})
        self.assertNotEqual(map_a["b--c"], map_b["c"])
        self.assertIn('id="h:a:b--c"', html_a)
        self.assertIn('id="h:a--b:c"', html_b)
        inner_html, inner_map = kd._kd_export_qualify_headings(
            '<h2 id="x--y">x</h2><p><a href="#x--y">go</a></p>', "a"
        )
        self.assertEqual(inner_map, {"x--y": "h:a:x--y"})
        self.assertIn('href="#h:a:x--y"', inner_html)

        # 端到端：章节 slug `a--b` 与 `a`+标题 `b` 曾共用 `a--b`；四个 id 必须互异
        store = self.make_store()
        self.write_doc(
            store,
            "a",
            title="甲",
            body="## b\n\n标题 b 内容。\n\n看 [[a--b#c]]。\n",
        )
        self.write_doc(
            store,
            "a--b",
            title="乙",
            body="## c\n\n标题 c 内容。\n\n看 [[a#b]]。\n",
        )
        self.write_book(
            store,
            "bk",
            title="碰撞书",
            entries=(("a", "b", "甲章", ""), ("a--b", "c", "乙章", "")),
        )
        out = self.tmp_root / "out" / "collide.html"
        self.run_json(
            [
                "export",
                "--book",
                "bk",
                "--out",
                str(out),
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        text = out.read_text(encoding="utf-8")
        for expected_id in ("a", "a--b", "h:a:b", "h:a--b:c"):
            self.assertIn(f'id="{expected_id}"', text, expected_id)
        all_ids = re.findall(r'(?<![A-Za-z0-9_-])id="([^"]+)"', text)
        self.assertEqual(len(all_ids), len(set(all_ids)), all_ids)
        # 导航与 WikiLink 都指向正确的章内限定锚点
        self.assertIn(
            '<a class="kd-link" href="#h:a:b">甲章</a>', text
        )
        self.assertIn(
            '<a class="kd-link" href="#h:a--b:c">乙章</a>', text
        )
        self.assertIn('href="#h:a--b:c"', text)
        self.assertIn('href="#h:a:b"', text)

    def test_e1_missing_image_warns_and_places_placeholder(self):
        store = self.make_store()
        self.write_doc(
            store,
            "doc-a",
            title="缺图文档",
            body="缺失图片：\n\n![找不到的图](assets/doc-a/missing.png)\n",
        )
        self.write_book(store, "bk", entries=(("doc-a", "", "第一章", ""),))
        out = self.tmp_root / "out" / "missing.html"
        payload = self.run_json(
            [
                "export",
                "--book",
                "bk",
                "--out",
                str(out),
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(payload["images_embedded"], 0)
        warnings = payload["warnings"]
        self.assertTrue(
            any(
                item.get("code") == "IMAGE_MISSING"
                and "assets/doc-a/missing.png" in item.get("message", "")
                for item in warnings
            ),
            warnings,
        )
        text = out.read_text(encoding="utf-8")
        self.assertIn("kd-export-missing-image", text)
        self.assertIn("找不到的图", text)
        self.assertNotIn('src="assets/media/doc-a/missing.png"', text)
        self.assertNotIn("assets/media/", text)
        # 人类模式同样打印结构化告警
        out_human = self.tmp_root / "out" / "missing-human.html"
        code, human = self.run_main(
            [
                "export",
                "--book",
                "bk",
                "--out",
                str(out_human),
                "--store-dir",
                str(store.root),
            ]
        )
        self.assertEqual(code, 0, human)
        self.assertIn("IMAGE_MISSING", human)

    def test_e1_large_image_warns_but_still_embeds(self):
        huge = b"\x89PNG\r\n\x1a\n" + b"\x00" * (2 * 1024 * 1024 + 10)
        store = self.build_store(png_bytes=huge)
        out = self.tmp_root / "out" / "book-big.html"
        payload = self.run_json(
            [
                "export",
                "--book",
                "bk",
                "--out",
                str(out),
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(payload["images_embedded"], 2)
        warnings = payload.get("warnings") or []
        self.assertTrue(
            any(
                item.get("code") == "IMAGE_TOO_LARGE"
                and "2 MB" in item.get("message", "")
                for item in warnings
            ),
            warnings,
        )
        self.assertEqual(len(warnings), 1)
        text = out.read_text(encoding="utf-8")
        self.assertIn("data:image/png;base64,", text)

    def test_export_errors_usage_and_no_import(self):
        store = self.build_store()
        out = self.tmp_root / "out" / "missing.html"
        payload = self.run_json(
            [
                "export",
                "--book",
                "no-such-book",
                "--out",
                str(out),
                "--store-dir",
                str(store.root),
                "--json",
            ],
            expected_code=5,
        )
        self.assertEqual(payload["status"], "NOT_FOUND")
        self.assertFalse(out.exists())

        # 互斥 flag 误用 / 缺失必选项 → argparse 退出码 2
        store_args = ["--store-dir", str(store.root)]
        for argv in (
            ["export", "--book", "bk", "--site", "--out", "x", *store_args],
            ["export", "--site", "--zip", "--out", "x", *store_args],
            ["export", "--book", "bk", "--zip", "--out", "x", *store_args],
            ["export", "--out", "x", *store_args],
            ["export", "--book", "bk", *store_args],
        ):
            with self.assertRaises(SystemExit):
                with contextlib.redirect_stderr(io.StringIO()):
                    kd.main(argv)
        # 无 bulk import 命令（导出仅备份；导入拒绝）
        with self.assertRaises(SystemExit) as ctx:
            with contextlib.redirect_stderr(io.StringIO()):
                kd.main(["import", "--out", "x"])
        self.assertEqual(ctx.exception.code, 2)

        # 未初始化路径 → 3
        empty = self.tmp_root / "empty-store"
        empty.mkdir()
        payload = self.run_json(
            [
                "export",
                "--zip",
                "--out",
                str(self.tmp_root / "out" / "empty.zip"),
                "--store-dir",
                str(empty),
                "--json",
            ],
            expected_code=3,
        )
        self.assertEqual(payload["status"], "UNINITIALIZED_STORE")
        payload = self.run_json(
            ["serve", "--port", "0", "--store-dir", str(empty), "--json"],
            expected_code=3,
        )
        self.assertEqual(payload["status"], "UNINITIALIZED_STORE")


class TestExportSiteAndZip(KdServeExportTestCase):
    SVG_BYTES = b'<svg xmlns="http://www.w3.org/2000/svg"><rect width="4" height="4"/></svg>'

    def build_store(self):
        store = self.make_store()
        self.write_asset(store, "assets/doc-a/diagram.svg", self.SVG_BYTES)
        self.write_doc(
            store,
            "doc-a",
            title="站点文档",
            body="站点正文 <h1>x</h1>\n\n![图](assets/doc-a/diagram.svg)",
        )
        self.write_doc(store, "doc-b", title="第二篇", body="第二篇正文")
        self.write_book(
            store,
            "bk",
            title="站点书",
            entries=(("doc-a", "", "第一篇", ""), ("doc-b", "", "第二篇", "")),
        )
        self.write_capture(store, "doc-a", core="捕获正文")
        return store

    def test_export_site_copies_browsable_tree_with_flush(self):
        store = self.build_store()
        self.run_json(
            ["index", "--store-dir", str(store.root), "--json"]
        )
        self.assertTrue((store.site_dir / "docs" / "doc-a.html").is_file())
        # 外部编辑后不经 knowledgedock index：--site 须先追赶再复制
        self.write_doc(
            store,
            "doc-a",
            title="站点文档",
            body="外部修改后的站点正文NEW\n\n![图](assets/doc-a/diagram.svg)",
        )
        out_dir = self.tmp_root / "out" / "portable-site"
        payload = self.run_json(
            [
                "export",
                "--site",
                "--out",
                str(out_dir),
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(payload["mode"], "site")
        self.assertEqual(payload["path"], str(out_dir.resolve()))
        self.assertGreaterEqual(payload["files_copied"], 5)
        self.assertNotIn("derived_sync_warning", payload)
        for relpath in (
            "index.html",
            "docs/doc-a.html",
            "books/bk.html",
            "assets/shelf.js",
            "assets/app.js",
            "assets/style.css",
            "assets/media/doc-a/diagram.svg",
        ):
            self.assertTrue((out_dir / relpath).is_file(), relpath)
        self.assertFalse((out_dir / ".kd").exists())
        doc_html = (out_dir / "docs" / "doc-a.html").read_text(encoding="utf-8")
        self.assertIn("站点文档", doc_html)
        self.assertIn("外部修改后的站点正文NEW", doc_html)
        self.assertIn(
            "KnowledgeDock", (out_dir / "index.html").read_text(encoding="utf-8")
        )
        copied = sum(1 for p in out_dir.rglob("*") if p.is_file())
        self.assertEqual(copied, payload["files_copied"])

    def test_export_site_reexport_removes_stale_pages(self):
        store = self.build_store()
        out_dir = self.tmp_root / "out" / "portable-site"
        self.run_json(
            [
                "export",
                "--site",
                "--out",
                str(out_dir),
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertTrue((out_dir / "docs" / "doc-b.html").is_file())
        (out_dir / "stale-marker.html").write_text("stale", encoding="utf-8")

        # 删除源文档后重复导出到同一目标：旧页面与遗留文件都不残留
        (store.docs_dir / "doc-b.md").unlink()
        payload = self.run_json(
            [
                "export",
                "--site",
                "--out",
                str(out_dir),
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(payload["mode"], "site")
        self.assertTrue((out_dir / "docs" / "doc-a.html").is_file())
        self.assertFalse((out_dir / "docs" / "doc-b.html").exists())
        self.assertFalse((out_dir / "stale-marker.html").exists())
        siblings = sorted(path.name for path in out_dir.parent.iterdir())
        self.assertEqual(siblings, [out_dir.name])
        # 目标为文件（非目录）→ exit 7
        not_a_dir = self.tmp_root / "out" / "not-a-dir.txt"
        not_a_dir.write_text("x", encoding="utf-8")
        self.run_json(
            [
                "export",
                "--site",
                "--out",
                str(not_a_dir),
                "--store-dir",
                str(store.root),
                "--json",
            ],
            expected_code=7,
        )

    def test_export_site_rejects_store_and_state_overlaps(self):
        store = self.build_store()
        doc_path = store.docs_dir / "doc-a.md"
        marker_path = store.state_dir / "store.json"
        doc_bytes = doc_path.read_bytes()
        marker_bytes = marker_path.read_bytes()
        overlaps = (
            store.root,
            store.root.parent,
            store.state_dir,
            store.site_dir,
            store.site_dir / "subdir",
            store.state_dir / "undo" / "nested",
        )
        for target in overlaps:
            payload = self.run_json(
                [
                    "export",
                    "--site",
                    "--out",
                    str(target),
                    "--store-dir",
                    str(store.root),
                    "--json",
                ],
                expected_code=7,
            )
            self.assertEqual(payload["status"], "INVALID_INPUT", target)
            # store SSOT 与 .kd 状态均字节保全、未被搬移/删除
            self.assertTrue(store.root.is_dir(), target)
            self.assertEqual(doc_path.read_bytes(), doc_bytes, target)
            self.assertEqual(marker_path.read_bytes(), marker_bytes, target)
            self.assertTrue((store.root / "books" / "bk.md").is_file(), target)
            self.assertTrue(store.state_dir.is_dir(), target)

    def test_export_site_rejects_ssot_directory_overlaps(self):
        store = self.build_store()
        ssot_dirs = (
            store.docs_dir,
            store.books_dir,
            store.captures_dir,
            store.assets_dir,
        )
        snapshots = {}
        for directory in ssot_dirs:
            snapshots[directory] = {
                path: path.read_bytes()
                for path in sorted(directory.rglob("*"))
                if path.is_file()
            }
            self.assertTrue(snapshots[directory], directory)
        root_listing = sorted(path.name for path in store.root.iterdir())
        targets = ssot_dirs + (
            store.docs_dir / "nested" / "export",
            store.assets_dir / "doc-a",
        )
        for target in targets:
            payload = self.run_json(
                [
                    "export",
                    "--site",
                    "--out",
                    str(target),
                    "--store-dir",
                    str(store.root),
                    "--json",
                ],
                expected_code=7,
            )
            self.assertEqual(payload["status"], "INVALID_INPUT", target)
            # 任一 SSOT 目录的文件字节保全，且无备份/暂存残留
            for directory, files in snapshots.items():
                for path, data in files.items():
                    self.assertEqual(path.read_bytes(), data, (target, path))
            self.assertEqual(
                sorted(path.name for path in store.root.iterdir()), root_listing, target
            )
            self.assertFalse(
                any(".kd-export-" in path.name for path in store.root.iterdir()),
                target,
            )
        self.assertFalse((store.docs_dir / "nested").exists())

    def test_export_site_to_sibling_of_store_remains_legal(self):
        store = self.build_store()
        out_dir = store.root.parent / "sibling-site"
        self.run_json(
            [
                "export",
                "--site",
                "--out",
                str(out_dir),
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertTrue((out_dir / "index.html").is_file())

    def test_export_site_install_failure_with_foreign_replacement_keeps_backup(self):
        store = self.build_store()
        out_dir = self.tmp_root / "out" / "portable-site"
        self.run_json(
            [
                "export",
                "--site",
                "--out",
                str(out_dir),
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        (out_dir / "original-marker.html").write_text("ORIGINAL", encoding="utf-8")
        real_rename = os.rename
        calls = {"count": 0}

        def failing_rename(src, dst):
            calls["count"] += 1
            if calls["count"] == 2:  # 第二次 rename = staging → out_dir
                # 另一进程在备份之后重建了非空目标目录，随后安装重命名失败
                os.makedirs(str(out_dir))
                with open(str(out_dir / "foreign.txt"), "w") as handle:
                    handle.write("FOREIGN")
                raise OSError("injected install failure")
            return real_rename(src, dst)

        with mock.patch.object(kd.os, "rename", side_effect=failing_rename):
            with self.assertRaises(OSError):
                kd._kd_export_site(store, out_dir)
        # 外来替换物保留
        self.assertEqual(
            (out_dir / "foreign.txt").read_text(encoding="utf-8"), "FOREIGN"
        )
        # 原输出树的唯一副本保留在隐藏备份路径
        backups = [
            path
            for path in out_dir.parent.iterdir()
            if path.name.startswith(f".{out_dir.name}.kd-export-old-")
        ]
        self.assertEqual(len(backups), 1)
        self.assertEqual(
            (backups[0] / "original-marker.html").read_text(encoding="utf-8"),
            "ORIGINAL",
        )
        self.assertTrue((backups[0] / "index.html").is_file())
        # 无暂存残留
        self.assertEqual(
            [
                path.name
                for path in out_dir.parent.iterdir()
                if "kd-export-staging" in path.name
            ],
            [],
        )

    def test_export_site_staging_ownership_preserves_foreign_dirs(self):
        store = self.build_store()
        out_dir = self.tmp_root / "out" / "portable-site"
        out_dir.parent.mkdir(parents=True, exist_ok=True)
        # 旧命名方案可能撞名的外来哨兵目录绝不能被清理或覆盖
        legacy_like = out_dir.parent / (
            f".{out_dir.name}.kd-export-staging-{os.getpid()}-deadbeef"
        )
        legacy_like.mkdir()
        sentinel = legacy_like / "sentinel.txt"
        sentinel.write_text("FOREIGN", encoding="utf-8")

        recorded = []
        real_mkdtemp = kd.tempfile.mkdtemp

        def recording_mkdtemp(*args, **kwargs):
            path = real_mkdtemp(*args, **kwargs)
            recorded.append((args, kwargs, path))
            return path

        with mock.patch.object(kd.tempfile, "mkdtemp", recording_mkdtemp):
            self.run_json(
                [
                    "export",
                    "--site",
                    "--out",
                    str(out_dir),
                    "--store-dir",
                    str(store.root),
                    "--json",
                ]
            )
        self.assertEqual(len(recorded), 1)
        _args, kwargs, staging_path = recorded[0]
        self.assertEqual(kwargs.get("dir"), str(out_dir.parent))
        self.assertEqual(
            kwargs.get("prefix"), f".{out_dir.name}.kd-export-staging-"
        )
        self.assertTrue(
            Path(staging_path).name.startswith(
                f".{out_dir.name}.kd-export-staging-"
            )
        )
        self.assertNotEqual(Path(staging_path), legacy_like)
        self.assertTrue(sentinel.is_file())
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "FOREIGN")
        self.assertFalse(Path(staging_path).exists())
        self.assertTrue((out_dir / "index.html").is_file())

    def test_export_site_install_interrupt_restores_original_tree(self):
        store = self.build_store()
        out_dir = self.tmp_root / "out" / "portable-site"
        self.run_json(
            [
                "export",
                "--site",
                "--out",
                str(out_dir),
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        marker = out_dir / "original-marker.html"
        marker.write_text("ORIGINAL", encoding="utf-8")
        original_index = (out_dir / "index.html").read_bytes()
        real_rename = os.rename
        calls = {"count": 0}

        def interrupting_rename(src, dst):
            calls["count"] += 1
            if calls["count"] == 2:  # 第二次 rename = staging → out_dir
                raise KeyboardInterrupt("injected install interruption")
            return real_rename(src, dst)

        with mock.patch.object(kd.os, "rename", side_effect=interrupting_rename):
            with self.assertRaises(KeyboardInterrupt):
                kd._kd_export_site(store, out_dir)
        # 原输出树完整恢复在 out_dir，自有暂存与旧树备份均无残留
        self.assertTrue(marker.is_file())
        self.assertEqual(marker.read_text(encoding="utf-8"), "ORIGINAL")
        self.assertEqual((out_dir / "index.html").read_bytes(), original_index)
        siblings = sorted(path.name for path in out_dir.parent.iterdir())
        self.assertEqual(siblings, [out_dir.name])

    def test_export_zip_manifest_hashes_streamed_archived_bytes(self):
        store = self.make_store()
        self.write_doc(store, "doc-a", title="字节竞赛", body="文档内容ABC")
        target_path = (store.docs_dir / "doc-a.md").resolve()
        original = target_path.read_bytes()
        mutated = original + b"\n<!-- mutation -->\n"
        state = {"opens": 0}
        real_open = builtins.open

        def counting_open(file, *args, **kwargs):
            try:
                is_target = Path(file).resolve() == target_path
            except (OSError, TypeError, ValueError):
                is_target = False
            if is_target:
                state["opens"] += 1
                if state["opens"] == 2:
                    with real_open(str(target_path), "wb") as handle:
                        handle.write(mutated)
            return real_open(file, *args, **kwargs)

        out_zip = self.tmp_root / "out" / "race.zip"
        with mock.patch.object(builtins, "open", counting_open), mock.patch.object(
            io, "open", counting_open
        ):
            payload = self.run_json(
                [
                    "export",
                    "--zip",
                    "--out",
                    str(out_zip),
                    "--store-dir",
                    str(store.root),
                    "--json",
                ]
            )
        self.assertEqual(payload["files"], 1)
        self.assertEqual(state["opens"], 1)
        with zipfile.ZipFile(str(out_zip), "r") as archive:
            archived = archive.read("docs/doc-a.md")
            manifest = archive.read("manifest-sha256.txt").decode("utf-8")
        self.assertEqual(archived, original)
        expected_sha = hashlib.sha256(archived).hexdigest()
        self.assertEqual(manifest.strip(), f"{expected_sha}  docs/doc-a.md")

    def test_export_zip_manifest_and_kd_exclusion(self):
        store = self.build_store()
        self.assertTrue((store.root / ".kd" / "store.json").is_file())
        out_zip = self.tmp_root / "out" / "backup.zip"
        payload = self.run_json(
            [
                "export",
                "--zip",
                "--out",
                str(out_zip),
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(payload["mode"], "zip")
        self.assertEqual(payload["path"], str(out_zip.resolve()))
        self.assertEqual(payload["files"], 5)
        self.assertEqual(payload["manifest_entries"], 5)
        with zipfile.ZipFile(str(out_zip), "r") as archive:
            names = archive.namelist()
            self.assertIn("manifest-sha256.txt", names)
            self.assertIn("docs/doc-a.md", names)
            self.assertIn("docs/doc-b.md", names)
            self.assertIn("books/bk.md", names)
            self.assertIn(f"captures/doc-a/{CAPTURE_ID_1}.md", names)
            self.assertIn("assets/doc-a/diagram.svg", names)
            for name in names:
                self.assertFalse(
                    name.startswith(".kd/") or "/.kd/" in name,
                    f".kd 不应进入导出备份: {name}",
                )
                if name == "manifest-sha256.txt":
                    continue
                self.assertTrue(
                    name.startswith(("docs/", "books/", "captures/", "assets/")),
                    name,
                )
            manifest = archive.read("manifest-sha256.txt").decode("utf-8")
            lines = [line for line in manifest.splitlines() if line.strip()]
            self.assertEqual(len(lines), 5)
            hashed = {}
            for line in lines:
                sha, sep, relpath = line.partition("  ")
                self.assertEqual(sep, "  ", line)
                hashed[relpath] = sha
            expected = set(names) - {"manifest-sha256.txt"}
            self.assertEqual(set(hashed), expected)
            for relpath, sha in hashed.items():
                actual = hashlib.sha256(archive.read(relpath)).hexdigest()
                self.assertEqual(actual, sha, relpath)


class TestServeLanPendingHint(KdServeExportTestCase):
    """C3/AC7：`serve --lan` 在存在待整理素材时输出可见非阻塞提示（回环不变）。"""

    def test_lan_banner_hints_pending_captures_only_when_present(self):
        store = self.make_store()
        self.write_doc(store, "doc-a", title="主文档", body="正文。")
        self.write_capture(store, "doc-a", core="待整理素材核心")
        handle = self.start_serve(store, "--lan")
        banner = handle.drain_stderr()
        self.assertIn("0.0.0.0", banner)
        self.assertIn("待整理素材", banner)
        self.assertIn("局域网", banner)
        self.assertEqual(handle.stop(), 0)

        # 移除素材后重新启动：横幅不再提示（DB 同步后 captures 表为空）
        capture_path = store.captures_dir / "doc-a" / f"{CAPTURE_ID_1}.md"
        capture_path.unlink()
        clean_handle = self.start_serve(store, "--lan")
        clean_banner = clean_handle.drain_stderr()
        self.assertIn("0.0.0.0", clean_banner)
        self.assertNotIn("待整理素材", clean_banner)
        self.assertEqual(clean_handle.stop(), 0)

    def test_loopback_banner_has_no_pending_hint(self):
        store = self.make_store()
        self.write_doc(store, "doc-a", title="主文档", body="正文。")
        self.write_capture(store, "doc-a", core="待整理素材核心")
        handle = self.start_serve(store)
        stderr = handle.drain_stderr()
        self.assertNotIn("待整理素材", stderr)
        self.assertEqual(handle.start_payload["host"], "127.0.0.1")
        self.assertEqual(handle.stop(), 0)


class TestExportSitePendingPrivacy(KdServeExportTestCase):
    """C3/AC7：默认 `--site` 剥离待整理素材预览与 capture 独占媒体；
    `--include-pending` 原样保留；重渲染与本地预览逐字节仅差 details 区块。"""

    DETAILS_OPEN = b'<details class="kd-pending-captures">'

    def build_store(self):
        store = self.make_store()
        self.write_asset(
            store,
            "assets/doc-a/owned.svg",
            b'<svg xmlns="http://www.w3.org/2000/svg"><rect/></svg>',
        )
        self.write_asset(store, "assets/doc-a/shared.png", b"shared-media")
        self.write_asset(store, "assets/doc-a/capture.png", b"capture-only-media")
        self.write_asset(store, "assets/doc-c/only.png", b"capture-c-only-media")
        self.write_doc(
            store,
            "doc-a",
            title="主文档",
            body=(
                "主文档正文。\n\n"
                "![自有](assets/doc-a/owned.svg)\n\n"
                "![共享](assets/doc-a/shared.png)\n"
            ),
        )
        self.write_doc(store, "doc-b", title="引用方", body="引用 [[doc-a]]。\n")
        self.write_doc(store, "doc-c", title="独占素材文档", body="第三篇正文。\n")
        self.write_book(
            store,
            "bk",
            title="测试书",
            entries=(("doc-a", "", "第一章", ""), ("doc-b", "", "第二章", "")),
        )
        self.write_capture(
            store,
            "doc-a",
            core=(
                "捕获核心。\n\n"
                "![独占](assets/doc-a/capture.png)\n\n"
                "![共享素材](assets/doc-a/shared.png)\n"
            ),
            examples="示例 [[doc-b]]。",
            confusion="困惑。",
        )
        self.write_capture(
            store,
            "doc-c",
            capture_id="20261221-101600-cd34",
            core="独占素材 ![x](assets/doc-c/only.png)",
            examples="示例。",
            confusion="困惑。",
        )
        return store

    def test_ac7_default_export_strips_pending_preview_and_exclusive_media(self):
        store = self.build_store()
        self.run_json(["index", "--store-dir", str(store.root), "--json"])
        preview_docs = store.site_dir / "docs"
        preview_a = (preview_docs / "doc-a.html").read_bytes()
        preview_b = (preview_docs / "doc-b.html").read_bytes()
        self.assertIn(self.DETAILS_OPEN, preview_a)
        self.assertIn("待整理新素材".encode("utf-8"), preview_a)
        self.assertTrue((store.site_dir / "assets/media/doc-a/capture.png").is_file())
        self.assertTrue((store.site_dir / "assets/media/doc-a/shared.png").is_file())
        self.assertTrue((store.site_dir / "assets/media/doc-c/only.png").is_file())

        out_default = self.tmp_root / "out" / "default-site"
        payload = self.run_json(
            [
                "export",
                "--site",
                "--out",
                str(out_default),
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(payload["mode"], "site")
        stripped_a = (out_default / "docs" / "doc-a.html").read_bytes()
        self.assertNotIn(b"kd-pending-captures", stripped_a)
        self.assertNotIn("待整理新素材".encode("utf-8"), stripped_a)
        self.assertNotIn(b"cap-1-", stripped_a)
        self.assertNotIn(b"data-capture-id", stripped_a)
        # 重渲染零漂移：剥离页 == 预览页仅删去 details 区块
        start = preview_a.index(self.DETAILS_OPEN)
        end = preview_a.index(b"</details>", start) + len(b"</details>")
        self.assertEqual(stripped_a, preview_a[:start] + preview_a[end:])
        self.assertIn(b"kd-book-pager", stripped_a)
        self.assertIn(b"kd-backlinks", stripped_a)
        self.assertEqual(
            (out_default / "docs" / "doc-b.html").read_bytes(), preview_b
        )
        # capture 独占媒体不复制；doc 自有 / doc+capture 共享媒体照常复制
        self.assertTrue((out_default / "assets/media/doc-a/owned.svg").is_file())
        self.assertTrue((out_default / "assets/media/doc-a/shared.png").is_file())
        self.assertFalse((out_default / "assets/media/doc-a/capture.png").exists())
        self.assertFalse((out_default / "assets/media/doc-c/only.png").exists())
        self.assertFalse((out_default / "assets/media/doc-c").exists())
        out_files = [path for path in out_default.rglob("*") if path.is_file()]
        self.assertEqual(payload["files_copied"], len(out_files))

        out_full = self.tmp_root / "out" / "full-site"
        payload_full = self.run_json(
            [
                "export",
                "--site",
                "--include-pending",
                "--out",
                str(out_full),
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(payload_full["mode"], "site")
        self.assertEqual(
            (out_full / "docs" / "doc-a.html").read_bytes(), preview_a
        )
        self.assertEqual(
            (out_full / "docs" / "doc-b.html").read_bytes(), preview_b
        )
        for name in ("owned.svg", "shared.png", "capture.png"):
            self.assertTrue(
                (out_full / "assets/media/doc-a" / name).is_file(), name
            )
        self.assertTrue((out_full / "assets/media/doc-c/only.png").is_file())
        full_files = [path for path in out_full.rglob("*") if path.is_file()]
        self.assertEqual(payload_full["files_copied"], len(full_files))

    def test_include_pending_rejections_exit_2(self):
        store = self.build_store()
        store_args = ["--store-dir", str(store.root), "--json"]
        out_root = self.tmp_root / "out"
        for argv, out_path in (
            (
                [
                    "export",
                    "--include-pending",
                    "--book",
                    "bk",
                    "--out",
                    str(out_root / "book.html"),
                    *store_args,
                ],
                out_root / "book.html",
            ),
            (
                [
                    "export",
                    "--include-pending",
                    "--zip",
                    "--out",
                    str(out_root / "backup.zip"),
                    *store_args,
                ],
                out_root / "backup.zip",
            ),
        ):
            payload = self.run_json(argv, expected_code=2)
            self.assertEqual(payload["status"], "USAGE_ERROR")
            self.assertIn("--include-pending", payload["error"])
            self.assertFalse(out_path.exists())
        bare_out = out_root / "bare-site"
        with self.assertRaises(SystemExit) as ctx:
            with contextlib.redirect_stderr(io.StringIO()):
                kd.main(
                    [
                        "export",
                        "--include-pending",
                        "--out",
                        str(bare_out),
                        *store_args,
                    ]
                )
        self.assertEqual(ctx.exception.code, 2)
        self.assertFalse(bare_out.exists())

    def _site_docs_row(self, store, slug):
        conn = kd._kd_open_index_read(store)
        self.assertIsNotNone(conn)
        try:
            row = conn.execute(
                "SELECT pending, captures_sig FROM site_docs WHERE slug = ?",
                (slug,),
            ).fetchone()
        finally:
            conn.close()
        self.assertIsNotNone(row)
        return dict(row)

    def test_default_export_refuses_rolled_back_site_divergence(self):
        """post-render/pre-COMMIT 刷新失败 → 页面/媒体已落盘、site 表回滚：
        (1) 默认导出因刷新 warning 直接拒绝；(2) 回滚后的状态与当前一致时增量
        追赶不会改写泄漏页 → 默认导出仍因暂存标记扫描拒绝；(3) --include-pending
        按用户显式意图放行；(4) knowledgedock index --rebuild 修复后默认导出恢复干净。"""
        store = self.make_store()
        self.write_asset(store, "assets/doc-a/cap.png", b"capture-only-media")
        self.write_asset(
            store,
            "assets/doc-a/owned.svg",
            b'<svg xmlns="http://www.w3.org/2000/svg"><rect/></svg>',
        )
        self.write_doc(
            store,
            "doc-a",
            title="主文档",
            body="主文档正文。\n\n![自有](assets/doc-a/owned.svg)\n",
        )
        self.run_json(["index", "--store-dir", str(store.root), "--json"])
        page_path = store.site_dir / "docs" / "doc-a.html"
        self.assertNotIn(kd.KD_EXPORT_PENDING_MARKER, page_path.read_bytes())
        self.write_capture(
            store,
            "doc-a",
            core="核心素材 ![图](assets/doc-a/cap.png)",
        )

        # 刷新在脏页写入 + 媒体镜像之后、SQLite COMMIT 之前强制失败
        out_div = self.tmp_root / "out-div" / "site"
        with mock.patch.object(
            kd,
            "_kd_site_build_shelf_js",
            side_effect=RuntimeError("injected post-render pre-commit failure"),
        ):
            payload = self.run_json(
                [
                    "export",
                    "--site",
                    "--out",
                    str(out_div),
                    "--store-dir",
                    str(store.root),
                    "--json",
                ],
                expected_code=1,
            )
        self.assertEqual(payload["status"], "ERROR")
        self.assertIn("knowledgedock index", payload["error"])
        self.assertIn("--include-pending", payload["error"])
        self.assertFalse(out_div.exists())
        self.assertFalse(out_div.parent.exists())
        # 泄漏现场：页面带折叠区块、独占媒体已镜像；site 表已回滚（无 captures_sig）
        self.assertIn(kd.KD_EXPORT_PENDING_MARKER, page_path.read_bytes())
        leaked_media = store.site_dir / "assets" / "media" / "doc-a" / "cap.png"
        self.assertTrue(leaked_media.is_file())
        self.assertEqual(self._site_docs_row(store, "doc-a")["captures_sig"], "")
        self.assertEqual(self._site_docs_row(store, "doc-a")["pending"], 0)

        # 模拟 capture 同步也未留存（原始 capture 被撤下）：后续成功增量刷新
        # 计算出的当前状态与回滚后的 site 行一致 → 页面不脏，泄漏区块与媒体残留
        (store.captures_dir / "doc-a" / f"{CAPTURE_ID_1}.md").unlink()
        self.run_json(["index", "--store-dir", str(store.root), "--json"])
        self.assertIn(kd.KD_EXPORT_PENDING_MARKER, page_path.read_bytes())
        self.assertTrue(leaked_media.is_file())
        self.assertEqual(self._site_docs_row(store, "doc-a")["captures_sig"], "")
        self.assertEqual(self._site_docs_row(store, "doc-a")["pending"], 0)

        # 层 2：暂存标记扫描拒绝，不产出任何未剥离输出且无暂存残留
        out_div_scan = self.tmp_root / "out-div-scan" / "site"
        payload = self.run_json(
            [
                "export",
                "--site",
                "--out",
                str(out_div_scan),
                "--store-dir",
                str(store.root),
                "--json",
            ],
            expected_code=1,
        )
        self.assertEqual(payload["status"], "ERROR")
        self.assertIn("knowledgedock index --rebuild", payload["error"])
        self.assertIn("--include-pending", payload["error"])
        self.assertIn("docs/doc-a.html", payload["error"])
        self.assertFalse(out_div_scan.exists())
        self.assertEqual(list(out_div_scan.parent.iterdir()), [])

        # --include-pending：用户显式要求当前本地预览快照 → 原样放行
        out_as_is = self.tmp_root / "out-div-as-is" / "site"
        as_is = self.run_json(
            [
                "export",
                "--site",
                "--include-pending",
                "--out",
                str(out_as_is),
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(as_is["mode"], "site")
        self.assertIn(
            kd.KD_EXPORT_PENDING_MARKER,
            (out_as_is / "docs" / "doc-a.html").read_bytes(),
        )
        self.assertTrue((out_as_is / "assets/media/doc-a/cap.png").is_file())

        # 审阅补洞（media-only 残留）：撤下 capture 后再改文档正文并成功增量索引
        # → 页面被干净重渲染（无标记），capture 镜像不再进入 asset-source 重算
        # → 孤儿媒体残留且无 site_asset_refs 行覆盖。两层拒绝均不触发 → 默认
        # 导出成功，但孤儿媒体不进输出（doc 自有媒体照常复制）。
        self.write_doc(
            store,
            "doc-a",
            title="主文档",
            body="修订正文。\n\n![自有](assets/doc-a/owned.svg)\n",
        )
        self.run_json(["index", "--store-dir", str(store.root), "--json"])
        self.assertNotIn(kd.KD_EXPORT_PENDING_MARKER, page_path.read_bytes())
        self.assertIn("修订正文".encode("utf-8"), page_path.read_bytes())
        self.assertTrue(leaked_media.is_file())
        self.assertEqual(self._site_docs_row(store, "doc-a")["captures_sig"], "")
        conn = kd._kd_open_index_read(store)
        self.assertIsNotNone(conn)
        try:
            asset_rows = [
                row["asset"]
                for row in conn.execute(
                    "SELECT asset FROM site_asset_refs WHERE asset = ?",
                    ("assets/doc-a/cap.png",),
                )
            ]
        finally:
            conn.close()
        self.assertEqual(asset_rows, [])
        out_media_only = self.tmp_root / "out-div-media" / "site"
        media_only = self.run_json(
            [
                "export",
                "--site",
                "--out",
                str(out_media_only),
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(media_only["mode"], "site")
        media_page = (out_media_only / "docs" / "doc-a.html").read_bytes()
        self.assertNotIn(kd.KD_EXPORT_PENDING_MARKER, media_page)
        self.assertIn("修订正文".encode("utf-8"), media_page)
        self.assertFalse(
            (out_media_only / "assets/media/doc-a/cap.png").exists()
        )
        self.assertTrue(
            (out_media_only / "assets/media/doc-a/owned.svg").is_file()
        )
        self.assertTrue((out_media_only / "index.html").is_file())

        # 冷重建修复站点树后默认导出恢复：无折叠区块、无孤儿/capture 媒体
        self.run_json(
            ["index", "--rebuild", "--store-dir", str(store.root), "--json"]
        )
        self.assertNotIn(kd.KD_EXPORT_PENDING_MARKER, page_path.read_bytes())
        self.assertFalse(leaked_media.exists())
        out_ok = self.tmp_root / "out-div-ok" / "site"
        ok = self.run_json(
            [
                "export",
                "--site",
                "--out",
                str(out_ok),
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(ok["mode"], "site")
        self.assertNotIn(
            kd.KD_EXPORT_PENDING_MARKER,
            (out_ok / "docs" / "doc-a.html").read_bytes(),
        )
        self.assertFalse(
            (out_ok / "assets" / "media" / "doc-a" / "cap.png").exists()
        )
        self.assertTrue(
            (out_ok / "assets" / "media" / "doc-a" / "owned.svg").is_file()
        )

    def test_default_export_refuses_flush_failure_before_html_write(self):
        """层 1：派生刷新在页面写入前失败 → 默认导出带 knowledgedock index 提示拒绝；
        --include-pending 仍按原样 fail-soft 放行。"""
        store = self.make_store()
        self.write_doc(store, "doc-a", title="主文档", body="正文。\n")
        self.run_json(["index", "--store-dir", str(store.root), "--json"])
        out_refused = self.tmp_root / "out-flush-fail" / "site"
        out_as_is = self.tmp_root / "out-flush-as-is" / "site"
        with mock.patch.object(
            kd,
            "_kd_sync_locked",
            side_effect=RuntimeError("injected sync failure before site render"),
        ):
            payload = self.run_json(
                [
                    "export",
                    "--site",
                    "--out",
                    str(out_refused),
                    "--store-dir",
                    str(store.root),
                    "--json",
                ],
                expected_code=1,
            )
            self.assertEqual(payload["status"], "ERROR")
            self.assertIn("knowledgedock index", payload["error"])
            self.assertIn("--include-pending", payload["error"])
            self.assertFalse(out_refused.exists())
            self.assertFalse(out_refused.parent.exists())
            as_is = self.run_json(
                [
                    "export",
                    "--site",
                    "--include-pending",
                    "--out",
                    str(out_as_is),
                    "--store-dir",
                    str(store.root),
                    "--json",
                ]
            )
        self.assertEqual(as_is["mode"], "site")
        self.assertIn("derived_sync_warning", as_is)
        self.assertTrue((out_as_is / "index.html").is_file())


class TestCategoryLabelsExport(KdServeExportTestCase):
    """C1/AC2/AC3：category 标签进入 `export --zip` 与 `export --book`（转义 + fail-soft）。"""

    def set_category(self, store, category, label):
        return self.run_json(
            [
                "category",
                "set",
                category,
                label,
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )

    def test_ac2_export_zip_includes_categories_json_and_manifest_line(self):
        store = self.make_store()
        self.write_doc(store, "doc-a", title="文档甲", body="正文")
        self.write_book(store, "bk", title="书甲")
        self.set_category(store, "retrieval-and-algorithms", "信息检索与图算法")
        expected_bytes = store.categories_path.read_bytes()
        out_zip = self.tmp_root / "out" / "backup-cat.zip"
        payload = self.run_json(
            [
                "export",
                "--zip",
                "--out",
                str(out_zip),
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(payload["mode"], "zip")
        self.assertEqual(payload["files"], 3)
        self.assertEqual(payload["manifest_entries"], 3)
        with zipfile.ZipFile(str(out_zip), "r") as archive:
            names = archive.namelist()
            self.assertIn("categories.json", names)
            self.assertEqual(archive.read("categories.json"), expected_bytes)
            manifest = archive.read("manifest-sha256.txt").decode("utf-8")
            lines = [line for line in manifest.splitlines() if line.strip()]
            self.assertEqual(len(lines), 3)
            hashed = {}
            for line in lines:
                sha, sep, relpath = line.partition("  ")
                self.assertEqual(sep, "  ", line)
                hashed[relpath] = sha
            self.assertEqual(
                hashed["categories.json"],
                hashlib.sha256(expected_bytes).hexdigest(),
            )
            for relpath, sha in hashed.items():
                self.assertEqual(
                    hashlib.sha256(archive.read(relpath)).hexdigest(), sha, relpath
                )

    def test_ac2_export_book_resolves_and_escapes_category_label(self):
        store = self.make_store()
        self.write_doc(
            store,
            "doc-a",
            title="文档甲",
            category="retrieval-and-algorithms",
            body="正文",
        )
        self.write_doc(
            store, "doc-b", title="文档乙", category="unlisted-cat", body="正文乙"
        )
        self.write_book(
            store,
            "bk",
            title="书甲",
            category="retrieval-and-algorithms",
            entries=(("doc-a", "", "第一章", ""), ("doc-b", "", "第二章", "")),
        )
        label = '信息 & "图" <算法>'
        self.set_category(store, "retrieval-and-algorithms", label)
        out = self.tmp_root / "out" / "book-cat.html"
        payload = self.run_json(
            [
                "export",
                "--book",
                "bk",
                "--out",
                str(out),
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(payload["mode"], "book")
        self.assertEqual(payload["chapters"], 2)
        self.assertEqual(payload["warnings"], [])
        text = out.read_text(encoding="utf-8")
        escaped = kd.kd_escape_html(label)
        self.assertNotIn(label, text)
        self.assertEqual(text.count(f'<span class="kd-category">{escaped}</span>'), 2)
        self.assertIn(f"<title>书甲 · {escaped} — KnowledgeDock</title>", text)
        self.assertIn('<span class="kd-category">unlisted-cat</span>', text)
        self.assertNotIn("<算法>", text)
        for tag in re.findall(r"<[^>]+>", text):
            self.assertIsNone(
                re.search(r"\son[a-z]+\s*=", tag, re.IGNORECASE), tag
            )

    def test_ac3_export_book_fail_soft_on_corrupt_and_high_version(self):
        cases = (
            b"{not json",
            json.dumps(
                {
                    "schema_version": 2,
                    "labels": {"retrieval-and-algorithms": "覆盖中文名"},
                },
                ensure_ascii=False,
            ).encode("utf-8"),
        )
        for index, content in enumerate(cases):
            store = self.make_store()
            self.write_doc(
                store,
                "doc-a",
                title="文档甲",
                category="retrieval-and-algorithms",
                body="正文",
            )
            self.write_book(
                store,
                "bk",
                title="书甲",
                category="retrieval-and-algorithms",
                entries=(("doc-a", "", "第一章", ""),),
            )
            store.categories_path.write_bytes(content)
            before = store.categories_path.read_bytes()
            out = self.tmp_root / "out" / f"book-failsoft-{index}.html"
            payload = self.run_json(
                [
                    "export",
                    "--book",
                    "bk",
                    "--out",
                    str(out),
                    "--store-dir",
                    str(store.root),
                    "--json",
                ]
            )
            self.assertEqual(payload["mode"], "book")
            self.assertEqual(payload["warnings"], [])
            text = out.read_text(encoding="utf-8")
            self.assertIn('<span class="kd-category">信息检索与图算法</span>', text)
            self.assertIn(
                "<title>书甲 · 信息检索与图算法 — KnowledgeDock</title>", text
            )
            self.assertNotIn("覆盖中文名", text)
            self.assertEqual(store.categories_path.read_bytes(), before)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()

# ===================== knowledgedock L9: knowledgedock serve 本地实时服务 + knowledgedock export（D4/C5/QS4/AC12） =====================
# knowledgedock serve：默认只绑 127.0.0.1（--lan 显式绑定 0.0.0.0 并打印横幅）；严格根在
# `<store>/.kd/site/`（路径穿越/绝对路径/编码穿越全部 403/404，永不越根）；Host
# 头白名单（localhost/127.0.0.1/[::1]，--lan 时追加活动 LAN IP）防 DNS rebinding；
# 0 CORS 头；`assets/media/**` 带 `Content-Security-Policy: sandbox; default-src
# 'none'` + `X-Content-Type-Options: nosniff`；只读 `/api/search?q=` 复用 M4 FTS5。
# knowledgedock export：--book 单文件自包含 HTML（SVG/栅格一律 script-inert data-URI <img>，
# 绝不内联外部资产 SVG XML；>2 MB 逐图告警）、--site 复制站点目录、--zip 导出 SSOT
# 备份（docs/books/captures/assets + manifest-sha256.txt，不含 .kd/；无导入命令）。

import base64  # 标准库：E1 资产 data URI 嵌入
import hashlib  # 标准库：--zip 流式写入时同步计算 manifest 摘要
import html  # 标准库：属性值反转义
import http.server  # 标准库：knowledgedock serve HTTP 服务
import socket  # 标准库：--lan 活动 LAN IP 探测（零发包）
import tempfile  # 标准库：--site 独占创建暂存目录（mkdtemp）
import threading  # 标准库：并发请求下刷新串行化
import urllib.parse  # 标准库：请求路径解码与查询串解析
import uuid  # 标准库：--site 备份目录唯一名
import zipfile  # 标准库：--zip 导出备份

KD_SERVE_DEFAULT_PORT = 8765
KD_SERVE_DEFAULT_HOST = "127.0.0.1"
KD_SERVE_LAN_HOST = "0.0.0.0"
KD_SERVE_SEARCH_MAX_Q = 256
KD_SERVE_SEARCH_MAX_TERMS = 16
KD_SERVE_MEDIA_CSP = "sandbox; default-src 'none'"
_KD_SERVE_LOOPBACK_HOSTS = frozenset(("localhost", "127.0.0.1", "::1"))
_KD_SERVE_CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}

KD_EXPORT_BOOK_IMAGE_MAX_BYTES = 2 * 1024 * 1024
KD_EXPORT_IMAGE_MIMES = {
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}
KD_EXPORT_ZIP_DIRS = ("docs", "books", "captures", "assets")
KD_EXPORT_ZIP_MANIFEST_NAME = "manifest-sha256.txt"
KD_EXPORT_PENDING_MARKER = b'<details class="kd-pending-captures"'

_KD_EXPORT_EXTRA_CSS = """\
.kd-export { max-width: 900px; margin: 0 auto; padding: 20px 28px 60px; }
.kd-export-chapter { margin-top: 40px; border-top: 1px solid #d0d7de; padding-top: 20px; }
@media print { .kd-export-chapter { page-break-before: always; } }
"""

# ---- knowledgedock serve：绑定/白名单/静态根约束 ----


def _kd_parse_port(value):
    """argparse 端口类型：0..65535 整数（0 = 由系统分配临时端口）。"""
    try:
        port = int(str(value), 10)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError(f"端口必须是整数: {value!r}")
    if port < 0 or port > 65535:
        raise argparse.ArgumentTypeError(f"端口必须在 0..65535 之间: {port}")
    return port


def _kd_detect_lan_ips() -> list:
    """探测本机非回环 IPv4 地址（--lan Host 白名单用）；不发包，失败返回 []。"""
    candidates = []
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        # RFC 5737 TEST-NET-1：UDP connect 只做本机选路，不发送任何报文
        probe.connect(("192.0.2.1", 9))
        candidates.append(probe.getsockname()[0])
    except OSError:
        pass
    finally:
        probe.close()
    ips = []
    for candidate in candidates:
        if not candidate or candidate.startswith("127.") or candidate == "0.0.0.0":
            continue
        try:
            socket.inet_aton(candidate)
        except OSError:
            continue
        if candidate not in ips:
            ips.append(candidate)
    if not ips:
        try:
            for info in socket.getaddrinfo(
                socket.gethostname(), None, socket.AF_INET
            ):
                candidate = info[4][0]
                if candidate.startswith("127.") or candidate == "0.0.0.0":
                    continue
                if candidate not in ips:
                    ips.append(candidate)
        except OSError:
            pass
    return sorted(ips)


def _kd_host_allowed(host_header, lan_ips=()) -> bool:
    """Host 头白名单：localhost / 127.0.0.1 / [::1]（+ --lan 时的活动 LAN IP）。

    允许携带端口（`host:port` / `[::1]:port`）；缺失、多值、含 userinfo/路径或
    其它任意主机名一律拒绝（DNS rebinding 防护）。"""
    if not host_header:
        return False
    value = str(host_header).strip()
    if not value:
        return False
    if any(ch in value for ch in "/@?#\\ \t\r\n"):
        return False
    try:
        hostname = urllib.parse.urlsplit("//" + value).hostname
    except ValueError:
        return False
    if not hostname:
        return False
    hostname = hostname.lower()
    if hostname in _KD_SERVE_LOOPBACK_HOSTS:
        return True
    for ip in lan_ips or ():
        if hostname == str(ip).lower():
            return True
    return False


def _kd_flush_derived(store: KdStore):
    """增量派生刷新（SQLite + E2 站点）：失败 fail-soft 返回 warning（保留 .dirty）。"""
    lock = FileLock(store.lock_path).exclusive()
    summary = None
    warning = None
    try:
        _kd_mark_dirty(store)
        try:
            _kd_sync_locked(store, rebuild=False)
            summary = _kd_refresh_site_locked(store, rebuild=False)
            _kd_clear_dirty(store)
        except Exception as exc:  # 派生刷新 fail-soft：保留 .dirty 待下次追赶
            _kd_mark_dirty(store)
            warning = f"derived_sync_warning: {type(exc).__name__}: {exc}"
    finally:
        lock.release()
    return summary, warning


def _kd_serve_static_target(site_root: Path, raw_path: str):
    """URL 路径 → (状态, 目标文件, 是否 assets/media)。

    状态：ok / forbidden（穿越、绝对路径、编码穿越、符号链接越根）/
    bad（不可解码）/ not_found。静态服务严格根在 `site_root` 内。"""
    if not raw_path.startswith("/"):
        return "forbidden", None, False
    if "\x00" in raw_path or "\\" in raw_path:
        return "forbidden", None, False
    try:
        decoded = urllib.parse.unquote(raw_path, encoding="utf-8", errors="strict")
    except (UnicodeDecodeError, ValueError):
        return "bad", None, False
    if "\x00" in decoded or "\\" in decoded or decoded.startswith("//"):
        return "forbidden", None, False
    if decoded == "/":
        rel_parts = []
    else:
        parts = decoded.lstrip("/").split("/")
        if parts and parts[-1] == "":
            parts = parts[:-1]
        for part in parts:
            if part in ("", ".", ".."):
                return "forbidden", None, False
        rel_parts = parts
    media = (
        len(rel_parts) >= 2 and rel_parts[0] == "assets" and rel_parts[1] == "media"
    )
    root = site_root.resolve()
    candidate = root.joinpath(*rel_parts) if rel_parts else root
    try:
        resolved = candidate.resolve()
    except OSError:
        return "not_found", None, media
    root_str = str(root)
    resolved_str = str(resolved)
    if resolved != root and not resolved_str.startswith(root_str + os.sep):
        return "forbidden", None, media
    if resolved.is_dir():
        index_path = resolved / "index.html"
        try:
            index_resolved = index_path.resolve()
        except OSError:
            return "not_found", None, media
        if (
            str(index_resolved).startswith(root_str + os.sep)
            and index_resolved.is_file()
        ):
            return "ok", index_resolved, media
        return "not_found", None, media
    if not resolved.is_file():
        return "not_found", None, media
    return "ok", resolved, media


def _kd_serve_content_type(path: Path) -> str:
    return _KD_SERVE_CONTENT_TYPES.get(path.suffix.lower(), "application/octet-stream")


class _KdServeServer(http.server.ThreadingHTTPServer):
    """多线程本地 HTTP 服务器（持有 store / LAN 白名单 / 刷新串行锁）。"""

    daemon_threads = True
    allow_reuse_address = True
    kd_store = None
    kd_lan_ips = ()
    kd_site_root = None
    kd_refresh_lock = None

    def kd_ensure_fresh(self) -> None:
        """每请求的廉价 `(mtime_ns,size)` 漂移探测；有漂移/脏标记则触发刷新。"""
        store = self.kd_store
        if store is None:
            return
        lock = self.kd_refresh_lock
        if lock is not None:
            lock.acquire()
        try:
            try:
                drift = _kd_detect_drift(store)
            except Exception:
                return
            if not drift and not store.dirty_path.exists():
                return
            _kd_flush_derived(store)
        finally:
            if lock is not None:
                lock.release()


class _KdServeHandler(http.server.BaseHTTPRequestHandler):
    """knowledgedock serve 请求处理器：Host 白名单 → 漂移追赶 → 静态根约束 / 只读 API。"""

    server_version = "KnowledgeDock"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        return  # 静默访问日志（错误走显式响应）

    def _kd_send(self, status, body, content_type, extra_headers=(), head_only=False):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        for name, value in extra_headers:
            self.send_header(name, value)
        self.end_headers()
        if not head_only:
            self.wfile.write(body)

    def _kd_send_text(self, status, message, head_only=False):
        self._kd_send(status, message, "text/plain; charset=utf-8", head_only=head_only)

    def _kd_send_json(self, status, payload, head_only=False):
        body = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        self._kd_send(
            status, body, "application/json; charset=utf-8", head_only=head_only
        )

    def _kd_handle_request(self, head_only):
        try:
            self._kd_dispatch(head_only)
        except Exception as exc:  # 兜底：任何异常都转 JSON 错误，绝不让服务崩溃
            try:
                self._kd_send_json(
                    500,
                    {
                        "schema_version": KD_SCHEMA_VERSION,
                        "status": "ERROR",
                        "error": f"{type(exc).__name__}: {exc}",
                    },
                    head_only=head_only,
                )
            except Exception:
                pass

    def do_GET(self):
        self._kd_handle_request(False)

    def do_HEAD(self):
        self._kd_handle_request(True)

    def _kd_reject_method(self):
        self.close_connection = True
        payload = {
            "schema_version": KD_SCHEMA_VERSION,
            "status": "USAGE_ERROR",
            "error": "knowledgedock serve 为只读服务：仅支持 GET/HEAD",
        }
        self._kd_send(
            405,
            json.dumps(payload, ensure_ascii=False, sort_keys=True),
            "application/json; charset=utf-8",
            extra_headers=(("Allow", "GET, HEAD"),),
        )

    def _kd_handle_reject(self):
        try:
            self._kd_reject_method()
        except Exception:
            pass

    def __getattr__(self, name):
        """任何非 GET/HEAD 方法（OPTIONS/TRACE/CONNECT/自定义）统一 405 JSON。"""
        if name.startswith("do_"):
            return self._kd_handle_reject
        raise AttributeError(name)

    def _kd_dispatch(self, head_only):
        server = self.server
        host_values = self.headers.get_all("Host") or []
        if len(host_values) != 1 or not _kd_host_allowed(
            host_values[0], server.kd_lan_ips
        ):
            self._kd_send_text(
                403, "403 Forbidden: Host 不在白名单\n", head_only=head_only
            )
            return
        if not self.path.startswith("/"):
            self._kd_send_text(400, "400 Bad Request\n", head_only=head_only)
            return
        server.kd_ensure_fresh()
        try:
            split = urllib.parse.urlsplit(self.path)
        except ValueError:
            self._kd_send_text(400, "400 Bad Request\n", head_only=head_only)
            return
        raw_path = split.path or "/"
        if raw_path == "/api/search" or raw_path.startswith("/api/"):
            self._kd_handle_api(raw_path, split.query, head_only)
            return
        status, target, media = _kd_serve_static_target(server.kd_site_root, raw_path)
        if status == "forbidden":
            self._kd_send_text(403, "403 Forbidden\n", head_only=head_only)
            return
        if status == "bad":
            self._kd_send_text(400, "400 Bad Request\n", head_only=head_only)
            return
        if status != "ok" or target is None:
            self._kd_send_text(404, "404 Not Found\n", head_only=head_only)
            return
        try:
            body = target.read_bytes()
        except OSError:
            self._kd_send_text(404, "404 Not Found\n", head_only=head_only)
            return
        extra = ()
        if media:
            extra = (("Content-Security-Policy", KD_SERVE_MEDIA_CSP),)
        self._kd_send(
            200,
            body,
            _kd_serve_content_type(target),
            extra_headers=extra,
            head_only=head_only,
        )

    def _kd_handle_api(self, raw_path, query_string, head_only):
        if raw_path != "/api/search":
            self._kd_send_json(
                404,
                {
                    "schema_version": KD_SCHEMA_VERSION,
                    "status": "NOT_FOUND",
                    "error": f"未知 API 路径: {raw_path}",
                },
                head_only=head_only,
            )
            return
        try:
            params = urllib.parse.parse_qs(query_string, keep_blank_values=True)
        except ValueError:
            self._kd_send_json(
                400,
                {
                    "schema_version": KD_SCHEMA_VERSION,
                    "status": "INVALID_INPUT",
                    "error": "查询串无法解析",
                },
                head_only=head_only,
            )
            return
        q_values = params.get("q") or []
        q = q_values[0] if q_values else ""
        if not str(q).strip():
            self._kd_send_json(
                400,
                {
                    "schema_version": KD_SCHEMA_VERSION,
                    "status": "INVALID_INPUT",
                    "error": "缺少查询参数 q",
                },
                head_only=head_only,
            )
            return
        if len(q) > KD_SERVE_SEARCH_MAX_Q:
            self._kd_send_json(
                400,
                {
                    "schema_version": KD_SCHEMA_VERSION,
                    "status": "INVALID_INPUT",
                    "error": f"查询参数 q 超过长度上限 {KD_SERVE_SEARCH_MAX_Q}",
                },
                head_only=head_only,
            )
            return
        keywords = str(q).split()
        if len(keywords) > KD_SERVE_SEARCH_MAX_TERMS:
            self._kd_send_json(
                400,
                {
                    "schema_version": KD_SCHEMA_VERSION,
                    "status": "INVALID_INPUT",
                    "error": f"查询词数量超过上限 {KD_SERVE_SEARCH_MAX_TERMS}",
                },
                head_only=head_only,
            )
            return
        store = self.server.kd_store
        try:
            deferred, _synced = _kd_read_sync(store)
            conn = _kd_open_index_read(store)
            try:
                payload = _kd_search_payload(
                    store, conn, keywords, None, "all", deferred or conn is None
                )
            finally:
                if conn is not None:
                    conn.close()
        except Exception as exc:
            self._kd_send_json(
                500,
                {
                    "schema_version": KD_SCHEMA_VERSION,
                    "status": "ERROR",
                    "error": f"{type(exc).__name__}: {exc}",
                },
                head_only=head_only,
            )
            return
        payload.pop("store_root", None)  # 不回显本机绝对路径
        self._kd_send_json(200, payload, head_only=head_only)


def _kd_build_serve_server(store: KdStore, host: str, port: int, lan_ips=()):
    """构造（已 bind+listen）的 knowledgedock serve 服务器；端口占用等 OSError 转 KdError。"""
    try:
        server = _KdServeServer((host, port), _KdServeHandler)
    except OSError as exc:
        raise KdError(f"无法绑定 {host}:{port}: {exc}")
    server.kd_store = store
    server.kd_lan_ips = tuple(lan_ips or ())
    server.kd_site_root = store.site_dir
    server.kd_refresh_lock = threading.Lock()
    return server


def _kd_serve_pending_captures_present(store: KdStore) -> bool:
    """SQLite `captures` 表是否存在任意有效行（fail-soft：不可用视为 False）。"""
    conn = _kd_open_index_read(store)
    if conn is None:
        return False
    try:
        return conn.execute("SELECT 1 FROM captures LIMIT 1").fetchone() is not None
    except Exception:  # 只读横幅提示：任何 DB 异常都不阻断 serve 启动
        return False
    finally:
        conn.close()


def cmd_serve(args):
    """`knowledgedock serve [--port 8765] [--lan]`：本地实时服务器（阻塞直到 Ctrl-C）。

    `--json` 在绑定成功后立刻向 stdout 输出单行 JSON（host/port/url/lan），
    供脚本解析端口；随后阻塞 serve_forever，结束后静默退出（返回 None，主入口
    不再二次打印）。"""
    store = _kd_resolve_cli_store(args)
    port = getattr(args, "port", None)
    if port is None:
        port = KD_SERVE_DEFAULT_PORT
    lan = bool(getattr(args, "lan", False))
    as_json = bool(getattr(args, "json", False))
    site_summary, warning = _kd_flush_derived(store)
    lan_ips = tuple(_kd_detect_lan_ips()) if lan else ()
    host = KD_SERVE_LAN_HOST if lan else KD_SERVE_DEFAULT_HOST
    server = _kd_build_serve_server(store, host, port, lan_ips)
    bound_host = server.server_address[0]
    bound_port = server.server_address[1]
    display_host = bound_host
    if bound_host in ("0.0.0.0", ""):
        display_host = lan_ips[0] if lan_ips else "127.0.0.1"
    url = f"http://{display_host}:{bound_port}/"
    if lan:
        allowed = ", ".join(("localhost", "127.0.0.1", "[::1]", *lan_ips))
        banner = (
            f"⚠ knowledgedock serve --lan（LAN 模式）：已绑定 0.0.0.0:{bound_port}，"
            "局域网内设备可访问本机知识库！\n"
            f"  允许的 Host: {allowed}\n"
            f"  访问地址: {url}\n"
        )
        if _kd_serve_pending_captures_present(store):
            banner += (
                "  ⚠ 待整理素材提示: 库内存在待整理素材——局域网访问者可见"
                "未整理素材预览区块；正式分享请用 knowledgedock export --site（默认剥离）\n"
            )
        sys.stderr.write(banner)
        sys.stderr.flush()
    if warning:
        sys.stderr.write(f"knowledgedock serve: {warning}\n")
        sys.stderr.flush()
    start_payload = {
        "schema_version": KD_SCHEMA_VERSION,
        "status": "OK",
        "store_root": str(store.root),
        "host": bound_host,
        "port": bound_port,
        "url": url,
        "site_root": str(store.site_dir),
        "lan": lan,
        "lan_ips": list(lan_ips),
    }
    if site_summary is not None:
        start_payload["site"] = _kd_site_public_summary(site_summary)
    if warning:
        start_payload["derived_sync_warning"] = warning
    if as_json:
        sys.stdout.write(
            json.dumps(start_payload, ensure_ascii=False, sort_keys=True) + "\n"
        )
        sys.stdout.flush()
    else:
        sys.stdout.write(
            f"knowledgedock serve: 监听 {url}（Host 白名单 + 0 CORS；Ctrl-C 停止）\n"
            f"  站点根: {store.site_dir}\n"
        )
        sys.stdout.flush()
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    finally:
        try:
            server.server_close()
        except Exception:
            pass
    return None, KD_EXIT_OK


# ---- knowledgedock export：E1 单文件书籍 / 站点目录 / SSOT zip ----

_KD_EXPORT_IMG_TAG_RE = re.compile(
    r'<img class="kd-image" src="([^"]*)" alt="([^"]*)" loading="lazy">'
)
_KD_EXPORT_LINK_TAG_RE = re.compile(
    r'<a class="(kd-link|kd-mermaid-link)" href="docs/([a-z0-9][a-z0-9-]{0,63})\.html'
    r'(?:#([^"]*))?">(.*?)</a>',
    re.DOTALL,
)
_KD_EXPORT_HEADING_TAG_RE = re.compile(r'(<h[1-6] id=")([^"]+)(")')
_KD_EXPORT_HASH_HREF_RE = re.compile(r'(href=")#([^"]*)(")')


def _kd_export_build_data_uris(store: KdStore, asset_refs):
    """把被引用图片资产转成 `data:<mime>;base64,...`；>2 MB 逐图告警。

    键为随 Markdown 渲染器产出 `page_prefix=""` 时的 URL（`assets/media/<slug>/<file>`）。
    只接受白名单栅格/SVG 扩展名；路径严格限制在 `store.assets_dir` 内。"""
    uris = {}
    embedded = 0
    warnings = []
    assets_root = store.assets_dir.resolve()
    assets_prefix = str(assets_root) + os.sep
    for ref in asset_refs:
        if not ref.startswith("assets/"):
            continue
        rest = ref[len("assets/"):]
        if not _kd_asset_relpath_ok(rest):
            continue
        mime = KD_EXPORT_IMAGE_MIMES.get(Path(rest).suffix.lower())
        if mime is None:
            continue
        try:
            resolved = (store.assets_dir / rest).resolve()
        except OSError:
            continue
        if resolved != assets_root and not str(resolved).startswith(assets_prefix):
            continue
        if not resolved.is_file():
            continue
        try:
            data = resolved.read_bytes()
        except OSError:
            continue
        if len(data) > KD_EXPORT_BOOK_IMAGE_MAX_BYTES:
            warnings.append(
                {
                    "code": "IMAGE_TOO_LARGE",
                    "message": (
                        f"图片 {ref} 超过 2 MB（{len(data)} 字节），"
                        "仍以 data URI 嵌入"
                    ),
                }
            )
        uri = f"data:{mime};base64," + base64.b64encode(data).decode("ascii")
        uris["assets/media/" + rest] = uri
        embedded += 1
    return uris, embedded, warnings


def _kd_export_embed_images(html_text, data_uris, warnings, missing_seen):
    """把渲染器 `<img class="kd-image" ...>` 换成 data URI；缺失/不支持则占位+告警。

    无法解析或读取的本地图片（`assets/media/...`）不再留下失效的相对 src：
    替换为显式占位文本 `span.kd-export-missing-image` 并追加 `IMAGE_MISSING`
    结构化告警（每个缺失资产一条，保证导出文件仍自包含）。"""
    def replace(match):
        raw_url = html.unescape(match.group(1))
        alt_html = match.group(2)
        uri = data_uris.get(raw_url)
        if uri is not None:
            return (
                '<img class="kd-image" src="'
                + kd_escape_html(uri)
                + '" alt="'
                + alt_html
                + '" loading="lazy">'
            )
        if raw_url.startswith("assets/media/"):
            relpath = "assets/" + raw_url[len("assets/media/"):]
            if relpath not in missing_seen:
                missing_seen.add(relpath)
                warnings.append(
                    {
                        "code": "IMAGE_MISSING",
                        "message": (
                            f"引用的图片缺失、不可读或格式不受支持: {relpath}，"
                            "已替换为占位文本"
                        ),
                    }
                )
            label = alt_html if alt_html.strip() else kd_escape_html("[图片缺失]")
            return (
                '<span class="kd-dangling kd-export-missing-image" title="'
                + kd_escape_html("图片缺失: " + relpath)
                + '">'
                + label
                + "</span>"
            )
        return match.group(0)

    return _KD_EXPORT_IMG_TAG_RE.sub(replace, html_text)


def _kd_export_collect_heading_anchors(html_text: str) -> list:
    """按文档顺序收集渲染后 HTML 的标题锚点原值（去重保序）。"""
    anchors = []
    seen = set()
    for match in _KD_EXPORT_HEADING_TAG_RE.finditer(html_text):
        raw = html.unescape(match.group(2))
        if raw not in seen:
            seen.add(raw)
            anchors.append(raw)
    return anchors


def _kd_export_qualify_headings(html_text: str, namespace: str):
    """标题 id 限定为 `h:<namespace>:<anchor>`（单射、避免跨章/跨书同名标题锚点冲突）。

    前缀 `h:` 与单冒号分隔使 slug/anchor 中的 `--` 不会造成歧义（严格 slug 与
    `kd_anchor_slug` 输出都不含 `:`，且与裸章节 id `<slug>` 天然区分）；同时同步
    该 HTML 内的页内 `href="#anchor"` 链接。返回 (新 HTML, {原锚点: 限定 id})。"""
    anchors = _kd_export_collect_heading_anchors(html_text)
    mapping = {}
    used = set()
    for anchor in anchors:
        base = f"h:{namespace}:{anchor}"
        candidate = base
        index = 2
        while candidate in used:
            candidate = f"{base}-{index}"
            index += 1
        used.add(candidate)
        mapping[anchor] = candidate

    def replace_heading(match):
        raw = html.unescape(match.group(2))
        target = mapping.get(raw)
        if target is None:
            return match.group(0)
        return match.group(1) + kd_escape_html(target) + match.group(3)

    new_html = _KD_EXPORT_HEADING_TAG_RE.sub(replace_heading, html_text)

    def replace_hash(match):
        raw = html.unescape(match.group(2))
        target = mapping.get(raw)
        if target is None:
            return match.group(0)
        return match.group(1) + "#" + kd_escape_html(target) + match.group(3)

    new_html = _KD_EXPORT_HASH_HREF_RE.sub(replace_hash, new_html)
    return new_html, mapping


def _kd_export_out_of_book_link(match):
    """书外目标降级为非导航文本：普通链接 → span.kd-dangling；Mermaid 节点 →
    非链接 g.kd-mermaid-node（SVG 内合法），绝不留 `docs/*.html` 死链。"""
    link_class = match.group(1)
    inner = match.group(4)
    if link_class == "kd-mermaid-link":
        return '<g class="kd-mermaid-node">' + inner + "</g>"
    return '<span class="kd-dangling">' + inner + "</span>"


def _kd_export_rewrite_links(html_text, chapter_slugs, chapter_heading_maps):
    """单一导出链接策略（普通 `.kd-link` 与 Mermaid `.kd-mermaid-link` 同一规则）：

    - 书内章节目标 → 本文件锚点 `#<slug>`；带标题片段且目标章存在该标题 →
      `#h:<slug>:<标题锚点>`（章内限定 id）；
    - 书外目标 → 非导航文本，不留下相对 `docs/<slug>.html` 死链。"""
    def replace(match):
        link_class = match.group(1)
        slug = match.group(2)
        fragment = match.group(3)
        inner = match.group(4)
        if slug not in chapter_slugs:
            return _kd_export_out_of_book_link(match)
        href = "#" + slug
        if fragment:
            anchor = html.unescape(fragment)
            qualified = chapter_heading_maps.get(slug, {}).get(anchor)
            if qualified is not None:
                href = "#" + qualified
        return (
            '<a class="'
            + link_class
            + '" href="'
            + kd_escape_html(href)
            + '">'
            + inner
            + "</a>"
        )

    return _KD_EXPORT_LINK_TAG_RE.sub(replace, html_text)


def _kd_export_book(store: KdStore, book_id: str, out_path: Path) -> dict:
    """E1：单本自包含 HTML（章节按阅读序渲染 + 目录导航 + script-inert data URI 图片）。"""
    validate_slug(book_id)
    book_path = store.books_dir / f"{book_id}.md"
    if not book_path.is_file():
        raise KdNotFoundError(f"书籍不存在: {book_id}")
    book = parse_book_text(book_path.read_text(encoding="utf-8"), book_id=book_id)
    category_labels, _category_invalid = kd_load_category_labels(store)
    book_category = kd_category_label(category_labels, book.category)
    docs, _invalid_docs = scan_docs(store)
    doc_by_slug = {doc.slug: doc for doc in docs}
    known = set(doc_by_slug)
    aliases = {}
    for doc in docs:
        for alias in doc.legacy_slugs:
            if alias not in known and alias not in aliases:
                aliases[alias] = doc.slug
    titles = {slug: doc.title for slug, doc in doc_by_slug.items()}
    chapter_entries = []
    chapter_slugs = set()
    for _part_title, entries in book.parts:
        for entry in entries:
            if entry.target_slug in chapter_slugs:
                continue
            doc = doc_by_slug.get(entry.target_slug)
            if doc is None:
                continue
            chapter_slugs.add(entry.target_slug)
            chapter_entries.append(doc)
    asset_refs = set(kd_extract_asset_refs(book.intro or ""))
    for doc in chapter_entries:
        asset_refs.update(kd_extract_asset_refs(doc.body))
    data_uris, embedded_count, warnings = _kd_export_build_data_uris(
        store, sorted(asset_refs)
    )

    # 第一遍：渲染各章/导言并收集标题锚点，再把标题 id 章内限定（`h:<slug>:<anchor>`），
    # 保证同名标题跨章不冲突且 `[[slug#heading]]` / 目录条目可精确锚定。
    prepared_chapters = []
    chapter_heading_maps = {}
    for doc in chapter_entries:
        raw_html = kd_render_markdown(
            doc.body,
            page_prefix="",
            known_slugs=known,
            slug_aliases=aliases,
        )
        qualified_html, heading_map = _kd_export_qualify_headings(
            raw_html, doc.slug
        )
        chapter_heading_maps[doc.slug] = heading_map
        prepared_chapters.append((doc, qualified_html))
    intro_raw = kd_render_markdown(
        book.intro or "",
        page_prefix="",
        known_slugs=known,
        slug_aliases=aliases,
    )
    intro_qualified, _intro_map = _kd_export_qualify_headings(intro_raw, "~intro")
    missing_seen = set()

    def finalize_html(html_text):
        embedded_html = _kd_export_embed_images(
            html_text, data_uris, warnings, missing_seen
        )
        return _kd_export_rewrite_links(
            embedded_html, chapter_slugs, chapter_heading_maps
        )

    nav_parts = []
    for part_title, entries in book.parts:
        if part_title is not None:
            nav_parts.append(
                '<div class="kd-book-part">' + kd_escape_html(part_title) + "</div>"
            )
        nav_parts.append('<ol class="kd-book-toc">')
        for entry in entries:
            target = entry.target_slug
            display = entry.display or titles.get(target, target)
            gloss_html = (
                ' <span class="kd-book-gloss">— '
                + kd_escape_html(entry.gloss)
                + "</span>"
                if entry.gloss
                else ""
            )
            if target in chapter_heading_maps:
                href = "#" + target
                if entry.heading:
                    anchor = kd_anchor_slug(entry.heading)
                    qualified = chapter_heading_maps[target].get(anchor)
                    if qualified is not None:
                        href = "#" + qualified
                link = (
                    '<a class="kd-link" href="'
                    + kd_escape_html(href)
                    + '">'
                    + kd_escape_html(display)
                    + "</a>"
                )
            else:
                link = (
                    '<span class="kd-dangling">'
                    + kd_escape_html(display)
                    + "</span>"
                )
            nav_parts.append("<li>" + link + gloss_html + "</li>")
        nav_parts.append("</ol>")

    intro_html = finalize_html(intro_qualified)
    summary_html = (
        '<p class="kd-book-summary">'
        + kd_escape_html(book.summary)
        + "</p>"
        if book.summary
        else ""
    )
    book_section = (
        f'<article class="kd-export-book" data-book-id="{kd_escape_html(book.book_id)}">'
        f"<header><h1>{kd_escape_html(book.title)}</h1>"
        '<div class="kd-doc-meta">'
        f'<span class="kd-category">{kd_escape_html(book_category)}</span>'
        f'<span class="kd-updated">更新于 {kd_escape_html(book.updated_at)}</span>'
        "</div></header>"
        + summary_html
        + f'<div class="kd-book-intro">{intro_html}</div>'
        + '<nav class="kd-book-nav"><h2>阅读目录</h2>'
        + "".join(nav_parts)
        + "</nav></article>"
    )
    chapter_parts = []
    for doc, qualified_html in prepared_chapters:
        pending = count_pending_captures(store, doc.slug)
        effective = derive_effective_status(doc.status, pending)
        pending_label = "待整理" if effective == KD_STATUS_RAW else "已整理"
        body_html = finalize_html(qualified_html)
        chapter_parts.append(
            f'<section class="kd-export-chapter" id="{kd_escape_html(doc.slug)}">'
            f'<header class="kd-doc-header"><h1>{kd_escape_html(doc.title)}</h1>'
            '<div class="kd-doc-meta">'
            f'<span class="kd-category">{kd_escape_html(kd_category_label(category_labels, doc.category))}</span>'
            f'<span class="kd-status">{kd_escape_html(pending_label)}</span>'
            f'<span class="kd-updated">更新于 {kd_escape_html(doc.updated_at)}</span>'
            "</div></header>"
            f'<div class="kd-doc-body">{body_html}</div>'
            "</section>"
        )
    title_html = kd_escape_html(f"{book.title} · {book_category} — KnowledgeDock")
    document = (
        "<!DOCTYPE html>\n"
        '<html lang="zh-CN">\n<head>\n<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<title>{title_html}</title>\n"
        f"<style>\n{_KD_SITE_CSS}{_KD_EXPORT_EXTRA_CSS}</style>\n"
        "</head>\n<body>\n"
        '<main class="kd-export">\n'
        + book_section
        + "\n"
        + "\n".join(chapter_parts)
        + "\n</main>\n</body>\n</html>\n"
    )
    if out_path.exists() and out_path.is_dir():
        raise KdInvalidInputError(f"--out 必须是文件路径: {out_path}")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(out_path, document)
    return {
        "mode": "book",
        "path": str(out_path.resolve()),
        "book_id": book.book_id,
        "chapters": len(chapter_parts),
        "images_embedded": embedded_count,
        "bytes": out_path.stat().st_size,
        "warnings": warnings,
    }


def _kd_export_path_within(child: Path, parent: Path) -> bool:
    """child 等于 parent 或位于 parent 子树内（均为已 resolve 路径）。"""
    return child == parent or str(child).startswith(str(parent) + os.sep)


def _kd_export_site_validate_out(store: KdStore, out_dir: Path) -> None:
    """`--site` 目标目录与 store 方寸的破坏性重叠检查（在追赶/写入前 fail closed）：

    - 目标是 `store.root` 本身或其祖先（替换会搬走/清空整个 Markdown SSOT）；
    - 目标与 `store.state_dir` 或 `store.site_dir` 相等、包含或被包含
      （会摧毁标记/DB/站点源或让暂存与源重叠）；
    - 目标与任一 SSOT 目录（docs/books/captures/assets）相等、包含或被包含
      （整体替换会永久删除其中的源文档；store 的兄弟目录仍合法）。"""
    root = store.root.resolve()
    if _kd_export_path_within(root, out_dir):
        raise KdInvalidInputError(
            f"--out 不得等于或包含 store 根目录: {out_dir}（store={root}）"
        )
    guards = (
        (store.state_dir, "状态目录"),
        (store.site_dir, "站点目录"),
        (store.docs_dir, "docs 目录"),
        (store.books_dir, "books 目录"),
        (store.captures_dir, "captures 目录"),
        (store.assets_dir, "assets 目录"),
    )
    for raw_guarded, label in guards:
        guarded = raw_guarded.resolve()
        if _kd_export_path_within(out_dir, guarded) or _kd_export_path_within(
            guarded, out_dir
        ):
            raise KdInvalidInputError(
                f"--out 不得与 store {label} 重叠: {out_dir}（{guarded}）"
            )


def _kd_export_site_doc_backlinks(conn, slug: str, current: dict, known: set) -> list:
    """与站点刷新同口径读取 `site_edges`（kind='doc'）入链源（不含自身）。"""
    targets = [
        slug,
        *[alias for alias in current[slug]["legacy"] if alias not in known],
    ]
    placeholders = ",".join("?" * len(targets))
    rows = conn.execute(
        "SELECT DISTINCT source FROM site_edges"
        f" WHERE kind = ? AND target IN ({placeholders}) ORDER BY source",
        (_KD_SITE_EDGE_KIND_DOC, *targets),
    ).fetchall()
    return [
        row["source"]
        for row in rows
        if row["source"] in current and row["source"] != slug
    ]


def _kd_export_site_media_coverage(conn):
    """`site_asset_refs` → `(covered_media, exclusive_media)` 站点相对路径集合。

    covered：任一 owner（`doc:` / `book:` / `capture:`）有行的资产映射为
    `assets/media/<rest>`——媒体镜像完全由资产引用驱动，暂存树里没有对应行的
    媒体文件是回滚/删除态残留（孤儿镜像），默认导出必须省略。
    exclusive：全部 owner 均 `capture:` 前缀的资产（待整理素材独占，默认不复制）。"""
    capture_prefix = _kd_site_owner_capture("")
    owners_by_asset = {}
    for row in conn.execute("SELECT asset, owner FROM site_asset_refs"):
        owners_by_asset.setdefault(row["asset"], []).append(row["owner"])
    covered = set()
    exclusive = set()
    for asset, owners in owners_by_asset.items():
        if not owners or not asset.startswith("assets/"):
            continue
        rest = asset[len("assets/"):]
        if not _kd_asset_relpath_ok(rest):
            continue
        relpath = "assets/media/" + rest
        covered.add(relpath)
        if all(owner.startswith(capture_prefix) for owner in owners):
            exclusive.add(relpath)
    return covered, exclusive


def _kd_export_site_strip_plan(store: KdStore) -> dict:
    """默认 `--site` 导出剥离计划：{slug: 剥离后文档页 HTML} + 独占媒体路径集合。

    读取派生 SQLite 的 `site_docs`/`site_asset_refs` 与 `docs`/`books`/`captures`
    快照，复用 M2 渲染契约 `_kd_site_render_doc_page(..., include_captures=False)`：
    与本地预览页唯一的字节差是文末 `<details class="kd-pending-captures">…</details>`
    区块（导航/元信息/反链输入同源，零漂移）。"""
    conn = _kd_open_index_read(store)
    if conn is None:
        raise KdError(
            "默认 export --site 需要派生索引判定待整理素材，但索引不可用；"
            "请先运行 knowledgedock index，或显式使用 --include-pending"
        )
    try:
        covered_media, exclusive_media = _kd_export_site_media_coverage(conn)
        pending_labels = {
            row["slug"]: row["category_label"]
            for row in conn.execute(
                "SELECT slug, category_label, captures_sig FROM site_docs"
            )
            if row["captures_sig"]
        }
        if not pending_labels:
            return {
                "pages": {},
                "exclusive_media": exclusive_media,
                "covered_media": covered_media,
            }
        current = _kd_site_load_current_docs(conn)
        books = _kd_site_load_current_books(conn)
        captures_by_slug = _kd_site_load_captures(conn)
        titles = {slug: row["title"] for slug, row in current.items()}
        known = set(current)
        aliases = {}
        for slug in sorted(current):
            for alias in current[slug]["legacy"]:
                if alias not in known and alias not in aliases:
                    aliases[alias] = slug
        resolved_books = {}
        for book_id in sorted(books):
            resolved_books[book_id] = _kd_site_resolve_book_entries(
                books[book_id], known=known, aliases=aliases, titles=titles
            )
        book_pagers = _kd_site_book_pagers(books, resolved_books)
        pages = {}
        for slug in sorted(pending_labels):
            if slug not in current:
                continue
            path = store.docs_dir / f"{slug}.md"
            try:
                doc = parse_doc_text(path.read_bytes().decode("utf-8"), slug=slug)
            except (
                KdYamlError,
                KdInvalidInputError,
                UnicodeDecodeError,
                OSError,
            ) as exc:
                raise KdError(
                    "默认 export --site 无法重渲染文档页以剥离待整理素材: "
                    f"docs/{slug}.md 解析失败（{type(exc).__name__}: {exc}）"
                )
            pages[slug] = _kd_site_render_doc_page(
                doc,
                pending=current[slug]["pending"],
                backlinks=_kd_export_site_doc_backlinks(
                    conn, slug, current, known
                ),
                titles=titles,
                known=known,
                aliases=aliases,
                category_label=pending_labels[slug],
                pagers=book_pagers.get(slug, ()),
                captures=captures_by_slug.get(slug, ()),
                include_captures=False,
            )
        return {
            "pages": pages,
            "exclusive_media": exclusive_media,
            "covered_media": covered_media,
        }
    except sqlite3.Error as exc:
        raise KdError(f"默认 export --site 读取派生站点状态失败: {exc}")
    finally:
        conn.close()


def _kd_export_site_prune_uncovered_media(site_root: Path, covered_media) -> None:
    """删除暂存树 `assets/media/**` 中无 `site_asset_refs` 行覆盖的孤儿媒体文件。

    镜像只由资产引用驱动；无行覆盖的媒体即回滚/删除态残留（默认导出省略）。
    删除失败向上抛（fail-closed，暂存清理仍由外层 finally 负责）。"""
    media_root = site_root / "assets" / "media"
    if not media_root.is_dir():
        return
    removed = False
    for path in sorted(media_root.rglob("*")):
        if not path.is_file():
            continue
        relpath = path.relative_to(site_root).as_posix()
        if relpath in covered_media:
            continue
        try:
            path.unlink()
        except OSError as exc:
            raise KdError(
                f"默认 export --site 无法移除无引用覆盖的孤儿媒体: {relpath} ({exc})"
            )
        removed = True
    if removed:
        _kd_prune_empty_site_dirs(media_root)


def _kd_export_site_leaked_pending_pages(site_root: Path) -> list:
    """暂存树 `docs/*.html` 中仍含待整理素材预览标记的页面 slug（一致性哨兵）。

    默认剥离重渲染过的页面必然无标记；仍有命中的页面证明站点树与派生索引状态
    不一致（此前某次刷新在页面/媒体落盘后、SQLite COMMIT 前失败并回滚）。
    读取失败按命中处理（fail-closed）。"""
    docs_root = site_root / "docs"
    if not docs_root.is_dir():
        return []
    leaked = []
    for path in sorted(docs_root.glob("*.html")):
        try:
            data = path.read_bytes()
        except OSError:
            leaked.append(path.stem)
            continue
        if KD_EXPORT_PENDING_MARKER in data:
            leaked.append(path.stem)
    return leaked


def _kd_export_site_copy_ignore(site_dir: Path, skip_relpaths):
    """`shutil.copytree` ignore 回调：跳过站点相对 posix 路径集合中的文件。"""
    def ignore(directory, names):
        rel_dir = Path(directory).relative_to(site_dir).as_posix()
        skipped = set()
        for name in names:
            relpath = name if rel_dir == "." else f"{rel_dir}/{name}"
            if relpath in skip_relpaths:
                skipped.add(name)
        return skipped

    return ignore


def _kd_export_site(
    store: KdStore, out_dir: Path, include_pending: bool = False
) -> dict:
    """`knowledgedock export --site --out <dir> [--include-pending]`：先增量追赶，再以暂存
    目录整体替换目标目录。

    默认（未传 `--include-pending`）剥离隐私面：含待整理素材的文档页经 M2 渲染
    契约重渲染为无 `<details class="kd-pending-captures">` 版本，且不复制仅由
    `capture:` 独占引用的媒体，并省略暂存树 `assets/media/**` 中无当前
    `site_asset_refs` 行覆盖的孤儿媒体（回滚/删除态残留）；默认路径三层
    fail-closed：派生刷新返回 warning 直接拒绝；暂存树 `docs/*.html` 仍命中
    待整理素材标记（站点树与站点表发散）同样拒绝；无覆盖的孤儿媒体一律不进
    输出。`--include-pending` 保留本地预览原样。重复导出到
    同一目标时以完整新树替换旧树（旧导出里已删除的文档页面不会残留）。
    安全约束：目标与 store 根/`.kd` 状态目录/站点目录/SSOT 目录重叠时先 fail closed（exit 7，
    0 写入）；暂存目录用 `tempfile.mkdtemp` 独占创建（只清理自有路径）；完整重命名
    序列被 `BaseException` 覆盖，失败/中断时恢复旧树并清理自有暂存目录。"""
    out_dir = Path(out_dir).expanduser().resolve()
    if out_dir.parent == out_dir:
        raise KdInvalidInputError(f"--out 不能是文件系统根目录: {out_dir}")
    _kd_export_site_validate_out(store, out_dir)
    if out_dir.exists() and not out_dir.is_dir():
        raise KdInvalidInputError(f"--out 必须是目录路径: {out_dir}")
    _summary, warning = _kd_flush_derived(store)
    if warning and not include_pending:
        raise KdError(
            "默认 export --site 需要完整的派生刷新（隐私剥离 fail-closed）："
            f"{warning}；请先运行 knowledgedock index 追赶成功后重试，"
            "或显式使用 --include-pending 导出当前本地预览快照"
        )
    site_dir = store.site_dir
    if not (site_dir / "index.html").is_file():
        raise KdError(
            f"站点尚未生成（{site_dir}/index.html 缺失）：{warning or '刷新失败'}"
        )
    strip_plan = None if include_pending else _kd_export_site_strip_plan(store)
    parent = out_dir.parent
    parent.mkdir(parents=True, exist_ok=True)
    # 独占创建并拥有暂存目录（mkdtemp 原子 O_EXCL，外来同名目录不可能被误删/覆盖）
    staging = Path(
        tempfile.mkdtemp(
            dir=str(parent), prefix=f".{out_dir.name}.kd-export-staging-"
        )
    )
    backup = None
    moved_old = False
    installed = False
    try:
        if strip_plan is None:
            shutil.copytree(site_dir, staging, dirs_exist_ok=True)
        else:
            ignore = _kd_export_site_copy_ignore(
                site_dir, strip_plan["exclusive_media"]
            )
            shutil.copytree(
                site_dir, staging, dirs_exist_ok=True, ignore=ignore
            )
            for slug, page_html in strip_plan["pages"].items():
                _kd_site_write_text(
                    staging / "docs" / f"{slug}.html", page_html, force=True
                )
            _kd_export_site_prune_uncovered_media(
                staging, strip_plan["covered_media"]
            )
            _kd_prune_empty_site_dirs(staging / "assets" / "media")
            leaked_pages = _kd_export_site_leaked_pending_pages(staging)
            if leaked_pages:
                raise KdError(
                    "默认 export --site 检测到站点页面与派生索引不一致"
                    "（仍含待整理素材预览）: "
                    + ", ".join(f"docs/{slug}.html" for slug in leaked_pages)
                    + "；请运行 knowledgedock index --rebuild 重建站点后重试，"
                    "或显式使用 --include-pending 导出当前本地预览快照"
                )
        if out_dir.exists():
            backup = parent / (
                f".{out_dir.name}.kd-export-old-{os.getpid()}-{uuid.uuid4().hex}"
            )
            while backup.exists():
                backup = parent / (
                    f".{out_dir.name}.kd-export-old-{os.getpid()}-"
                    f"{uuid.uuid4().hex}"
                )
            moved_old = True  # 先置位：rename 返回后立即被信号打断也能恢复
            os.rename(str(out_dir), str(backup))
        os.rename(str(staging), str(out_dir))
        installed = True
    except BaseException:
        if moved_old and backup is not None and backup.exists():
            if installed:
                # 新树已就位：旧树备份不再需要
                shutil.rmtree(backup, ignore_errors=True)
            elif not out_dir.exists():
                try:
                    os.rename(str(backup), str(out_dir))
                except OSError:
                    pass
            # 未安装且目标被别物占据：备份是原输出树的唯一副本，留在隐藏路径供手工恢复
        raise
    finally:
        if staging.exists():  # 仅清理本次 mkdtemp 独占创建的暂存目录
            shutil.rmtree(staging, ignore_errors=True)
    if moved_old and backup is not None:
        shutil.rmtree(backup, ignore_errors=True)
    out_files = [path for path in out_dir.rglob("*") if path.is_file()]
    total_bytes = sum(path.stat().st_size for path in out_files)
    result = {
        "mode": "site",
        "path": str(out_dir),
        "files_copied": len(out_files),
        "bytes": total_bytes,
    }
    if warning:
        result["derived_sync_warning"] = warning
    return result


def _kd_export_zip(store: KdStore, out_path: Path) -> dict:
    """`knowledgedock export --zip --out <file.zip>`：SSOT 导出备份 + manifest-sha256.txt（不含 .kd/）。

    边流式写入 zip 边计算该文件摘要（单次读取：manifest 描述的就是归档中的同一批
    字节，不存在读写两次之间的竞态窗口）；条目顺序为全局排序的 store 相对路径。
    `categories.json`（存在时）也进入 zip 根与 manifest，供手动解压恢复分类标签。"""
    if out_path.exists() and out_path.is_dir():
        raise KdInvalidInputError(f"--out 必须是 zip 文件路径: {out_path}")
    entries = []
    for dirname in KD_EXPORT_ZIP_DIRS:
        base = store.root / dirname
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*")):
            if path.is_symlink() or not path.is_file():
                continue
            entries.append((path.relative_to(store.root).as_posix(), path))
    categories_path = store.categories_path
    if categories_path.is_file() and not categories_path.is_symlink():
        entries.append((KD_CATEGORIES_JSON, categories_path))
    entries.sort(key=lambda item: item[0])
    manifest_lines = []
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.parent / (out_path.name + f".tmp.{os.getpid()}")
    try:
        with zipfile.ZipFile(
            str(tmp_path), "w", compression=zipfile.ZIP_DEFLATED
        ) as archive:
            for relpath, path in entries:
                digest = hashlib.sha256()
                with open(str(path), "rb") as source:
                    with archive.open(relpath, "w") as target:
                        while True:
                            chunk = source.read(65536)
                            if not chunk:
                                break
                            digest.update(chunk)
                            target.write(chunk)
                manifest_lines.append(f"{digest.hexdigest()}  {relpath}")
            manifest_text = "\n".join(manifest_lines) + (
                "\n" if manifest_lines else ""
            )
            archive.writestr(KD_EXPORT_ZIP_MANIFEST_NAME, manifest_text)
        os.replace(str(tmp_path), str(out_path))
    except BaseException:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise
    return {
        "mode": "zip",
        "path": str(out_path.resolve()),
        "files": len(entries),
        "manifest_entries": len(manifest_lines),
        "bytes": out_path.stat().st_size,
    }


def cmd_export(args):
    """`knowledgedock export (--book <id> | --site [--include-pending] | --zip) --out <path>`
    （三模式互斥；`--include-pending` 仅允许与 `--site` 组合）。"""
    store = _kd_resolve_cli_store(args)
    out = getattr(args, "out", None)
    if not out:
        raise KdUsageError("export 需要 --out <path>")
    book_id = getattr(args, "book", None)
    mode_site = bool(getattr(args, "site", False))
    mode_zip = bool(getattr(args, "zip", False))
    include_pending = bool(getattr(args, "include_pending", False))
    chosen = sum(
        1 for flag in (book_id is not None, mode_site, mode_zip) if flag
    )
    if chosen != 1:
        raise KdUsageError("export 必须且只能指定 --book <id> / --site / --zip 之一")
    if include_pending and not mode_site:
        raise KdUsageError("--include-pending 仅可与 --site 组合")
    out_path = Path(out).expanduser()
    if book_id is not None:
        result = _kd_export_book(store, book_id, out_path)
    elif mode_site:
        result = _kd_export_site(
            store, out_path, include_pending=include_pending
        )
    else:
        result = _kd_export_zip(store, out_path)
    payload = {
        "schema_version": KD_SCHEMA_VERSION,
        "status": "OK",
        "store_root": str(store.root),
    }
    payload.update(result)
    return payload, KD_EXIT_OK

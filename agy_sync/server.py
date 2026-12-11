"""Unified ThreadingHTTPServer serving the local Web UI (/api/*) and LAN peer sync (/lan/*)."""

from __future__ import annotations

import base64
import hmac
import json
import mimetypes
import secrets
import socket
import sys
import tempfile
import threading
import uuid
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlparse

from . import __version__
from .lan_sync import (
    DEFAULT_DISCOVERY_PORT,
    DEFAULT_HTTP_PORT,
    LanClient,
    LanDiscovery,
    LanSyncError,
    PinAuthManager,
    PinRateLimitError,
    get_local_ipv4_addresses,
)
from .paths import AntigravityPaths, detect_antigravity_version
from .proto_wire import ProtoWireError
from .safety import (
    SafetyError,
    delete_snapshot,
    detect_running_antigravity_processes,
    list_snapshots,
    preview_rollback,
    prune_snapshots,
    restore_snapshot,
    validate_summaries_schema,
)
from .settings import load_settings, save_settings
from .store import (
    StoreError,
    compare_catalogs,
    export_bundle,
    import_bundle,
    inspect_bundle,
    list_conversations,
    list_projects,
    move_conversations,
    register_project,
)
from .transcript import (
    read_artifact_content,
    read_conversation_detail,
    render_conversation_markdown,
    search_conversations_fts,
)


STATIC_DIR = (
    Path(getattr(sys, "_MEIPASS")) / "agy_sync" / "static"
    if hasattr(sys, "_MEIPASS")
    else Path(__file__).parent / "static"
)

MAX_JSON_BODY_BYTES = 16 * 1024 * 1024       # 16 MB for JSON payloads
MAX_BUNDLE_BYTES = 512 * 1024 * 1024         # 512 MB for .agysync.zip uploads


class PayloadTooLargeError(ValueError):
    """Raised when an HTTP request body exceeds configured size limits."""


class AgySyncApp:
    """Application container shared across HTTP handler threads."""

    def __init__(
        self,
        paths: AntigravityPaths | None = None,
        *,
        http_port: int = DEFAULT_HTTP_PORT,
        discovery_port: int = DEFAULT_DISCOVERY_PORT,
        initial_pin: str | None = None,
        enable_discovery: bool = True,
        device_name: str | None = None,
        skip_process_check: bool = False,
    ) -> None:
        self.paths = paths or AntigravityPaths.default()
        self.http_port = http_port
        self.discovery_port = discovery_port
        self.device_id = str(uuid.uuid4())
        self.device_name = device_name or socket.gethostname()
        self.skip_process_check = skip_process_check
        self.pin_auth = PinAuthManager(initial_pin=initial_pin)
        self.local_csrf_token = secrets.token_urlsafe(32)
        self.enable_discovery = enable_discovery
        self.discovery = (
            LanDiscovery(self.device_id, self.device_name, self.http_port, self.discovery_port)
            if enable_discovery
            else None
        )
        self._write_lock = threading.Lock()
        self._temp_dir = Path(tempfile.mkdtemp(prefix="agysync_uploads_"))
        self._uploads: dict[str, Path] = {}
        self._peer_tokens: dict[str, str] = {}  # "host:port" -> token

    def start_background(self) -> None:
        if self.discovery:
            self.discovery.start()

    def stop_background(self) -> None:
        if self.discovery:
            self.discovery.stop()

    def get_antigravity_status(self) -> dict[str, Any]:
        process_check_error = ""
        if self.skip_process_check:
            running = []
            antigravity_running = False
        else:
            try:
                running = detect_running_antigravity_processes()
                antigravity_running = bool(running)
            except SafetyError as exc:
                # Fail-closed: treat unknown process status as blocked
                running = []
                antigravity_running = True
                process_check_error = str(exc)
        schema_ok = True
        schema_error = ""
        try:
            validate_summaries_schema(self.paths)
        except Exception as exc:
            schema_ok = False
            schema_error = str(exc)
        ver_info = detect_antigravity_version()
        return {
            "antigravity_running": antigravity_running,
            "running_processes": [{"name": p.name, "pid": p.pid} for p in running],
            "process_check_error": process_check_error,
            "schema_ok": schema_ok,
            "schema_error": schema_error,
            "antigravity_version": ver_info.get("version") or "",
            "antigravity_version_source": ver_info.get("source") or "",
            "agy_sync_version": __version__,
        }

    def allocate_uploaded_bundle_path(self) -> tuple[str, Path]:
        upload_id = uuid.uuid4().hex
        p = self._temp_dir / f"{upload_id}.agysync.zip"
        self._uploads[upload_id] = p
        return upload_id, p

    def save_uploaded_bundle(self, data: bytes) -> tuple[str, Path]:
        upload_id, p = self.allocate_uploaded_bundle_path()
        p.write_bytes(data)
        return upload_id, p

    def get_uploaded_bundle(self, upload_id: str) -> Path:
        p = self._uploads.get(upload_id)
        if not p or not p.exists():
            raise StoreError("临时上传文件已过期或不存在，请重新选择文件。")
        return p


def _make_handler(app: AgySyncApp) -> type[BaseHTTPRequestHandler]:
    class AgySyncHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            # Keep terminal output clean
            return

        def _is_loopback(self) -> bool:
            ip = self.client_address[0]
            return ip in ("127.0.0.1", "::1", "::ffff:127.0.0.1")

        def _read_body(self, max_bytes: int = MAX_JSON_BODY_BYTES) -> bytes:
            raw_len = self.headers.get("Content-Length", "0") or "0"
            try:
                length = int(raw_len)
            except ValueError as exc:
                raise StoreError("无效的 Content-Length 头。") from exc
            if length < 0:
                raise StoreError("无效的 Content-Length 头。")
            if length > max_bytes:
                raise PayloadTooLargeError(
                    f"请求体过大（{length} 字节），超出上限 {max_bytes // (1024 * 1024)} MB。"
                )
            if length == 0:
                return b""
            return self.rfile.read(length)

        def _read_body_to_file(self, dest: Path, max_bytes: int = MAX_BUNDLE_BYTES) -> int:
            """Stream request body in 256 KB chunks directly to disk with strict size enforcement."""
            raw_len = self.headers.get("Content-Length", "0") or "0"
            try:
                length = int(raw_len)
            except ValueError as exc:
                raise StoreError("无效的 Content-Length 头。") from exc
            if length <= 0:
                return 0
            if length > max_bytes:
                raise PayloadTooLargeError(
                    f"上传包体积过大（{length / (1024 * 1024):.1f} MB），超出上限 {max_bytes // (1024 * 1024)} MB。"
                )
            dest.parent.mkdir(parents=True, exist_ok=True)
            remaining = length
            written = 0
            with dest.open("wb") as fh:
                while remaining > 0:
                    chunk = self.rfile.read(min(262144, remaining))
                    if not chunk:
                        break
                    fh.write(chunk)
                    remaining -= len(chunk)
                    written += len(chunk)
            return written

        def _read_json(self) -> dict[str, Any]:
            raw = self._read_body()
            if not raw:
                return {}
            try:
                return json.loads(raw.decode("utf-8"))
            except Exception as exc:
                raise StoreError(f"无效的 JSON 请求体: {exc}") from exc

        def _send_json(self, data: Any, status: int = HTTPStatus.OK) -> None:
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_bytes(
            self,
            data: bytes,
            content_type: str,
            *,
            status: int = HTTPStatus.OK,
            download_filename: str | None = None,
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            if download_filename:
                self.send_header(
                    "Content-Disposition", f'attachment; filename="{download_filename}"'
                )
            self.end_headers()
            self.wfile.write(data)

        def _allowed_local_hosts(self) -> set[str]:
            p = app.http_port
            return {
                f"127.0.0.1:{p}",
                f"localhost:{p}",
                f"[::1]:{p}",
                "127.0.0.1",
                "localhost",
                "[::1]",
            }

        def _require_loopback(self) -> bool:
            if not self._is_loopback():
                self._send_json(
                    {"error": "本地管理界面仅允许本机 (127.0.0.1) 访问。"},
                    status=HTTPStatus.FORBIDDEN,
                )
                return False
            host = (self.headers.get("Host") or "").strip().lower()
            if not host or host not in self._allowed_local_hosts():
                self._send_json(
                    {"error": f"缺少或非法的本地 Host 头（防 DNS Rebinding 保护）: {host or '(空)'}"},
                    status=HTTPStatus.FORBIDDEN,
                )
                return False
            return True

        def _require_local_csrf(self, *, expect_content_types: tuple[str, ...]) -> bool:
            """Protect local /api/* POST endpoints from cross-origin browser requests and DNS rebinding."""
            origin = (self.headers.get("Origin") or "").strip().lower()
            if origin:
                allowed_origins = {
                    f"http://127.0.0.1:{app.http_port}",
                    f"http://localhost:{app.http_port}",
                    f"http://[::1]:{app.http_port}",
                }
                if origin not in allowed_origins:
                    self._send_json(
                        {"error": f"拒绝跨源请求 Origin: {origin}"},
                        status=HTTPStatus.FORBIDDEN,
                    )
                    return False

            ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if ctype not in expect_content_types:
                self._send_json(
                    {
                        "error": f"不支持的 Content-Type: {ctype or '(空)'}，要求 {', '.join(expect_content_types)}"
                    },
                    status=HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
                )
                return False

            csrf = (self.headers.get("X-AGY-CSRF") or "").strip()
            if not csrf or not hmac.compare_digest(csrf, app.local_csrf_token):
                self._send_json(
                    {"error": "缺少或无效的本地 CSRF 校验令牌，请刷新本地控制台页面后重试。"},
                    status=HTTPStatus.FORBIDDEN,
                )
                return False
            return True

        def _require_lan_token(self) -> bool:
            token = self.headers.get("X-AGY-Token")
            if not app.pin_auth.verify_token(token, self.client_address[0]):
                self._send_json(
                    {"error": "未授权或会话令牌已过期：请使用当前 6 位 PIN 码重新配对。"},
                    status=HTTPStatus.UNAUTHORIZED,
                )
                return False
            return True

        def _handle_error(self, exc: Exception) -> None:
            if isinstance(exc, (ConnectionAbortedError, ConnectionResetError, BrokenPipeError)):
                # Client closed connection early (e.g. browser reload/abort); ignore silently
                return
            if isinstance(exc, SafetyError):
                self._send_json({"error": str(exc)}, status=HTTPStatus.CONFLICT)
            elif isinstance(exc, PayloadTooLargeError):
                self._send_json({"error": str(exc)}, status=HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
            elif isinstance(exc, PinRateLimitError):
                self._send_json({"error": str(exc)}, status=HTTPStatus.TOO_MANY_REQUESTS)
            elif isinstance(exc, (StoreError, ProtoWireError, ValueError)):
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            elif isinstance(exc, LanSyncError):
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_GATEWAY)
            else:
                self._send_json(
                    {"error": f"内部错误: {type(exc).__name__}: {exc}"},
                    status=HTTPStatus.INTERNAL_SERVER_ERROR,
                )

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)
            try:
                # ---- LAN peer endpoints ----
                if path == "/lan/ping":
                    st = app.get_antigravity_status()
                    self._send_json(
                        {
                            "app": "agy-sync",
                            "version": __version__,
                            "agy_sync_version": __version__,
                            "antigravity_version": st["antigravity_version"],
                            "device_id": app.device_id,
                            "device_name": app.device_name,
                            "http_port": app.http_port,
                            "antigravity_running": st["antigravity_running"],
                            "schema_ok": st["schema_ok"],
                        }
                    )
                    return

                if path == "/lan/catalog":
                    if not self._require_lan_token():
                        return
                    st = app.get_antigravity_status()
                    self._send_json(
                        {
                            "device_id": app.device_id,
                            "device_name": app.device_name,
                            "agy_sync_version": __version__,
                            "antigravity_version": st["antigravity_version"],
                            "antigravity_running": st["antigravity_running"],
                            "schema_ok": st["schema_ok"],
                            "projects": [p.to_dict() for p in list_projects(app.paths)],
                            "conversations": list_conversations(app.paths, include_hashes=True),
                        }
                    )
                    return

                # ---- Local-only UI & API endpoints ----
                if not self._require_loopback():
                    return

                if path == "/api/status":
                    st = app.get_antigravity_status()
                    snaps = list_snapshots(app.paths)
                    self._send_json(
                        {
                            "version": __version__,
                            "device_id": app.device_id,
                            "device_name": app.device_name,
                            "http_port": app.http_port,
                            "lan_ips": get_local_ipv4_addresses(),
                            "pin": app.pin_auth.pin,
                            "gemini_root": str(app.paths.gemini_root),
                            "backup_root": str(app.paths.backup_root),
                            "settings": load_settings(app.paths),
                            **st,
                            "projects": [p.to_dict() for p in list_projects(app.paths)],
                            "conversations": list_conversations(app.paths, include_hashes=True),
                            "peers": app.discovery.list_peers() if app.discovery else [],
                            "snapshots": snaps,
                            "snapshots_total_size": sum(int(s.get("size_bytes") or 0) for s in snaps),
                        }
                    )
                    return

                if path == "/api/snapshots":
                    snaps = list_snapshots(app.paths)
                    self._send_json(
                        {
                            "snapshots": snaps,
                            "snapshots_total_size": sum(int(s.get("size_bytes") or 0) for s in snaps),
                            "settings": load_settings(app.paths),
                        }
                    )
                    return

                if path == "/api/conversations/detail":
                    cid = (qs.get("id") or [""])[0].strip()
                    if not cid:
                        raise StoreError("缺少对话 ID 参数。")
                    self._send_json(read_conversation_detail(app.paths, cid))
                    return

                if path == "/api/conversations/artifact":
                    cid = (qs.get("id") or [""])[0].strip()
                    name = (qs.get("name") or [""])[0].strip()
                    if not cid or not name:
                        raise StoreError("缺少对话 ID 或文件名参数。")
                    self._send_json(read_artifact_content(app.paths, cid, name))
                    return

                if path == "/api/conversations/markdown":
                    cid = (qs.get("id") or [""])[0].strip()
                    inc_tools = (qs.get("include_tools") or ["0"])[0] in ("1", "true", "yes")
                    inc_retracted = (qs.get("include_retracted") or ["0"])[0] in ("1", "true", "yes")
                    if not cid:
                        raise StoreError("缺少对话 ID 参数。")
                    detail = read_conversation_detail(app.paths, cid)
                    md = render_conversation_markdown(
                        detail,
                        include_tools=inc_tools,
                        include_retracted=inc_retracted,
                    )
                    safe_name = f"conversation_{cid[:8]}.md"
                    self._send_bytes(
                        md.encode("utf-8"),
                        "text/markdown; charset=utf-8",
                        download_filename=safe_name,
                    )
                    return

                if path == "/api/conversations/search":
                    q = (qs.get("q") or [""])[0].strip()
                    self._send_json({"query": q, "matches": search_conversations_fts(app.paths, q)})
                    return

                # Static assets
                rel = "index.html" if path in ("/", "") else path.lstrip("/")
                if ".." in Path(rel).parts:
                    self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)
                    return
                static_file = STATIC_DIR / rel
                if static_file.exists() and static_file.is_file():
                    ctype, _ = mimetypes.guess_type(str(static_file))
                    if ctype and ctype.startswith("text/") or ctype in ("application/javascript",):
                        ctype = f"{ctype}; charset=utf-8"
                    raw_static = static_file.read_bytes()
                    if rel == "index.html":
                        html_text = raw_static.decode("utf-8").replace(
                            "<head>",
                            f'<head>\n  <meta name="agy-csrf" content="{app.local_csrf_token}" />',
                            1,
                        )
                        raw_static = html_text.encode("utf-8")
                    self._send_bytes(raw_static, ctype or "application/octet-stream")
                    return

                self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)
            except Exception as exc:
                self._handle_error(exc)

        def do_POST(self) -> None:
            path = urlparse(self.path).path
            try:
                # ---- LAN peer endpoints ----
                if path == "/lan/pair":
                    body = self._read_json()
                    token = app.pin_auth.pair(
                        str(body.get("pin") or ""),
                        str(body.get("device_name") or ""),
                        self.client_address[0],
                    )
                    self._send_json(
                        {
                            "token": token,
                            "device_id": app.device_id,
                            "device_name": app.device_name,
                        }
                    )
                    return

                if path == "/lan/export":
                    if not self._require_lan_token():
                        return
                    body = self._read_json()
                    conv_ids = body.get("conversation_ids") or []
                    include_children = bool(body.get("include_children", True))
                    include_side_questions = bool(body.get("include_side_questions", True))
                    side_question_ids = body.get("side_question_ids")
                    with tempfile.TemporaryDirectory(prefix="agysync_lan_exp_") as td:
                        out_zip = Path(td) / "bundle.agysync.zip"
                        with app._write_lock:
                            export_bundle(
                                app.paths,
                                conv_ids,
                                out_zip,
                                include_children=include_children,
                                include_side_questions=include_side_questions,
                                side_question_ids=side_question_ids,
                                device_name=app.device_name,
                                skip_process_check=app.skip_process_check,
                            )
                        data = out_zip.read_bytes()
                    self._send_bytes(
                        data, "application/zip", download_filename="bundle.agysync.zip"
                    )
                    return

                if path == "/lan/import":
                    if not self._require_lan_token():
                        return
                    opt_header = self.headers.get("X-AGY-Options", "")
                    opts: dict[str, Any] = {}
                    if opt_header:
                        opts = json.loads(base64.b64decode(opt_header).decode("utf-8"))
                    with tempfile.TemporaryDirectory(prefix="agysync_lan_imp_") as td:
                        in_zip = Path(td) / "incoming.agysync.zip"
                        written = self._read_body_to_file(in_zip, max_bytes=MAX_BUNDLE_BYTES)
                        if written <= 0:
                            raise StoreError("接收到的导入包为空。")
                        with app._write_lock:
                            res = import_bundle(
                                app.paths,
                                in_zip,
                                selected_ids=opts.get("selected_ids"),
                                project_overrides=opts.get("project_overrides"),
                                auto_create_projects=bool(opts.get("auto_create_projects", True)),
                                skip_process_check=app.skip_process_check,
                            )
                    self._send_json(res)
                    return

                # ---- Local-only control API ----
                if not self._require_loopback():
                    return

                expected_ctypes = (
                    ("application/zip", "application/octet-stream")
                    if path == "/api/import/inspect"
                    else ("application/json",)
                )
                if not self._require_local_csrf(expect_content_types=expected_ctypes):
                    return

                if path == "/api/pin/rotate":
                    self._send_json({"pin": app.pin_auth.rotate_pin()})
                    return

                if path == "/api/projects/register":
                    body = self._read_json()
                    local_path = str(body.get("local_path") or "").strip()
                    name = body.get("name")
                    if not local_path:
                        raise StoreError("请提供本地工作区路径。")
                    with app._write_lock:
                        proj, _ = register_project(app.paths, local_path, name=name)
                    self._send_json({"project": proj.to_dict()})
                    return

                if path == "/api/move":
                    body = self._read_json()
                    conv_ids = body.get("conversation_ids") or []
                    target_project_id = str(body.get("target_project_id") or "")
                    include_children = bool(body.get("include_children", True))
                    with app._write_lock:
                        res = move_conversations(
                            app.paths,
                            conv_ids,
                            target_project_id,
                            include_children=include_children,
                            skip_process_check=app.skip_process_check,
                        )
                    self._send_json(res)
                    return

                if path == "/api/export/download":
                    body = self._read_json()
                    conv_ids = body.get("conversation_ids") or []
                    include_children = bool(body.get("include_children", True))
                    include_side_questions = bool(body.get("include_side_questions", True))
                    with tempfile.TemporaryDirectory(prefix="agysync_dl_") as td:
                        out_zip = Path(td) / "export.agysync.zip"
                        with app._write_lock:
                            export_bundle(
                                app.paths,
                                conv_ids,
                                out_zip,
                                include_children=include_children,
                                include_side_questions=include_side_questions,
                                device_name=app.device_name,
                                skip_process_check=app.skip_process_check,
                            )
                        data = out_zip.read_bytes()
                    fname = f"antigravity_export_{len(conv_ids)}convs.agysync.zip"
                    self._send_bytes(data, "application/zip", download_filename=fname)
                    return

                if path == "/api/import/inspect":
                    upload_id, saved = app.allocate_uploaded_bundle_path()
                    written = self._read_body_to_file(saved, max_bytes=MAX_BUNDLE_BYTES)
                    if written <= 0:
                        if saved.exists():
                            saved.unlink()
                        raise StoreError("上传的文件为空。")
                    info = inspect_bundle(app.paths, saved)
                    info["upload_id"] = upload_id
                    self._send_json(info)
                    return

                if path == "/api/import/apply":
                    body = self._read_json()
                    upload_id = str(body.get("upload_id") or "")
                    saved = app.get_uploaded_bundle(upload_id)
                    with app._write_lock:
                        res = import_bundle(
                            app.paths,
                            saved,
                            selected_ids=body.get("selected_ids"),
                            project_overrides=body.get("project_overrides"),
                            auto_create_projects=bool(body.get("auto_create_projects", True)),
                            skip_process_check=app.skip_process_check,
                        )
                    self._send_json(res)
                    return

                if path == "/api/settings":
                    body = self._read_json()
                    with app._write_lock:
                        new_settings = save_settings(app.paths, body)
                        pruned: list[str] = []
                        if int(new_settings.get("max_snapshots", 0)) > 0:
                            pruned = prune_snapshots(app.paths, int(new_settings["max_snapshots"]))
                    snaps = list_snapshots(app.paths)
                    self._send_json(
                        {
                            "settings": new_settings,
                            "pruned_snapshot_ids": pruned,
                            "snapshots": snaps,
                            "snapshots_total_size": sum(int(s.get("size_bytes") or 0) for s in snaps),
                        }
                    )
                    return

                if path == "/api/snapshots/delete":
                    body = self._read_json()
                    snap_id = str(body.get("snapshot_id") or "")
                    with app._write_lock:
                        res = delete_snapshot(app.paths, snap_id)
                    self._send_json(res)
                    return

                if path == "/api/snapshots/preview":
                    body = self._read_json()
                    snap_id = str(body.get("snapshot_id") or "")
                    self._send_json(preview_rollback(app.paths, snap_id))
                    return

                if path == "/api/snapshots/rollback":
                    body = self._read_json()
                    snap_id = str(body.get("snapshot_id") or "")
                    mode = str(body.get("mode") or "surgical")
                    with app._write_lock:
                        res = restore_snapshot(
                            app.paths,
                            snap_id,
                            mode=mode,
                            create_safety_backup=True,
                            skip_process_check=app.skip_process_check,
                        )
                    self._send_json(res)
                    return

                if path == "/api/lan/connect":
                    body = self._read_json()
                    host = str(body.get("host") or "").strip()
                    port = int(body.get("port") or DEFAULT_HTTP_PORT)
                    pin = str(body.get("pin") or "").strip()
                    if not host:
                        raise StoreError("请输入对端 IP 地址。")

                    client = LanClient(host, port)
                    key = f"{host}:{port}"
                    token = app._peer_tokens.get(key)
                    if pin or not token:
                        if not pin:
                            raise LanSyncError("首次连接该设备需要输入对端显示的 6 位 PIN 码。")
                        pair_res = client.pair(pin, app.device_name)
                        token = pair_res["token"]
                        app._peer_tokens[key] = token

                    try:
                        remote_cat = client.fetch_catalog(token)
                    except LanSyncError:
                        # Token might have expired after peer restart; retry with PIN if supplied
                        if pin:
                            pair_res = client.pair(pin, app.device_name)
                            token = pair_res["token"]
                            app._peer_tokens[key] = token
                            remote_cat = client.fetch_catalog(token)
                        else:
                            app._peer_tokens.pop(key, None)
                            raise

                    local_convs = list_conversations(app.paths, include_hashes=True)
                    diff = compare_catalogs(local_convs, remote_cat.get("conversations", []))
                    local_st = app.get_antigravity_status()
                    local_agy_ver = str(local_st.get("antigravity_version") or "")
                    remote_agy_ver = str(remote_cat.get("antigravity_version") or "")
                    remote_sync_ver = str(remote_cat.get("agy_sync_version") or "")
                    self._send_json(
                        {
                            "local_device_name": app.device_name,
                            "local_projects": [p.to_dict() for p in list_projects(app.paths)],
                            "peer": {
                                "host": host,
                                "port": port,
                                "device_id": remote_cat.get("device_id", ""),
                                "device_name": remote_cat.get("device_name", host),
                                "antigravity_running": remote_cat.get("antigravity_running", False),
                                "schema_ok": remote_cat.get("schema_ok", True),
                                "antigravity_version": remote_agy_ver,
                                "agy_sync_version": remote_sync_ver,
                                "projects": remote_cat.get("projects", []),
                            },
                            "version_check": {
                                "local_antigravity_version": local_agy_ver,
                                "remote_antigravity_version": remote_agy_ver,
                                "antigravity_match": (
                                    not local_agy_ver
                                    or not remote_agy_ver
                                    or local_agy_ver == remote_agy_ver
                                ),
                                "local_agy_sync_version": __version__,
                                "remote_agy_sync_version": remote_sync_ver,
                                "agy_sync_match": (
                                    not remote_sync_ver or remote_sync_ver == __version__
                                ),
                            },
                            "diff": diff,
                        }
                    )
                    return

                if path == "/api/lan/pull":
                    body = self._read_json()
                    host = str(body.get("host") or "").strip()
                    port = int(body.get("port") or DEFAULT_HTTP_PORT)
                    conv_ids = body.get("conversation_ids") or []
                    project_overrides = body.get("project_overrides") or {}
                    auto_create = bool(body.get("auto_create_projects", True))
                    include_children = bool(body.get("include_children", True))
                    include_side_questions = bool(body.get("include_side_questions", True))
                    side_question_ids = body.get("side_question_ids")
                    token = app._peer_tokens.get(f"{host}:{port}")
                    if not token:
                        raise LanSyncError("尚未与该设备配对，请先点击连接并输入 6 位 PIN 码。")

                    client = LanClient(host, port)
                    with tempfile.TemporaryDirectory(prefix="agysync_pull_") as td:
                        tmp_zip = Path(td) / "pulled.agysync.zip"
                        client.pull_bundle(
                            token,
                            conv_ids,
                            tmp_zip,
                            include_children=include_children,
                            include_side_questions=include_side_questions,
                            side_question_ids=side_question_ids,
                        )
                        with app._write_lock:
                            res = import_bundle(
                                app.paths,
                                tmp_zip,
                                selected_ids=None,
                                project_overrides=project_overrides,
                                auto_create_projects=auto_create,
                                skip_process_check=app.skip_process_check,
                            )
                    self._send_json(res)
                    return

                if path == "/api/lan/push":
                    body = self._read_json()
                    host = str(body.get("host") or "").strip()
                    port = int(body.get("port") or DEFAULT_HTTP_PORT)
                    conv_ids = body.get("conversation_ids") or []
                    project_overrides = body.get("project_overrides") or {}
                    auto_create = bool(body.get("auto_create_projects", True))
                    include_children = bool(body.get("include_children", True))
                    include_side_questions = bool(body.get("include_side_questions", True))
                    side_question_ids = body.get("side_question_ids")
                    token = app._peer_tokens.get(f"{host}:{port}")
                    if not token:
                        raise LanSyncError("尚未与该设备配对，请先点击连接并输入 6 位 PIN 码。")

                    client = LanClient(host, port)
                    with tempfile.TemporaryDirectory(prefix="agysync_push_") as td:
                        tmp_zip = Path(td) / "pushed.agysync.zip"
                        with app._write_lock:
                            export_bundle(
                                app.paths,
                                conv_ids,
                                tmp_zip,
                                include_children=include_children,
                                include_side_questions=include_side_questions,
                                side_question_ids=side_question_ids,
                                device_name=app.device_name,
                                skip_process_check=app.skip_process_check,
                            )
                        res = client.push_bundle(
                            token,
                            tmp_zip,
                            selected_ids=None,
                            project_overrides=project_overrides,
                            auto_create_projects=auto_create,
                        )
                    self._send_json(res)
                    return

                self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)
            except Exception as exc:
                self._handle_error(exc)

    return AgySyncHandler


def create_http_server(
    app: AgySyncApp,
    bind_host: str = "0.0.0.0",
) -> ThreadingHTTPServer:
    """Create a ThreadingHTTPServer bound to the configured host and port."""
    handler_cls = _make_handler(app)
    httpd = ThreadingHTTPServer((bind_host, app.http_port), handler_cls)
    # Update actual port if 0 (ephemeral port in tests)
    app.http_port = httpd.server_address[1]
    if app.discovery:
        app.discovery.http_port = app.http_port
    return httpd

"""零第三方框架依赖的本地 Web 管理界面（默认仅绑定 127.0.0.1）。"""
import base64
import binascii
from contextlib import contextmanager
from datetime import datetime, timezone
import errno
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import socket
import stat
from tempfile import TemporaryDirectory
import threading
from urllib.parse import quote, unquote, urlsplit

from PIL import Image
import yaml

from sticker.pipeline import workflow


MAX_JSON_BYTES = 262_144
MAX_UPLOAD_JSON_BYTES = 18 * 1024 * 1024
MAX_IMAGE_BYTES = 12 * 1024 * 1024


def _require_bool(data: dict, key: str, default: bool = False) -> bool:
    val = data.get(key, default)
    if not isinstance(val, bool):
        raise ValueError(f"{key} 需为布尔值")
    return val


def _strip_brackets(host: str) -> str:
    cleaned = host.strip()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        return cleaned[1:-1]
    return cleaned


def is_loopback_host(host: str) -> bool:
    cleaned = _strip_brackets(host).lower()
    if cleaned == "localhost":
        return True
    try:
        return ipaddress.ip_address(cleaned).is_loopback
    except ValueError:
        return False


def _uses_ipv6(bind_host: str) -> bool:
    try:
        return isinstance(ipaddress.ip_address(bind_host), ipaddress.IPv6Address)
    except ValueError:
        try:
            infos = socket.getaddrinfo(bind_host, None, socket.AF_UNSPEC, socket.SOCK_STREAM)
        except socket.gaierror:
            return False
        return bool(infos) and all(info[0] == socket.AF_INET6 for info in infos)


def _require_builtin(folder: str, value, label: str) -> str:
    allowed = workflow.builtin_names(folder)
    if not isinstance(value, str) or value not in allowed:
        raise ValueError(f"Web 界面仅允许使用内置{label}（{', '.join(allowed)}）")
    return value


def validate_bind_host(host: str, port: int, *, allow_remote: bool = False) -> None:
    if not isinstance(host, str) or not host.strip():
        raise ValueError("监听地址不能为空")
    if type(port) is not int or not 0 <= port <= 65535:
        raise ValueError("端口需为 0 至 65535 之间的整数")
    if not allow_remote and not is_loopback_host(host):
        raise ValueError(
            f"出于安全考虑，默认仅允许监听本机回环地址（当前：{host}）；若确需监听其他地址请显式加 --allow-remote"
        )


def _decode_image_bytes(data_b64: str) -> bytes:
    if not isinstance(data_b64, str) or not data_b64.strip():
        raise ValueError("图片数据不能为空")
    raw = data_b64.strip()
    if raw.startswith("data:") and "," in raw:
        raw = raw.split(",", 1)[1]
    try:
        decoded = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("图片 Base64 编码无效") from exc
    if not decoded or len(decoded) > MAX_IMAGE_BYTES:
        raise ValueError("上传图片大小需在 1 字节至 12MB 之间")
    return decoded


def _list_example_files(base: Path = Path("examples")) -> list[str]:
    if base.is_symlink() or not base.is_dir():
        return []
    resolved = base.resolve()
    items = []
    for entry in sorted(base.iterdir(), key=lambda p: p.name):
        if entry.is_symlink() or not entry.is_file():
            continue
        if entry.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp") and entry.resolve().is_relative_to(resolved):
            items.append(entry.name)
    return items


class StickerWebServer(ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(self, host: str = "127.0.0.1", port: int = 8765, *, allow_remote: bool = False):
        validate_bind_host(host, port, allow_remote=allow_remote)
        bind_host = _strip_brackets(host)
        self.configured_host = bind_host
        self.allow_remote = allow_remote
        self.csrf_token = secrets.token_hex(16)
        self._task_lock = threading.Lock()
        self._tasks: dict[str, dict] = {}
        self._busy_projects: set[str] = set()
        self._worker_threads: list[threading.Thread] = []
        if _uses_ipv6(bind_host):
            self.address_family = socket.AF_INET6
        super().__init__((bind_host, port), StickerRequestHandler)

    def allowed_netlocs(self) -> set[str]:
        port = self.server_port
        hosts = {"127.0.0.1", "localhost", "[::1]"}
        cfg = self.configured_host.lower()
        if cfg not in ("0.0.0.0", "::"):
            hosts.add(f"[{cfg}]" if ":" in cfg else cfg)
        netlocs = {f"{h}:{port}" for h in hosts}
        if port == 80:
            netlocs.update(hosts)
        return netlocs

    def valid_host(self, host_header: str | None) -> bool:
        if not host_header or not isinstance(host_header, str):
            return False
        cleaned = host_header.strip().lower()
        if cleaned in self.allowed_netlocs():
            return True
        if self.allow_remote and self.configured_host in ("0.0.0.0", "::"):
            # 防御 DNS Rebinding：通配绑定下仅额外放行合法非零 IP 字面量，绝不放行任意外部域名。
            port = self.server_port
            ip_part = None
            if cleaned.startswith("["):
                end = cleaned.find("]")
                if end == -1:
                    return False
                rest = cleaned[end + 1:]
                if rest == f":{port}" or (rest == "" and port == 80):
                    ip_part = cleaned[1:end]
            elif ":" in cleaned:
                host_part, port_part = cleaned.rsplit(":", 1)
                if port_part == str(port):
                    ip_part = host_part
            elif port == 80:
                ip_part = cleaned
            if ip_part is None:
                return False
            try:
                addr = ipaddress.ip_address(ip_part)
                return not addr.is_unspecified
            except ValueError:
                return False
        return False

    def is_task_running(self, name: str) -> bool:
        with self._task_lock:
            return name in self._busy_projects

    @contextmanager
    def reserve_project(self, name: str):
        with self._task_lock:
            if name in self._busy_projects:
                raise BufferError(f"项目 {name} 正在运行中，请等待当前任务完成")
            self._busy_projects.add(name)
        try:
            yield
        finally:
            with self._task_lock:
                self._busy_projects.discard(name)

    def task_snapshot(self) -> dict[str, dict]:
        with self._task_lock:
            return {k: dict(v) for k, v in self._tasks.items()}

    def project_task(self, name: str) -> dict | None:
        with self._task_lock:
            entry = self._tasks.get(name)
            return dict(entry) if entry else None

    def launch_task(self, name: str, action: str, fn, *, pre_reserved: bool = False) -> dict:
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._task_lock:
            if not pre_reserved:
                if name in self._busy_projects:
                    raise BufferError(f"项目 {name} 正在运行中，请等待当前任务完成")
                self._busy_projects.add(name)
            record = {
                "running": True,
                "action": action,
                "error": None,
                "started_at": now,
                "finished_at": None,
            }
            self._tasks[name] = record

            def _worker():
                err = None
                try:
                    fn()
                except Exception as exc:
                    err = str(exc) or exc.__class__.__name__
                finally:
                    done_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
                    with self._task_lock:
                        self._busy_projects.discard(name)
                        self._tasks[name] = {
                            "running": False,
                            "action": action,
                            "error": err,
                            "started_at": now,
                            "finished_at": done_at,
                        }

            thread = threading.Thread(target=_worker, name=f"sticker-{name}-{action}", daemon=True)
            self._worker_threads = [t for t in self._worker_threads if t.is_alive()]
            self._worker_threads.append(thread)
            thread.start()
            return dict(record)

    def wait_tasks(self, timeout: float = 30.0) -> None:
        with self._task_lock:
            threads = list(self._worker_threads)
        for thread in threads:
            thread.join(timeout=timeout)

    def server_close(self) -> None:
        self.wait_tasks(timeout=5.0)
        super().server_close()


class StickerRequestHandler(BaseHTTPRequestHandler):
    server: StickerWebServer
    timeout = 30

    def log_message(self, format: str, *args) -> None:
        # 避免默认 stderr 日志在测试或高频轮询中刷屏。
        return

    def _send_security_headers(self, *, is_html: bool = False) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        if is_html:
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; img-src 'self' data: blob:; "
                "style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; "
                "object-src 'none'; base-uri 'none'; frame-ancestors 'none'",
            )

    def _send_json(self, status: int, data: dict) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self._send_security_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_error_json(self, status: int, message: str) -> None:
        self.close_connection = True
        self._send_json(status, {"ok": False, "error": message})

    def _check_host(self) -> bool:
        hosts = self.headers.get_all("Host") or []
        if len(hosts) != 1 or not self.server.valid_host(hosts[0]):
            self._send_error_json(HTTPStatus.FORBIDDEN, "拒绝非法 Host 请求头")
            return False
        return True

    def _check_post_security(self) -> bool:
        if not self._check_host():
            return False
        tokens = self.headers.get_all("X-Sticker-Token") or []
        if len(tokens) != 1 or not isinstance(tokens[0], str) or not secrets.compare_digest(tokens[0], self.server.csrf_token):
            self._send_error_json(HTTPStatus.FORBIDDEN, "缺少或无效的安全校验令牌（X-Sticker-Token）")
            return False
        origins = self.headers.get_all("Origin")
        if origins is not None:
            if len(origins) != 1:
                self._send_error_json(HTTPStatus.FORBIDDEN, "拒绝重复的 Origin 请求头")
                return False
            origin_raw = origins[0].strip()
            parsed = urlsplit(origin_raw)
            host_hdr = (self.headers.get("Host") or "").strip().lower()
            if (not origin_raw or parsed.scheme not in ("http", "https")
                    or parsed.netloc.lower() != host_hdr
                    or parsed.path or parsed.query or parsed.fragment
                    or parsed.username or parsed.password):
                self._send_error_json(HTTPStatus.FORBIDDEN, "拒绝跨源请求（Origin 不匹配）")
                return False
        ctypes = self.headers.get_all("Content-Type") or []
        ctype = ctypes[0].split(";", 1)[0].strip().lower() if len(ctypes) == 1 else ""
        if ctype != "application/json":
            self._send_error_json(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "Content-Type 必须为 application/json")
            return False
        return True

    def _read_json(self, max_bytes: int = MAX_JSON_BYTES) -> dict:
        if self.headers.get("Transfer-Encoding") is not None:
            raise ValueError("不支持分块传输编码，请提供明确 Content-Length")
        cl_headers = self.headers.get_all("Content-Length") or []
        if len(cl_headers) != 1 or not re.fullmatch(r"[0-9]+", cl_headers[0].strip()):
            raise ValueError("缺少有效的 Content-Length")
        raw_len = cl_headers[0]
        length = int(raw_len.strip())
        if length <= 0:
            raise ValueError("请求体不能为空")
        if length > max_bytes:
            raise OverflowError(f"请求体超过上限（{max_bytes} 字节）")
        payload = self.rfile.read(length)
        if len(payload) != length:
            raise ValueError("请求体长度不完整")
        data = json.loads(payload.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("JSON 请求体必须是对象")
        return data

    def _serve_safe_file(self, root: Path, rel_path: Path, content_type: str,
                         download_name: str | None = None) -> None:
        if root.is_symlink() or not root.is_dir():
            self._send_error_json(HTTPStatus.NOT_FOUND, "未找到项目")
            return
        if rel_path.is_absolute() or ".." in rel_path.parts or not rel_path.parts:
            self._send_error_json(HTTPStatus.FORBIDDEN, "非法资源路径")
            return
        cur = root
        for part in rel_path.parts[:-1]:
            cur = cur / part
            if cur.is_symlink():
                self._send_error_json(HTTPStatus.FORBIDDEN, "资源目录不能是符号链接")
                return
        target = root / rel_path
        if target.is_symlink():
            self._send_error_json(HTTPStatus.FORBIDDEN, "资源文件不能是符号链接")
            return
        try:
            if not target.resolve().is_relative_to(root.resolve()):
                self._send_error_json(HTTPStatus.FORBIDDEN, "资源路径越界")
                return
            open_flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(target, open_flags)
        except FileNotFoundError:
            self._send_error_json(HTTPStatus.NOT_FOUND, "资源文件不存在")
            return
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                self._send_error_json(HTTPStatus.FORBIDDEN, "资源文件不能是符号链接")
                return
            raise

        fd_owned = True
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                self._send_error_json(HTTPStatus.FORBIDDEN, "仅允许读取普通文件")
                return
            handle = os.fdopen(fd, "rb")
            fd_owned = False
            with handle:
                data = handle.read()
        finally:
            if fd_owned:
                try:
                    os.close(fd)
                except OSError:
                    pass

        self.send_response(HTTPStatus.OK)
        self._send_security_headers()
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-cache")
        if download_name:
            ascii_name = re.sub(r"[^A-Za-z0-9._-]+", "_", download_name).strip("_") or "stickers.zip"
            if not ascii_name.endswith(".zip"):
                ascii_name += ".zip"
            encoded = quote(download_name, safe="")
            self.send_header(
                "Content-Disposition",
                f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{encoded}",
            )
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _ensure_not_busy(self, root: Path) -> None:
        if self.server.is_task_running(root.name) or workflow.is_locked(root):
            raise BufferError(f"项目 {root.name} 正在运行中，请等待当前任务完成")

    def do_GET(self) -> None:
        if not self._check_host():
            return
        parsed = urlsplit(self.path)
        raw_segments = [s for s in parsed.path.split("/") if s]
        if any("%2f" in s.lower() or "%5c" in s.lower() for s in raw_segments):
            self._send_error_json(HTTPStatus.BAD_REQUEST, "URL 路径包含非法编码分隔符")
            return
        parts = [unquote(s) for s in raw_segments]
        try:
            if not parts:
                html = render_index_html(self.server.csrf_token).encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self._send_security_headers(is_html=True)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(html)))
                self.end_headers()
                self.wfile.write(html)
                return

            if parts == ["api", "meta"]:
                self._send_json(HTTPStatus.OK, {
                    "ok": True,
                    "styles": workflow.builtin_names("styles"),
                    "packs": workflow.builtin_names("packs"),
                    "examples": _list_example_files(),
                })
                return

            if parts == ["api", "projects"]:
                self._send_json(HTTPStatus.OK, {
                    "ok": True,
                    "projects": workflow.list_projects(),
                    "tasks": self.server.task_snapshot(),
                })
                return

            if len(parts) == 3 and parts[:2] == ["api", "projects"]:
                root = workflow.project(parts[2])
                detail = workflow.project_detail(root)
                detail["ok"] = True
                detail["active_task"] = self.server.project_task(root.name)
                self._send_json(HTTPStatus.OK, detail)
                return

            if len(parts) >= 5 and parts[:2] == ["api", "projects"] and parts[3] == "assets":
                root = workflow.project(parts[2])
                self._handle_asset(root, parts[4:])
                return

            self._send_error_json(HTTPStatus.NOT_FOUND, "未找到接口或页面")
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except FileNotFoundError as exc:
            self._send_error_json(HTTPStatus.NOT_FOUND, str(exc))
        except (ValueError, yaml.YAMLError, Image.DecompressionBombWarning, Image.DecompressionBombError, OSError) as exc:
            self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))

    def _handle_asset(self, root: Path, asset_parts: list[str]) -> None:
        if not root.is_dir() or not (root / "tasks.json").is_file():
            raise FileNotFoundError(f"未找到项目：{root}")
        if asset_parts == ["original"]:
            self._serve_safe_file(root, Path("original.png"), "image/png")
            return
        if asset_parts == ["master"]:
            self._serve_safe_file(root, Path("master.png"), "image/png")
            return
        if asset_parts == ["preview"]:
            self._serve_safe_file(root, Path("preview.png"), "image/png")
            return
        if asset_parts == ["zip"]:
            self._serve_safe_file(root, Path("stickers.zip"), "application/zip",
                                  download_name=f"{root.name}-stickers.zip")
            return
        state = workflow.read_state(root)
        if asset_parts in (["pack_review"], ["master_select"]):
            meta = state.get("pack_review" if asset_parts[0] == "pack_review" else "master_selection")
            sheet = meta.get("sheet") if isinstance(meta, dict) else None
            if not isinstance(sheet, str) or not sheet.endswith(".png"):
                raise FileNotFoundError("未找到复核拼图")
            self._serve_safe_file(root, Path(sheet), "image/png")
            return
        if len(asset_parts) == 2 and asset_parts[0] == "master_candidate":
            cid = asset_parts[1]
            if not re.fullmatch(r"[0-9]{2}", cid):
                raise ValueError("候选母图编号无效")
            pool = workflow._valid_master_pool(root, state, renumber=False)
            match = next((c for c in pool if c["id"] == cid), None)
            if not match:
                raise FileNotFoundError(f"未找到候选母图 {cid}")
            self._serve_safe_file(root, Path(match["path"]), "image/png")
            return
        if len(asset_parts) == 3 and asset_parts[0] == "sticker":
            variant, key = asset_parts[1], asset_parts[2]
            if variant not in ("with_text", "transparent", "raw") or not workflow.valid_id(key):
                raise ValueError("表情资源参数无效")
            if key not in state["actions"]:
                raise FileNotFoundError(f"未找到表情编号 {key}")
            if variant in ("with_text", "transparent"):
                self._serve_safe_file(root, Path("output") / variant / f"{key}.png", "image/png")
                return
            if (root / f"raw/{key}.png").is_file():
                self._serve_safe_file(root, Path("raw") / f"{key}.png", "image/png")
                return
            hist = state["jobs"][key].get("history", [])
            cand = hist[-1].get("candidate") if hist and isinstance(hist[-1], dict) else None
            if isinstance(cand, str) and cand.endswith(".png"):
                self._serve_safe_file(root, Path(cand), "image/png")
                return
            raise FileNotFoundError(f"表情 {key} 尚无候选图像")
        self._send_error_json(HTTPStatus.NOT_FOUND, "未知资源类型")

    def do_POST(self) -> None:
        if not self._check_post_security():
            return
        parsed = urlsplit(self.path)
        raw_segments = [s for s in parsed.path.split("/") if s]
        if any("%2f" in s.lower() or "%5c" in s.lower() for s in raw_segments):
            self._send_error_json(HTTPStatus.BAD_REQUEST, "URL 路径包含非法编码分隔符")
            return
        parts = [unquote(s) for s in raw_segments]
        try:
            if parts == ["api", "projects"]:
                data = self._read_json(MAX_UPLOAD_JSON_BYTES)
                self._handle_create_project(data)
                return

            if len(parts) >= 4 and parts[:2] == ["api", "projects"]:
                root = workflow.project(parts[2])
                action_parts = parts[3:]
                limit = MAX_UPLOAD_JSON_BYTES if action_parts in (["select-master"], ["versions", "create"]) else MAX_JSON_BYTES
                data = self._read_json(limit)
                self._handle_project_action(root, action_parts, data)
                return

            self._send_error_json(HTTPStatus.NOT_FOUND, "未找到接口")
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except OverflowError as exc:
            self._send_error_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, str(exc))
        except BufferError as exc:
            self._send_error_json(HTTPStatus.CONFLICT, str(exc))
        except FileNotFoundError as exc:
            self._send_error_json(HTTPStatus.NOT_FOUND, str(exc))
        except (ValueError, RuntimeError, yaml.YAMLError,
                Image.DecompressionBombWarning, Image.DecompressionBombError, OSError) as exc:
            status = HTTPStatus.CONFLICT if "正在运行中" in str(exc) else HTTPStatus.BAD_REQUEST
            self._send_error_json(status, str(exc))

    def _handle_create_project(self, data: dict) -> None:
        name = data.get("name")
        if not isinstance(name, str):
            raise ValueError("请填写项目名称")
        planned_root = workflow.project(name)
        style = _require_builtin("styles", data.get("style", "chibi"), "风格模板")
        pack = _require_builtin("packs", data.get("pack", "daily"), "动作清单")
        count = data.get("count", 4)
        layout = data.get("layout", "grid")
        review = data.get("review", "ai")
        pack_review = _require_bool(data, "pack_review", False)
        master_candidates = data.get("master_candidates", 1)
        auto_approve = _require_bool(data, "auto_approve_master", False)
        if type(count) is not int or layout not in ("grid", "single") or review not in ("ai", "local"):
            raise ValueError("数量、布局或审核模式参数无效")

        example_name = data.get("example")
        image_b64 = data.get("image_base64")
        master_b64 = data.get("master_base64")
        if bool(example_name) == bool(image_b64):
            raise ValueError("请上传人物立绘或选择内置示例立绘（二选一）")

        with self.server._task_lock:
            if planned_root.name in self.server._busy_projects:
                raise BufferError(f"项目 {planned_root.name} 正在运行中，请等待当前任务完成")
            self.server._busy_projects.add(planned_root.name)

        handed_off = False
        try:
            with TemporaryDirectory() as tmp:
                tmp_dir = Path(tmp)
                if example_name:
                    if not isinstance(example_name, str) or example_name not in _list_example_files():
                        raise ValueError("所选示例立绘不存在")
                    source_path = Path("examples") / example_name
                else:
                    source_path = tmp_dir / "source_upload"
                    source_path.write_bytes(_decode_image_bytes(image_b64))
                master_path = None
                if master_b64:
                    master_path = tmp_dir / "master_upload"
                    master_path.write_bytes(_decode_image_bytes(master_b64))
                root = workflow.initialize(
                    source_path, name, style, pack, master_path,
                    count=count, layout=layout, review=review, pack_review=pack_review,
                    master_candidates=master_candidates, auto_approve_master=auto_approve,
                )
            task = self.server.launch_task(
                root.name, "generate", lambda: workflow.run(root), pre_reserved=True
            )
            handed_off = True
        finally:
            if not handed_off:
                with self.server._task_lock:
                    self.server._busy_projects.discard(planned_root.name)
        self._send_json(HTTPStatus.ACCEPTED, {"ok": True, "name": root.name, "task": task})

    def _handle_project_action(self, root: Path, action_parts: list[str], data: dict) -> None:
        if not root.is_dir() or not (root / "tasks.json").is_file():
            raise FileNotFoundError(f"未找到项目：{root}")

        if action_parts == ["captions"]:
            self._ensure_not_busy(root)
            with self.server.reserve_project(root.name):
                captions = data.get("captions")
                size = data.get("size")
                info = workflow.update_captions_and_export(root, captions, size=size)
            self._send_json(HTTPStatus.OK, {"ok": True, "summary": info})
            return

        if action_parts == ["select-master"]:
            self._ensure_not_busy(root)
            with self.server.reserve_project(root.name):
                candidate = data.get("candidate")
                image_b64 = data.get("image_base64")
                if image_b64:
                    with TemporaryDirectory() as tmp:
                        upload = Path(tmp) / "master.png"
                        upload.write_bytes(_decode_image_bytes(image_b64))
                        res = workflow.select_master_candidate(root, file=upload)
                else:
                    if not isinstance(candidate, str):
                        raise ValueError("请提供候选母图编号或上传透明母图")
                    res = workflow.select_master_candidate(root, candidate=candidate)
            self._send_json(HTTPStatus.OK, {"ok": True, "result": res})
            return

        if action_parts == ["resume"]:
            self._ensure_not_busy(root)
            state = workflow.read_state(root)
            approve = _require_bool(data, "approve_master", False)
            review = data.get("review")
            pack_review = data.get("pack_review")
            if review is not None and review not in ("ai", "local"):
                raise ValueError("审核模式需为 ai 或 local")
            if pack_review is not None and not isinstance(pack_review, bool):
                raise ValueError("pack_review 需为布尔值")
            if (review or pack_review is not None) and not approve:
                raise ValueError("review 和 pack_review 只能在确认母图时设置")
            if approve:
                if state["stage"] != "confirm":
                    raise ValueError("当前不在母图确认阶段")
                next_rev = review or state.get("review", "ai")
                next_pr = state.get("pack_review_enabled", False) if pack_review is None else pack_review
                if next_pr and next_rev != "ai":
                    raise ValueError("整套自动复核需要启用 AI 审核模式")
            task = self.server.launch_task(
                root.name,
                "approve-master" if approve else "resume",
                lambda: workflow.run(root, approve=approve, review=review, pack_review=pack_review),
            )
            self._send_json(HTTPStatus.ACCEPTED, {"ok": True, "task": task})
            return

        if action_parts == ["retry"]:
            self._ensure_not_busy(root)
            state = workflow.read_state(root)
            if state["stage"] not in ("manual", "complete"):
                raise ValueError("请先完成或恢复当前批次后再指定重画")
            ids_val = data.get("ids")
            if isinstance(ids_val, list):
                ids_str = ",".join(str(x) for x in ids_val)
            elif isinstance(ids_val, str):
                ids_str = ids_val
            else:
                raise ValueError("请指定要重画的表情编号")
            keys = [part.strip().zfill(3) for part in ids_str.split(",") if part.strip()]
            if not keys or not all(k in state["jobs"] for k in keys):
                raise ValueError("请指定已存在的表情编号")
            reason = data.get("reason", "")
            if not isinstance(reason, str):
                raise ValueError("修改建议需为字符串")
            task = self.server.launch_task(
                root.name, "retry", lambda: workflow.retry(root, ids_str, reason)
            )
            self._send_json(HTTPStatus.ACCEPTED, {"ok": True, "task": task})
            return

        if action_parts == ["append"]:
            self._ensure_not_busy(root)
            state = workflow.read_state(root)
            if state["stage"] != "complete":
                raise ValueError("请先完成当前任务再追加")
            pack = _require_builtin("packs", data.get("pack"), "动作清单")
            on_conflict = data.get("on_conflict", "error")
            pack_review = _require_bool(data, "pack_review", False)
            if on_conflict not in ("error", "skip", "renumber"):
                raise ValueError("on_conflict 需为 error、skip 或 renumber")
            if pack_review and state.get("review") != "ai":
                raise ValueError("当前项目为本地审核模式，整套自动复核需要 AI 审核")
            task = self.server.launch_task(
                root.name,
                "append",
                lambda: workflow.extend(root, pack=pack, on_conflict=on_conflict, pack_review=pack_review),
            )
            self._send_json(HTTPStatus.ACCEPTED, {"ok": True, "task": task})
            return

        if action_parts == ["create"]:
            self._ensure_not_busy(root)
            state = workflow.read_state(root)
            if state["stage"] != "complete":
                raise ValueError("请先完成当前任务再新增自定义表情")
            description = data.get("description")
            text = data.get("text")
            action_id = data.get("id")
            if not isinstance(description, str) or not description.strip():
                raise ValueError("请填写动作描述")
            if text is not None and not isinstance(text, str):
                raise ValueError("配字需为字符串")
            if action_id is not None and not isinstance(action_id, str):
                raise ValueError("自定义编号需为字符串")
            workflow.allocate_custom_id(state, action_id if action_id else None)
            task = self.server.launch_task(
                root.name,
                "create",
                lambda: workflow.extend(
                    root, description=description.strip(),
                    text=text.strip() if isinstance(text, str) and text.strip() else None,
                    action_id=action_id if action_id else None,
                ),
            )
            self._send_json(HTTPStatus.ACCEPTED, {"ok": True, "task": task})
            return

        if action_parts == ["review-pack"]:
            self._ensure_not_busy(root)
            state = workflow.read_state(root)
            if state["stage"] != "complete":
                raise ValueError("请先完成全部表情生成后再执行整套复核")
            if len(state["actions"]) < 2:
                raise ValueError("整套一致性复核至少需要 2 张表情")
            auto_retry = _require_bool(data, "auto_retry", False)
            if auto_retry and state.get("review") != "ai":
                raise ValueError("本地审核模式不支持自动重画复核")
            task = self.server.launch_task(
                root.name,
                "review-pack",
                lambda: workflow.review_pack_project(root, auto_retry=auto_retry),
            )
            self._send_json(HTTPStatus.ACCEPTED, {"ok": True, "task": task})
            return

        if action_parts == ["versions", "save"]:
            self._ensure_not_busy(root)
            with self.server.reserve_project(root.name):
                tag = data.get("tag") or None
                note = data.get("note", "")
                overwrite = _require_bool(data, "overwrite", False)
                if tag is not None and not isinstance(tag, str):
                    raise ValueError("版本标签需为字符串")
                if not isinstance(note, str):
                    raise ValueError("备注需为字符串")
                manifest = workflow.save_version(root, tag=tag, note=note, overwrite=overwrite)
            self._send_json(HTTPStatus.OK, {"ok": True, "manifest": manifest})
            return

        if action_parts == ["versions", "checkout"]:
            self._ensure_not_busy(root)
            with self.server.reserve_project(root.name):
                tag = data.get("tag")
                if not isinstance(tag, str) or not workflow.valid_version_tag(tag):
                    raise ValueError("请指定有效的版本标签")
                info = workflow.checkout_version(root, tag)
            self._send_json(HTTPStatus.OK, {"ok": True, "summary": info})
            return

        if action_parts == ["versions", "create"]:
            self._ensure_not_busy(root)
            state = workflow.read_state(root)
            if not (root / "character.json").is_file() or (root / "character.json").is_symlink():
                raise ValueError("请先完成角色特征分析后再创建新版本")
            tag = data.get("tag") or None
            style_name = data.get("style") or None
            pack = data.get("pack") or None
            count = data.get("count")
            master_candidates = data.get("master_candidates", 1)
            auto_approve = _require_bool(data, "auto_approve_master", False)
            note = data.get("note", "")
            prepare_only = _require_bool(data, "prepare_only", False)
            raw_ver = state.get("version")
            current_tag = raw_ver if workflow.valid_version_tag(raw_ver) else "v1"
            if tag is not None:
                if not isinstance(tag, str) or not workflow.valid_version_tag(tag):
                    raise ValueError("版本标签格式无效")
                if tag == current_tag or (root / "versions" / tag).exists() or (root / "versions" / tag).is_symlink():
                    raise ValueError(f"版本 {tag} 已存在")
            if style_name is not None:
                style_name = _require_builtin("styles", style_name, "风格模板")
            if pack is not None:
                pack = _require_builtin("packs", pack, "动作清单")
                items = workflow.template("packs", pack)
                target_n = count if count is not None else (len(items) if isinstance(items, list) else 0)
                workflow.parse_actions(items, target_n)
            elif count is not None:
                if type(count) is not int or not 1 <= count <= len(state["actions"]):
                    raise ValueError("未指定新动作包时，count 需在 1 至当前动作总数之间")
            if count is not None and type(count) is not int:
                raise ValueError("数量参数需为整数")
            if type(master_candidates) is not int or not 1 <= master_candidates <= 4:
                raise ValueError("候选母图数量需在 1 至 4 之间")
            if not isinstance(note, str):
                raise ValueError("版本备注需为字符串")
            if prepare_only:
                with self.server.reserve_project(root.name):
                    info = workflow.create_version(
                        root, tag=tag, style_name=style_name, pack=pack, count=count,
                        master_candidates=master_candidates, auto_approve_master=auto_approve,
                        note=note, start_run=False,
                    )
                self._send_json(HTTPStatus.OK, {"ok": True, "summary": info})
                return
            task = self.server.launch_task(
                root.name,
                "version-create",
                lambda: workflow.create_version(
                    root, tag=tag, style_name=style_name, pack=pack, count=count,
                    master_candidates=master_candidates, auto_approve_master=auto_approve,
                    note=note, start_run=True,
                ),
            )
            self._send_json(HTTPStatus.ACCEPTED, {"ok": True, "task": task})
            return

        self._send_error_json(HTTPStatus.NOT_FOUND, "未知项目操作")


def render_index_html(csrf_token: str) -> str:
    safe_token = json.dumps(csrf_token).replace("<", "\\u003c")
    return HTML_TEMPLATE.replace("__CSRF_TOKEN__", safe_token)


def create_server(host: str = "127.0.0.1", port: int = 8765, *, allow_remote: bool = False) -> StickerWebServer:
    return StickerWebServer(host=host, port=port, allow_remote=allow_remote)


def serve(host: str = "127.0.0.1", port: int = 8765, *, allow_remote: bool = False) -> None:
    server = create_server(host=host, port=port, allow_remote=allow_remote)
    bound_host, bound_port = server.server_address[:2]
    display_host = f"[{bound_host}]" if ":" in str(bound_host) else bound_host
    print(f"Sticker Factory 本地界面已启动：http://{display_host}:{bound_port} （按 Ctrl+C 停止）", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n正在关闭本地界面服务…", flush=True)
    finally:
        server.server_close()


HTML_TEMPLATE = """<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Sticker Factory · 本地工作台</title>
  <style>
    :root {
      --bg: #f4f6fa;
      --card: #ffffff;
      --line: #dde3ee;
      --text: #1f2937;
      --muted: #64748b;
      --primary: #3b5bdb;
      --primary-hover: #2f4ac0;
      --ok: #15803d;
      --ok-bg: #dcfce7;
      --warn: #b45309;
      --warn-bg: #fef3c7;
      --err: #b91c1c;
      --err-bg: #fee2e2;
      --checker-a: #eef2f7;
      --checker-b: #ffffff;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
      background: var(--bg);
      color: var(--text);
      display: flex;
      min-height: 100vh;
    }
    aside {
      width: 280px;
      background: var(--card);
      border-right: 1px solid var(--line);
      padding: 16px;
      display: flex;
      flex-direction: column;
      gap: 12px;
      flex-shrink: 0;
    }
    main {
      flex: 1;
      padding: 20px 24px 48px;
      overflow-x: hidden;
      max-width: 1320px;
    }
    h1 { font-size: 18px; margin: 0; }
    h2 { font-size: 16px; margin: 0 0 10px; }
    h3 { font-size: 14px; margin: 0 0 8px; }
    .muted { color: var(--muted); font-size: 12px; }
    button, select, input, textarea {
      font: inherit;
      font-size: 13px;
    }
    button, .btn-link {
      border: 1px solid var(--line);
      background: var(--card);
      color: var(--text);
      border-radius: 6px;
      padding: 6px 12px;
      cursor: pointer;
      text-decoration: none;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 6px;
    }
    button:hover, .btn-link:hover { background: #f8fafc; }
    button.primary {
      background: var(--primary);
      border-color: var(--primary);
      color: #fff;
    }
    button.primary:hover { background: var(--primary-hover); }
    button:disabled { opacity: 0.55; cursor: not-allowed; }
    input[type="text"], input[type="number"], select, textarea {
      border: 1px solid var(--line);
      border-radius: 6px;
      padding: 6px 8px;
      background: #fff;
      color: var(--text);
    }
    .proj-list { display: flex; flex-direction: column; gap: 6px; overflow-y: auto; }
    .proj-item {
      border: 1px solid var(--line);
      border-radius: 8px;
      padding: 10px;
      cursor: pointer;
      background: #fff;
      text-align: left;
      display: block;
      width: 100%;
    }
    .proj-item.active { border-color: var(--primary); box-shadow: 0 0 0 2px rgba(59,91,219,0.14); }
    .row { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
    .between { display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; }
    .badge {
      font-size: 11px;
      padding: 2px 7px;
      border-radius: 999px;
      font-weight: 600;
      background: #e2e8f0;
      color: #334155;
    }
    .badge.ok { background: var(--ok-bg); color: var(--ok); }
    .badge.warn { background: var(--warn-bg); color: var(--warn); }
    .badge.err { background: var(--err-bg); color: var(--err); }
    .card {
      background: var(--card);
      border: 1px solid var(--line);
      border-radius: 10px;
      padding: 16px;
      margin-bottom: 16px;
    }
    .notice {
      padding: 10px 14px;
      border-radius: 8px;
      margin-bottom: 14px;
      font-size: 13px;
      border: 1px solid var(--line);
      background: #fff;
    }
    .notice.err { background: var(--err-bg); color: var(--err); border-color: #fecaca; }
    .notice.ok { background: var(--ok-bg); color: var(--ok); border-color: #bbf7d0; }
    .notice.warn { background: var(--warn-bg); color: var(--warn); border-color: #fde68a; }
    .checker {
      background-image:
        linear-gradient(45deg, var(--checker-a) 25%, transparent 25%),
        linear-gradient(-45deg, var(--checker-a) 25%, transparent 25%),
        linear-gradient(45deg, transparent 75%, var(--checker-a) 75%),
        linear-gradient(-45deg, transparent 75%, var(--checker-a) 75%);
      background-size: 16px 16px;
      background-position: 0 0, 0 8px, 8px -8px, -8px 0;
      background-color: var(--checker-b);
    }
    .ref-grid {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
      gap: 14px;
    }
    .img-box {
      border: 1px solid var(--line);
      border-radius: 8px;
      padding: 8px;
      text-align: center;
    }
    .img-box img {
      max-width: 100%;
      max-height: 220px;
      object-fit: contain;
      display: block;
      margin: 0 auto;
    }
    .sticker-grid {
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(215px, 1fr));
      gap: 14px;
    }
    .sticker-card {
      border: 1px solid var(--line);
      border-radius: 10px;
      padding: 10px;
      background: #fff;
      display: flex;
      flex-direction: column;
      gap: 8px;
    }
    .sticker-card img {
      width: 100%;
      height: 180px;
      object-fit: contain;
      border-radius: 6px;
      border: 1px solid #edf1f7;
    }
    .form-grid {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
      gap: 10px;
    }
    label.field { display: flex; flex-direction: column; gap: 4px; font-size: 12px; color: var(--muted); }
    .profile-dl { display: grid; grid-template-columns: 72px 1fr; gap: 6px 10px; font-size: 12px; margin: 0; }
    .profile-dl dt { color: var(--muted); font-weight: 600; }
    .profile-dl dd { margin: 0; word-break: break-word; }
  </style>
</head>
<body>
  <aside>
    <div class="between">
      <div>
        <h1>Sticker Factory</h1>
        <div class="muted">本地表情包工作台</div>
      </div>
      <button id="btn-new" class="primary">新建</button>
    </div>
    <button id="btn-refresh">刷新列表</button>
    <div id="project-list" class="proj-list"></div>
  </aside>
  <main>
    <div id="flash"></div>
    <div id="workspace"></div>
  </main>
  <script>
    const CSRF_TOKEN = __CSRF_TOKEN__;
    const state = {
      meta: { styles: ["chibi"], packs: ["daily"], examples: [] },
      projects: [],
      tasks: {},
      selected: null,
      detail: null,
      creating: false,
      variant: "with_text",
      checkedIds: new Set(),
      captionDrafts: {},
      pollTimer: null
    };

    function el(tag, attrs = {}, children = []) {
      const node = document.createElement(tag);
      for (const [k, v] of Object.entries(attrs)) {
        if (v === null || v === undefined || v === false) continue;
        if (k === "className") node.className = v;
        else if (k === "text") node.textContent = String(v);
        else if (k === "checked") node.checked = Boolean(v);
        else if (k === "disabled") node.disabled = Boolean(v);
        else if (k === "value") node.value = String(v);
        else if (k.startsWith("on") && typeof v === "function") node.addEventListener(k.slice(2).toLowerCase(), v);
        else node.setAttribute(k, v === true ? "" : String(v));
      }
      const list = Array.isArray(children) ? children : [children];
      for (const c of list) {
        if (c === null || c === undefined || c === false) continue;
        node.appendChild(typeof c === "string" ? document.createTextNode(c) : c);
      }
      return node;
    }

    function flash(msg, kind = "ok") {
      const box = document.getElementById("flash");
      box.replaceChildren();
      if (!msg) return;
      box.appendChild(el("div", { className: "notice " + kind, text: msg }));
    }

    async function api(path, body = null) {
      const opts = { headers: {} };
      if (body !== null) {
        opts.method = "POST";
        opts.headers["Content-Type"] = "application/json";
        opts.headers["X-Sticker-Token"] = CSRF_TOKEN;
        opts.body = JSON.stringify(body);
      }
      const resp = await fetch(path, opts);
      const data = await resp.json().catch(() => ({ ok: false, error: "响应解析失败" }));
      if (!resp.ok || data.ok === false) {
        throw new Error(data.error || ("请求失败: HTTP " + resp.status));
      }
      return data;
    }

    function fileToBase64(file) {
      return new Promise((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(String(reader.result || ""));
        reader.onerror = () => reject(new Error("读取本地文件失败"));
        reader.readAsDataURL(file);
      });
    }

    function badgeClass(st) {
      if (st === "complete" || st === "accepted") return "badge ok";
      if (st === "failed" || st === "interrupted" || st === "invalid") return "badge err";
      if (st === "running" || st === "waiting" || st === "manual" || st === "confirm") return "badge warn";
      return "badge";
    }

    async function loadList(keepSelection = true) {
      const data = await api("/api/projects");
      state.projects = data.projects || [];
      state.tasks = data.tasks || {};
      if (!keepSelection || (!state.selected && state.projects.length && !state.creating)) {
        const firstValid = state.projects.find(p => p.stage !== "invalid");
        state.selected = firstValid ? firstValid.name : null;
      }
      renderSidebar();
      if (state.selected && !state.creating) {
        await loadProject(state.selected);
      } else {
        renderWorkspace();
      }
      schedulePoll();
    }

    async function loadProject(name) {
      try {
        const prev = state.selected;
        state.selected = name;
        state.creating = false;
        const detail = await api("/api/projects/" + encodeURIComponent(name));
        state.detail = detail;
        if (prev !== name) {
          state.checkedIds = new Set();
          state.captionDrafts = {};
        }
        for (const s of detail.stickers || []) {
          if (!(s.id in state.captionDrafts)) state.captionDrafts[s.id] = s.caption || "";
        }
        renderSidebar();
        renderWorkspace();
      } catch (err) {
        flash(err.message, "err");
      }
    }

    function schedulePoll() {
      if (state.pollTimer) {
        clearTimeout(state.pollTimer);
        state.pollTimer = null;
      }
      const anyRunning = Object.values(state.tasks).some(t => t && t.running) ||
        (state.detail && (state.detail.summary.locked ||
          (state.detail.active_task && state.detail.active_task.running)));
      if (anyRunning) {
        state.pollTimer = setTimeout(() => loadList(true).catch(() => {}), 2500);
      }
    }

    function renderSidebar() {
      const list = document.getElementById("project-list");
      list.replaceChildren();
      if (!state.projects.length) {
        list.appendChild(el("div", { className: "muted", text: "暂无项目，点击右上角“新建”创建。" }));
        return;
      }
      for (const p of state.projects) {
        const task = state.tasks[p.name];
        const busy = p.locked || (task && task.running);
        const item = el("button", {
          className: "proj-item" + (!state.creating && state.selected === p.name ? " active" : ""),
          onClick: () => {
            if (p.stage === "invalid") { flash(p.error || "项目状态文件已损坏", "err"); return; }
            state.captionDrafts = {};
            loadProject(p.name);
          }
        }, [
          el("div", { className: "between" }, [
            el("strong", { text: p.name + " (" + p.version + ")" }),
            el("span", { className: badgeClass(busy ? "running" : p.status), text: busy ? "运行中" : (p.stage + "/" + p.status) })
          ]),
          el("div", {
            className: "muted",
            style: "margin-top:4px",
            text: "通过 " + (p.counts ? p.counts.accepted : 0) + "/" + p.total + " · " + (p.style || "-")
          })
        ]);
        list.appendChild(item);
      }
    }

    function renderCreateForm() {
      const nameIn = el("input", { type: "text", placeholder: "如 demo" });
      const exSel = el("select", {}, [
        el("option", { value: "", text: "-- 使用上传立绘文件 --" }),
        ...state.meta.examples.map(ex => el("option", { value: ex, text: "examples/" + ex }))
      ]);
      const fileIn = el("input", { type: "file", accept: "image/*" });
      const masterIn = el("input", { type: "file", accept: "image/png" });
      const styleSel = el("select", {}, state.meta.styles.map(s => el("option", { value: s, text: s })));
      const packSel = el("select", {}, state.meta.packs.map(p => el("option", { value: p, text: p })));
      const countIn = el("input", { type: "number", min: "1", max: "24", value: "4" });
      const layoutSel = el("select", {}, [
        el("option", { value: "grid", text: "grid (2×2 四宫格)" }),
        el("option", { value: "single", text: "single (逐张绘制)" })
      ]);
      const reviewSel = el("select", {}, [
        el("option", { value: "ai", text: "ai (agy 读图审核)" }),
        el("option", { value: "local", text: "local (仅本地透明/边界检查)" })
      ]);
      const candIn = el("input", { type: "number", min: "1", max: "4", value: "1" });
      const packRevChk = el("input", { type: "checkbox" });
      const autoAppChk = el("input", { type: "checkbox" });

      const submitBtn = el("button", {
        className: "primary",
        text: "创建并启动生成",
        onClick: async () => {
          try {
            submitBtn.disabled = true;
            const payload = {
              name: nameIn.value.trim(),
              style: styleSel.value,
              pack: packSel.value,
              count: Number(countIn.value || 4),
              layout: layoutSel.value,
              review: reviewSel.value,
              master_candidates: Number(candIn.value || 1),
              pack_review: packRevChk.checked,
              auto_approve_master: autoAppChk.checked
            };
            if (exSel.value) {
              payload.example = exSel.value;
            } else if (fileIn.files && fileIn.files[0]) {
              payload.image_base64 = await fileToBase64(fileIn.files[0]);
            } else {
              throw new Error("请选择示例立绘或上传本地立绘图片");
            }
            if (masterIn.files && masterIn.files[0]) {
              payload.master_base64 = await fileToBase64(masterIn.files[0]);
            }
            const res = await api("/api/projects", payload);
            flash("已创建项目 " + res.name + " 并启动后台任务");
            state.creating = false;
            state.selected = res.name;
            await loadList(true);
          } catch (err) {
            flash(err.message, "err");
          } finally {
            submitBtn.disabled = false;
          }
        }
      });

      return el("div", { className: "card" }, [
        el("h2", { text: "新建表情包项目" }),
        el("p", { className: "muted", text: "注意：启动生成会调用本机已登录的 Codex 与 agy CLI，可能消耗订阅额度。" }),
        el("div", { className: "form-grid" }, [
          el("label", { className: "field" }, ["项目名称", nameIn]),
          el("label", { className: "field" }, ["内置示例立绘", exSel]),
          el("label", { className: "field" }, ["或上传立绘图片", fileIn]),
          el("label", { className: "field" }, ["可选：已有透明母图 PNG", masterIn]),
          el("label", { className: "field" }, ["风格模板", styleSel]),
          el("label", { className: "field" }, ["动作清单", packSel]),
          el("label", { className: "field" }, ["生成数量 (count)", countIn]),
          el("label", { className: "field" }, ["出图布局", layoutSel]),
          el("label", { className: "field" }, ["审核模式", reviewSel]),
          el("label", { className: "field" }, ["候选母图张数 (1-4)", candIn])
        ]),
        el("div", { className: "row", style: "margin-top:12px" }, [
          el("label", { className: "row muted" }, [packRevChk, "开启整套一致性 AI 复核"]),
          el("label", { className: "row muted" }, [autoAppChk, "母图达标时自动确认继续"])
        ]),
        el("div", { className: "row", style: "margin-top:14px" }, [
          submitBtn,
          el("button", { text: "取消", onClick: () => { state.creating = false; renderWorkspace(); } })
        ])
      ]);
    }

    function renderWorkspace() {
      const ws = document.getElementById("workspace");
      ws.replaceChildren();
      if (state.creating) {
        ws.appendChild(renderCreateForm());
        return;
      }
      if (!state.detail) {
        ws.appendChild(el("div", { className: "card muted", text: "请在左侧选择已有项目，或点击“新建”创建新项目。" }));
        return;
      }
      const d = state.detail;
      const s = d.summary;
      const encName = encodeURIComponent(s.name);
      const task = d.active_task || state.tasks[s.name];
      const busy = Boolean(s.locked || (task && task.running));

      if (task && task.error && !task.running) {
        ws.appendChild(el("div", { className: "notice err", text: "最近后台任务（" + task.action + "）失败：" + task.error }));
      } else if (busy) {
        ws.appendChild(el("div", {
          className: "notice warn",
          text: "正在执行任务" + (task && task.action ? "（" + task.action + "）" : "") + "，阶段：" + s.stage + "，页面将自动刷新进度…"
        }));
      }

      // 顶部概览与快捷操作卡片
      const headerActions = [];
      if (s.stage === "confirm") {
        headerActions.push(el("button", {
          className: "primary",
          disabled: busy,
          text: "确认母图并生成表情",
          onClick: async () => {
            try {
              await api("/api/projects/" + encName + "/resume", { approve_master: true });
              flash("已确认母图，后台开始生成表情");
              await loadList(true);
            } catch (e) { flash(e.message, "err"); }
          }
        }));
      } else if (s.stage !== "complete" && s.stage !== "manual") {
        headerActions.push(el("button", {
          className: "primary",
          disabled: busy,
          text: "继续 / 重试当前阶段 (resume)",
          onClick: async () => {
            try {
              await api("/api/projects/" + encName + "/resume", { approve_master: false });
              flash("已启动恢复任务");
              await loadList(true);
            } catch (e) { flash(e.message, "err"); }
          }
        }));
      }
      if (s.stage === "complete" && s.total >= 2) {
        headerActions.push(el("button", {
          disabled: busy,
          text: "整套一致性 AI 复核",
          onClick: async () => {
            try {
              await api("/api/projects/" + encName + "/review-pack", { auto_retry: false });
              flash("已启动整套一致性 AI 复核");
              await loadList(true);
            } catch (e) { flash(e.message, "err"); }
          }
        }));
      }
      if (s.has_output) {
        headerActions.push(el("a", {
          className: "btn-link",
          href: "/api/projects/" + encName + "/assets/zip?t=" + d.mtimes.zip,
          text: "下载 stickers.zip"
        }));
      }

      ws.appendChild(el("div", { className: "card" }, [
        el("div", { className: "between" }, [
          el("div", {}, [
            el("div", { className: "row" }, [
              el("h2", { style: "margin:0", text: s.name + " · 版本 " + s.version }),
              el("span", { className: badgeClass(busy ? "running" : s.status), text: "阶段: " + s.stage + " / 状态: " + s.status })
            ]),
            el("div", {
              className: "muted",
              style: "margin-top:6px",
              text: "风格：" + (s.style || "-") + " · 布局：" + s.layout + " · 审核：" + s.review +
                    " · 尺寸：" + s.size + "px · 已通过：" + s.counts.accepted + "/" + s.total +
                    " · 累计补画：" + s.redraws + " 次"
            }),
            el("div", { className: "muted", style: "margin-top:4px", text: "下一步：" + s.next_step })
          ]),
          el("div", { className: "row" }, headerActions)
        ]),
        s.error ? el("div", { className: "notice err", style: "margin-top:10px;margin-bottom:0", text: "错误信息：" + s.error }) : null
      ]));

      // 版本管理栏
      const vNoteIn = el("input", { type: "text", placeholder: "快照备注（可选）", style: "width:160px" });
      const vStyleSel = el("select", {}, state.meta.styles.map(st => el("option", { value: st, text: "新版本风格: " + st })));
      const vCandIn = el("input", { type: "number", min: "1", max: "4", value: "1", style: "width:64px", title: "候选母图张数" });
      ws.appendChild(el("div", { className: "card" }, [
        el("div", { className: "between" }, [
          el("h3", { style: "margin:0", text: "角色版本管理" }),
          el("div", { className: "row" }, [
            vNoteIn,
            el("button", {
              disabled: busy,
              text: "保存当前版本快照",
              onClick: async () => {
                try {
                  await api("/api/projects/" + encName + "/versions/save", { note: vNoteIn.value.trim(), overwrite: true });
                  flash("已保存版本快照 " + s.version);
                  await loadProject(s.name);
                } catch (e) { flash(e.message, "err"); }
              }
            }),
            vStyleSel,
            vCandIn,
            el("button", {
              disabled: busy || !d.profile,
              text: "派生新版本并画母图",
              onClick: async () => {
                try {
                  const res = await api("/api/projects/" + encName + "/versions/create", {
                    style: vStyleSel.value,
                    master_candidates: Number(vCandIn.value || 1),
                    note: vNoteIn.value.trim()
                  });
                  flash("已启动新版本派生与母图生成任务");
                  await loadList(true);
                } catch (e) { flash(e.message, "err"); }
              }
            })
          ])
        ]),
        el("div", { className: "row", style: "margin-top:10px" }, (d.versions || []).map(v =>
          el("button", {
            disabled: busy || v.active,
            className: v.active ? "primary" : "",
            text: (v.active ? "当前 " : "切换 ") + v.tag + " (" + (v.style || "-") + " " + v.accepted + "/" + v.total + (v.note ? " · " + v.note : "") + ")",
            onClick: async () => {
              try {
                await api("/api/projects/" + encName + "/versions/checkout", { tag: v.tag });
                state.captionDrafts = {};
                flash("已切换到版本 " + v.tag);
                await loadList(true);
              } catch (e) { flash(e.message, "err"); }
            }
          })
        ))
      ]));

      // 立绘、母图与角色档案面板
      const refBoxes = [
        el("div", { className: "img-box checker" }, [
          el("img", { src: "/api/projects/" + encName + "/assets/original?t=" + d.mtimes.original, alt: "原始立绘" }),
          el("div", { className: "muted", style: "margin-top:6px", text: "原始立绘 (original.png)" })
        ])
      ];
      if (s.has_master) {
        refBoxes.push(el("div", { className: "img-box checker" }, [
          el("img", { src: "/api/projects/" + encName + "/assets/master?t=" + d.mtimes.master, alt: "当前母图" }),
          el("div", { className: "muted", style: "margin-top:6px", text: "锁定母图 (master.png)" })
        ]));
      }
      if (d.profile) {
        const dlChildren = [];
        for (const [label, key] of [["脸型", "face"], ["发型", "hair"], ["眼睛", "eyes"], ["服饰", "outfit"], ["配饰", "accessories"]]) {
          if (d.profile[key]) {
            dlChildren.push(el("dt", { text: label }), el("dd", { text: d.profile[key] }));
          }
        }
        if (Array.isArray(d.profile.must_preserve) && d.profile.must_preserve.length) {
          dlChildren.push(el("dt", { text: "必留特征" }), el("dd", { text: d.profile.must_preserve.join("；") }));
        }
        refBoxes.push(el("div", { className: "img-box", style: "text-align:left;grid-column:span 2" }, [
          el("h3", { text: "角色特征档案 (character.json)" }),
          el("dl", { className: "profile-dl" }, dlChildren)
        ]));
      }

      const masterCandSection = [];
      if (s.stage === "confirm") {
        const uploadMasterIn = el("input", { type: "file", accept: "image/png" });
        masterCandSection.push(el("div", { style: "margin-top:12px;padding-top:12px;border-top:1px solid var(--line)" }, [
          el("div", { className: "between" }, [
            el("strong", { style: "font-size:13px", text: "母图确认阶段：可切换候选母图或上传外部透明母图" }),
            el("div", { className: "row" }, [
              uploadMasterIn,
              el("button", {
                disabled: busy,
                text: "上传并替换母图",
                onClick: async () => {
                  try {
                    if (!uploadMasterIn.files || !uploadMasterIn.files[0]) throw new Error("请先选择透明 PNG 母图");
                    const b64 = await fileToBase64(uploadMasterIn.files[0]);
                    await api("/api/projects/" + encName + "/select-master", { image_base64: b64 });
                    flash("已替换为上传的母图");
                    await loadProject(s.name);
                  } catch (e) { flash(e.message, "err"); }
                }
              })
            ])
          ]),
          d.master_candidates && d.master_candidates.length > 1 ? el("div", { className: "ref-grid", style: "margin-top:10px" },
            d.master_candidates.map(mc => el("div", { className: "img-box checker" }, [
              el("img", { src: "/api/projects/" + encName + "/assets/master_candidate/" + mc.id + "?t=" + d.mtimes.master, alt: "候选 " + mc.id }),
              el("div", {
                className: "muted",
                style: "margin:6px 0",
                text: "候选 " + mc.id + (mc.rating ? " · 评分 " + mc.rating.score : "") + (mc.selected ? " [当前选用]" : "")
              }),
              el("button", {
                disabled: busy || mc.selected,
                text: mc.selected ? "当前选用" : "选用候选 " + mc.id,
                onClick: async () => {
                  try {
                    await api("/api/projects/" + encName + "/select-master", { candidate: mc.id });
                    flash("已切换为候选母图 " + mc.id);
                    await loadProject(s.name);
                  } catch (e) { flash(e.message, "err"); }
                }
              })
            ]))
          ) : null
        ]));
      }
      ws.appendChild(el("div", { className: "card" }, [
        el("h3", { text: "参考原画 · 母图 · 角色档案" }),
        el("div", { className: "ref-grid" }, refBoxes),
        ...masterCandSection
      ]));

      // 整套复核报告卡片
      if (s.pack_review) {
        const pr = s.pack_review;
        const outliers = Array.isArray(pr.outliers) ? pr.outliers : [];
        ws.appendChild(el("div", { className: "card" }, [
          el("div", { className: "between" }, [
            el("div", { className: "row" }, [
              el("h3", { style: "margin:0", text: "整套一致性 AI 复核报告" }),
              el("span", {
                className: pr.passed ? "badge ok" : "badge warn",
                text: (pr.passed ? "通过" : "建议关注") + " · " + pr.consistency_score + " 分"
              })
            ]),
            pr.sheet ? el("a", {
              className: "btn-link",
              href: "/api/projects/" + encName + "/assets/pack_review?t=" + d.mtimes.preview,
              target: "_blank",
              rel: "noopener",
              text: "查看复核拼图"
            }) : null
          ]),
          el("div", { style: "font-size:13px;margin-top:8px", text: pr.summary || "" }),
          outliers.length ? el("div", { style: "margin-top:8px" }, outliers.map(o =>
            el("div", { className: "muted", text: "异常编号 " + o.id + "：" + o.issue })
          )) : null
        ]));
      }

      // 表情卡片网格与本地改字/补画/扩充工作台
      const variantBar = el("div", { className: "row" }, [
        ["with_text", "带字成品"],
        ["transparent", "透明无字"],
        ["raw", "原始切片"],
        ["preview", "整套总览图"]
      ].map(([v, label]) => el("button", {
        className: state.variant === v ? "primary" : "",
        text: label,
        onClick: () => { state.variant = v; renderWorkspace(); }
      })));

      let mediaContent;
      if (state.variant === "preview") {
        mediaContent = s.has_output ? el("div", { className: "img-box" }, [
          el("img", {
            src: "/api/projects/" + encName + "/assets/preview?t=" + d.mtimes.preview,
            style: "max-height:760px",
            alt: "整套预览图"
          })
        ]) : el("div", { className: "muted", text: "项目尚未导出整套预览图。" });
      } else {
        mediaContent = el("div", { className: "sticker-grid" }, (d.stickers || []).map(st => {
          const v = (state.variant === "with_text" && st.has_with_text) ? "with_text"
            : (state.variant === "transparent" && st.has_transparent) ? "transparent"
            : st.has_raw ? "raw" : null;
          const chk = el("input", {
            type: "checkbox",
            checked: state.checkedIds.has(st.id),
            onChange: (ev) => {
              if (ev.target.checked) state.checkedIds.add(st.id);
              else state.checkedIds.delete(st.id);
            }
          });
          const capIn = el("input", {
            type: "text",
            value: state.captionDrafts[st.id] ?? st.caption,
            placeholder: "本地配字",
            onInput: (ev) => { state.captionDrafts[st.id] = ev.target.value; }
          });
          return el("div", { className: "sticker-card" }, [
            el("div", { className: "between" }, [
              el("label", { className: "row", style: "font-weight:600;font-size:13px;cursor:pointer" }, [
                chk, st.id + " · " + (st.action.name || "")
              ]),
              el("span", { className: badgeClass(st.status), text: st.status + (st.review ? " " + st.review.score : "") })
            ]),
            v ? el("img", {
              className: "checker",
              src: "/api/projects/" + encName + "/assets/sticker/" + v + "/" + st.id + "?t=" + st.mtime,
              alt: st.id
            }) : el("div", {
              className: "checker muted",
              style: "height:180px;display:flex;align-items:center;justify-content:center;border-radius:6px",
              text: "待生成"
            }),
            el("div", { className: "muted", text: [st.action.expression, st.action.pose, st.action.effects].filter(Boolean).join(" / ") }),
            capIn,
            (st.feedback || (st.review && st.review.feedback))
              ? el("div", { className: "muted", style: "font-size:11px", text: "审核：" + (st.feedback || st.review.feedback) })
              : null
          ]);
        }));
      }

      const sizeIn = el("input", { type: "number", min: "128", max: "1024", value: String(s.size || 512), style: "width:84px" });
      const retryReasonIn = el("input", { type: "text", placeholder: "给绘图模型的修改建议（如：两根食指尖轻轻相触）", style: "flex:1;min-width:220px" });
      const appendPackSel = el("select", {}, state.meta.packs.map(p => el("option", { value: p, text: "追加清单: " + p })));
      const conflictSel = el("select", {}, [
        el("option", { value: "error", text: "编号冲突: 报错" }),
        el("option", { value: "skip", text: "编号冲突: 跳过" }),
        el("option", { value: "renumber", text: "编号冲突: 自动重编号" })
      ]);
      const customPoseIn = el("input", { type: "text", placeholder: "新增动作描述（如：抱着奶茶开心打滚）", style: "min-width:200px" });
      const customTextIn = el("input", { type: "text", placeholder: "本地配字（如：快乐加倍）", style: "width:140px" });
      const customIdIn = el("input", { type: "text", placeholder: "编号(可选)", style: "width:86px" });

      ws.appendChild(el("div", { className: "card" }, [
        el("div", { className: "between", style: "margin-bottom:12px" }, [
          el("h3", { style: "margin:0", text: "表情列表与操作工作台" }),
          variantBar
        ]),
        mediaContent,
        el("div", { style: "margin-top:16px;padding-top:14px;border-top:1px solid var(--line);display:flex;flex-direction:column;gap:10px" }, [
          el("div", { className: "row" }, [
            el("strong", { style: "font-size:13px", text: "本地配字导出（不消耗额度）：" }),
            el("span", { className: "muted", text: "边长(px)" }),
            sizeIn,
            el("button", {
              className: "primary",
              disabled: busy || (s.stage !== "complete" && s.stage !== "export"),
              text: "保存配字并重新导出",
              onClick: async () => {
                try {
                  await api("/api/projects/" + encName + "/captions", {
                    captions: state.captionDrafts,
                    size: Number(sizeIn.value || 512)
                  });
                  flash("配字已保存并重新导出 PNG、预览与 ZIP");
                  await loadProject(s.name);
                } catch (e) { flash(e.message, "err"); }
              }
            })
          ]),
          el("div", { className: "row" }, [
            el("strong", { style: "font-size:13px", text: "勾选单张重画：" }),
            retryReasonIn,
            el("button", {
              disabled: busy || (s.stage !== "complete" && s.stage !== "manual"),
              text: "重画已勾选表情",
              onClick: async () => {
                try {
                  const ids = Array.from(state.checkedIds);
                  if (!ids.length) throw new Error("请先在上方卡片勾选要重画的表情编号");
                  await api("/api/projects/" + encName + "/retry", { ids, reason: retryReasonIn.value.trim() });
                  flash("已提交单张补画任务：" + ids.join(", "));
                  state.checkedIds.clear();
                  await loadList(true);
                } catch (e) { flash(e.message, "err"); }
              }
            })
          ]),
          el("div", { className: "row" }, [
            el("strong", { style: "font-size:13px", text: "扩充与自定义：" }),
            appendPackSel,
            conflictSel,
            el("button", {
              disabled: busy || s.stage !== "complete",
              text: "追加动作包",
              onClick: async () => {
                try {
                  await api("/api/projects/" + encName + "/append", {
                    pack: appendPackSel.value,
                    on_conflict: conflictSel.value
                  });
                  flash("已启动动作包追加任务");
                  await loadList(true);
                } catch (e) { flash(e.message, "err"); }
              }
            }),
            customPoseIn,
            customTextIn,
            customIdIn,
            el("button", {
              disabled: busy || s.stage !== "complete",
              text: "新增单张表情",
              onClick: async () => {
                try {
                  await api("/api/projects/" + encName + "/create", {
                    description: customPoseIn.value.trim(),
                    text: customTextIn.value.trim() || null,
                    id: customIdIn.value.trim() || null
                  });
                  flash("已启动自定义表情生成任务");
                  customPoseIn.value = "";
                  customTextIn.value = "";
                  customIdIn.value = "";
                  await loadList(true);
                } catch (e) { flash(e.message, "err"); }
              }
            })
          ])
        ])
      ]));
    }

    document.getElementById("btn-new").addEventListener("click", () => {
      state.creating = true;
      renderSidebar();
      renderWorkspace();
    });
    document.getElementById("btn-refresh").addEventListener("click", () => loadList(true).catch(e => flash(e.message, "err")));

    (async () => {
      try {
        const meta = await api("/api/meta");
        state.meta = meta;
        await loadList(false);
      } catch (err) {
        flash(err.message, "err");
      }
    })();
  </script>
</body>
</html>
"""

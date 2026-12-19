import base64
import http.client
import io
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import quote
import zipfile
import zlib
import struct

from PIL import Image

from sticker.pipeline.images import load_image
from sticker.pipeline.workflow import lock_project, project
from sticker.web import create_server, validate_bind_host

FAKE_CLI = Path(__file__).with_name("fake_cli.py").resolve()


class WebServerTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(temp.name)
        for cmd in ("agy", "codex"):
            path = Path(cmd)
            path.write_text(f"#!{sys.executable}\n" + FAKE_CLI.read_text("utf-8"), "utf-8")
            path.chmod(0o700)
        env = patch.dict(os.environ, PATH=temp.name, FAKE_MODE="")
        env.start()
        self.addCleanup(env.stop)
        digits = patch("sticker.agents.antigravity.secrets.randbelow", return_value=23456)
        digits.start()
        self.addCleanup(digits.stop)

        Path("examples").mkdir()
        Image.new("RGB", (180, 240), "pink").save("examples/sample.png")

        self.server = create_server("127.0.0.1", 0)
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop_server)

    def _stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5.0)

    def request(self, method: str, path: str, body: bytes | dict | None = None,
                headers: dict | None = None, *, auth: bool = True):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            hdrs = {}
            payload = None
            if isinstance(body, dict):
                payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
                hdrs["Content-Type"] = "application/json"
            elif isinstance(body, bytes):
                payload = body
            if method == "POST" and auth:
                hdrs["X-Sticker-Token"] = self.server.csrf_token
            if headers:
                hdrs.update(headers)
            conn.request(method, path, body=payload, headers=hdrs)
            resp = conn.getresponse()
            raw = resp.read()
            resp_headers = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, resp_headers, raw
        finally:
            conn.close()

    def test_bind_host_and_http_security_defenses(self):
        with self.assertRaisesRegex(ValueError, "回环地址"):
            validate_bind_host("0.0.0.0", 8765, allow_remote=False)
        validate_bind_host("0.0.0.0", 8765, allow_remote=True)
        validate_bind_host("localhost", 8765, allow_remote=False)
        validate_bind_host("::1", 8765, allow_remote=False)

        # 首页安全头与内嵌 CSRF 令牌
        st, hdrs, html = self.request("GET", "/")
        self.assertEqual(st, 200)
        self.assertIn("content-security-policy", hdrs)
        self.assertEqual(hdrs.get("x-frame-options"), "DENY")
        self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
        self.assertIn(self.server.csrf_token, html.decode("utf-8"))

        # DNS 重绑定防御：伪造 Host 头必须 403
        st, _, _ = self.request("GET", "/api/projects", headers={"Host": f"evil.example:{self.port}"})
        self.assertEqual(st, 403)

        # CSRF 与跨源 Origin 防御
        st, _, _ = self.request("POST", "/api/projects", {"name": "x"}, auth=False)
        self.assertEqual(st, 403)
        st, _, _ = self.request("POST", "/api/projects", {"name": "x"},
                                headers={"X-Sticker-Token": "wrong"})
        self.assertEqual(st, 403)
        st, _, _ = self.request("POST", "/api/projects", {"name": "x"},
                                headers={"Origin": "http://evil.example"})
        self.assertEqual(st, 403)
        st, _, _ = self.request("POST", "/api/projects", b"{}",
                                headers={"Content-Type": "text/plain"})
        self.assertEqual(st, 415)

        # 超大 Content-Length 拦截
        st, _, _ = self.request(
            "POST", "/api/projects/demo/captions", b"{}",
            headers={"Content-Type": "application/json", "Content-Length": "999999"},
        )
        self.assertEqual(st, 413)

        # 编码斜杠与路径穿越拦截
        for bad_path in (
            "/api/projects/..%2foutside",
            "/api/projects/..",
            "/api/projects/demo/assets/..%2ftasks.json",
            "/api/projects/demo/assets/../../tasks.json",
        ):
            st, _, _ = self.request("GET", bad_path)
            self.assertIn(st, (400, 403, 404))

        # 空 Origin 或带路径的 Origin 必须拒绝
        st, _, _ = self.request("POST", "/api/projects", {"name": "x"}, headers={"Origin": ""})
        self.assertEqual(st, 403)
        st, _, _ = self.request("POST", "/api/projects", {"name": "x"},
                                headers={"Origin": f"http://127.0.0.1:{self.port}/extra"})
        self.assertEqual(st, 403)

        # --allow-remote 配合 0.0.0.0 时仅放行合法非零 IP 字面量，严禁放行外部域名（防 DNS Rebinding）
        wild = create_server("0.0.0.0", 0, allow_remote=True)
        try:
            wport = wild.server_port
            self.assertFalse(wild.valid_host(f"evil.attacker.com:{wport}"))
            self.assertFalse(wild.valid_host(f"0.0.0.0:{wport}"))
            self.assertTrue(wild.valid_host(f"192.168.1.25:{wport}"))
            self.assertTrue(wild.valid_host(f"127.0.0.1:{wport}"))
            self.assertTrue(wild.valid_host(f"[2001:db8::1]:{wport}"))
        finally:
            wild.server_close()

        # IPv6 ::1 与 [::1] 实际绑定与请求验证
        v6 = create_server("[::1]", 0)
        v6_thread = threading.Thread(target=v6.serve_forever, daemon=True)
        v6_thread.start()
        try:
            conn6 = http.client.HTTPConnection("::1", v6.server_port, timeout=5)
            try:
                conn6.request("GET", "/api/meta", headers={"Host": f"[::1]:{v6.server_port}"})
                resp6 = conn6.getresponse()
                resp6.read()
                self.assertEqual(resp6.status, 200)
            finally:
                conn6.close()
        finally:
            v6.shutdown()
            v6.server_close()
            v6_thread.join(timeout=5.0)

    @staticmethod
    def _minimal_huge_png_b64(width: int = 10000, height: int = 10000) -> str:
        # 构造极小体积但像素达 1 亿（触发 Pillow DecompressionBombWarning 区间）的合法 PNG 头+压缩块
        def chunk(tag: bytes, data: bytes) -> bytes:
            return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xffffffff)

        ihdr = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
        comp = zlib.compressobj(level=1)
        row = b"\x00" + (b"\x00" * width)
        idat_parts = [comp.compress(row) for _ in range(height)]
        idat_parts.append(comp.flush())
        png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", b"".join(idat_parts)) + chunk(b"IEND", b"")
        return base64.b64encode(png).decode("ascii")

    def test_end_to_end_web_workflow_and_symlink_protection(self):
        st, _, raw = self.request("GET", "/api/meta")
        self.assertEqual(st, 200)
        meta = json.loads(raw)
        self.assertIn("pixel", meta["styles"])
        self.assertEqual(meta["examples"], ["sample.png"])

        # 上传 Base64 立绘创建中文名项目（2 张候选母图）
        buf = io.BytesIO()
        Image.new("RGB", (160, 220), "orange").save(buf, format="PNG")
        b64_img = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")

        st, _, raw = self.request("POST", "/api/projects", {
            "name": "网页角色",
            "image_base64": b64_img,
            "style": "doodle",
            "pack": "daily",
            "count": 2,
            "layout": "single",
            "master_candidates": 2,
            "pack_review": "not-a-bool",
        })
        self.assertEqual(st, 400)  # 非布尔值严格拦截

        # Web 端严禁传入任意本地 YAML 文件路径作为 style 或 pack
        secret_yaml = Path("secret.yaml")
        secret_yaml.write_text("name: 机密\napi_secret: TOP_SECRET\n", "utf-8")
        st, _, raw = self.request("POST", "/api/projects", {
            "name": "窃密测试",
            "image_base64": b64_img,
            "style": str(secret_yaml.resolve()),
        })
        self.assertEqual(st, 400)
        self.assertNotIn("TOP_SECRET", raw.decode("utf-8"))
        self.assertFalse(project("窃密测试").exists())

        # 1 亿像素（DecompressionBombWarning 区间）在 -W error 下必须干净返回 400 而非崩溃断连
        huge_b64 = self._minimal_huge_png_b64(10000, 10000)
        st, _, raw = self.request("POST", "/api/projects", {
            "name": "超大像素",
            "image_base64": huge_b64,
        })
        self.assertEqual(st, 400)
        self.assertIn("2500 万像素", raw.decode("utf-8"))

        st, _, raw = self.request("POST", "/api/projects", {
            "name": "网页角色",
            "image_base64": b64_img,
            "style": "doodle",
            "pack": "daily",
            "count": 2,
            "layout": "single",
            "master_candidates": 2,
            "pack_review": True,
        })
        self.assertEqual(st, 202, raw.decode("utf-8"))
        self.server.wait_tasks()

        enc = quote("网页角色")
        st, _, raw = self.request("GET", f"/api/projects/{enc}")
        self.assertEqual(st, 200)
        detail = json.loads(raw)
        self.assertEqual(detail["summary"]["stage"], "confirm")
        self.assertEqual(len(detail["master_candidates"]), 2)

        # 切换候选母图 01 并读取候选图像资源
        st, _, img_bytes = self.request("GET", f"/api/projects/{enc}/assets/master_candidate/01")
        self.assertEqual(st, 200)
        self.assertEqual(img_bytes[:8], b"\x89PNG\r\n\x1a\n")
        st, _, raw = self.request("POST", f"/api/projects/{enc}/select-master", {"candidate": "01"})
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(raw)["result"]["selected"], "01")

        # 持锁时并发请求应返回 409 Conflict
        root = project("网页角色")
        with lock_project(root):
            st, _, _ = self.request("POST", f"/api/projects/{enc}/resume", {"approve_master": True})
            self.assertEqual(st, 409)

        # 确认母图 -> 生成表情 -> 自动整套复核 -> 完成导出
        st, _, _ = self.request("POST", f"/api/projects/{enc}/resume", {"approve_master": True})
        self.assertEqual(st, 202)
        self.server.wait_tasks()

        st, _, raw = self.request("GET", f"/api/projects/{enc}")
        detail = json.loads(raw)
        self.assertEqual(detail["summary"]["stage"], "complete")
        self.assertTrue(detail["summary"]["pack_review"]["passed"])

        # 下载中文名项目 ZIP（验证 RFC 5987 Content-Disposition 不触发 Latin-1 编码异常）
        st, zip_hdrs, zip_bytes = self.request("GET", f"/api/projects/{enc}/assets/zip")
        self.assertEqual(st, 200)
        self.assertIn("filename*=utf-8''", zip_hdrs["content-disposition"].lower())
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as archive:
            self.assertEqual(len(archive.namelist()), 4)

        # 配字修改：缺字表情符号必须原子报错且不污染已有 captions.yaml 与成品；合法改字则立即重导出
        st, _, _ = self.request("POST", f"/api/projects/{enc}/captions", {
            "captions": {"001": "😢"}, "size": 256,
        })
        self.assertEqual(st, 400)
        self.assertEqual(load_image(root / "output/with_text/001.png").size, (512, 512))

        st, _, raw = self.request("POST", f"/api/projects/{enc}/captions", {
            "captions": {"001": "网页改字！", "002": "气鼓鼓"}, "size": 256,
        })
        self.assertEqual(st, 200)
        self.assertEqual(load_image(root / "output/with_text/001.png").size, (256, 256))

        # 软链与命名管道（FIFO）防御：必须立即返回 403 且绝不阻塞挂起
        secret = Path("外部秘密.png")
        Image.new("RGBA", (64, 64), "red").save(secret)
        sticker_png = root / "output/with_text/001.png"
        original_sticker = sticker_png.read_bytes()
        sticker_png.unlink()
        sticker_png.symlink_to(secret.resolve())
        st, _, _ = self.request("GET", f"/api/projects/{enc}/assets/sticker/with_text/001")
        self.assertEqual(st, 403)
        sticker_png.unlink()
        os.mkfifo(sticker_png)
        st, _, _ = self.request("GET", f"/api/projects/{enc}/assets/sticker/with_text/001")
        self.assertEqual(st, 403)
        sticker_png.unlink()
        sticker_png.write_bytes(original_sticker)

        # append 与 versions/create 同样拒绝外部 YAML 路径
        st, _, _ = self.request("POST", f"/api/projects/{enc}/append", {"pack": str(secret_yaml.resolve())})
        self.assertEqual(st, 400)
        st, _, _ = self.request("POST", f"/api/projects/{enc}/versions/create", {"style": str(secret_yaml.resolve())})
        self.assertEqual(st, 400)

        # Web 端单张补画、新增自定义表情、保存快照与派生/切换版本
        st, _, _ = self.request("POST", f"/api/projects/{enc}/retry", {"ids": ["002"], "reason": "加强眼神"})
        self.assertEqual(st, 202)
        self.server.wait_tasks()
        st, _, _ = self.request("POST", f"/api/projects/{enc}/create", {"description": "比心", "text": "爱你"})
        self.assertEqual(st, 202)
        self.server.wait_tasks()

        st, _, _ = self.request("POST", f"/api/projects/{enc}/versions/save", {"note": "网页首版", "overwrite": True})
        self.assertEqual(st, 200)
        st, _, _ = self.request("POST", f"/api/projects/{enc}/versions/create", {
            "style": "pixel", "count": 1, "auto_approve_master": True, "note": "像素二版",
        })
        self.assertEqual(st, 202)
        self.server.wait_tasks()

        st, _, raw = self.request("GET", f"/api/projects/{enc}")
        self.assertEqual(json.loads(raw)["summary"]["version"], "v2")
        st, _, raw = self.request("POST", f"/api/projects/{enc}/versions/checkout", {"tag": "v1"})
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(raw)["summary"]["version"], "v1")
        self.assertEqual(json.loads(raw)["summary"]["total"], 3)

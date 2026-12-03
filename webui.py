"""本地网页端：把 Tk 界面上的状态和操作镜像到浏览器。

桌面进程里起一个 threading HTTP 服务，所有读写都转交给 Tk 主线程执行，
因此网页端和桌面端永远看到同一份状态，不会出现两套并发逻辑。
"""
import json
import os
import secrets
import socket
import subprocess
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse


def lan_address():
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            probe.connect(("8.8.8.8", 80))
            address = probe.getsockname()[0]
        finally:
            probe.close()
        if address and not address.startswith("127."):
            return address
    except OSError:
        pass
    try:
        addresses = socket.gethostbyname_ex(socket.gethostname())[2]
    except OSError:
        addresses = []
    for address in addresses:
        if address.startswith(("192.", "10.", "172.")):
            return address
    return "127.0.0.1"


def tailscale_ip():
    exe = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Tailscale" / "tailscale.exe"
    if not exe.is_file():
        return None
    try:
        output = subprocess.run([str(exe), "ip", "-4"], capture_output=True, text=True, timeout=10,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        return None
    if output.returncode != 0:
        return None
    address = output.stdout.strip().splitlines()[0] if output.stdout.strip() else ""
    return address if address.startswith("100.") else None


def load_token(directory):
    path = Path(directory) / "web-token.txt"
    if path.is_file():
        token = path.read_text(encoding="utf-8").strip()
        if token:
            return token
    token = secrets.token_urlsafe(12)
    path.write_text(token, encoding="utf-8")
    return token


class RelayServer:
    def __init__(self, app, directory, host="0.0.0.0", port=8799):
        self.app = app
        self.token = load_token(directory)
        self.bound = ""
        handler = type("RelayHandler", (RelayHandler,), {"server_ref": self})
        self.httpd = ThreadingHTTPServer((host, port), handler)
        self.httpd.daemon_threads = True
        self.host, self.port = self.httpd.server_address[:2]
        self.url = f"http://{lan_address()}:{self.port}/?k={self.token}"
        self.local_url = f"http://127.0.0.1:{self.port}/?k={self.token}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, name="relay-web", daemon=True)
        self.thread.start()

    def close(self):
        try:
            self.httpd.shutdown()
        finally:
            self.httpd.server_close()


class RelayHandler(BaseHTTPRequestHandler):
    server_ref = None

    def log_message(self, fmt, *args):
        pass

    def authorised(self, query):
        keys = [query.get("k", [""])[0], self.headers.get("X-Relay-Key", "")]
        cookie = self.headers.get("Cookie", "")
        for part in cookie.split(";"):
            if part.strip().startswith("relay_key="):
                keys.append(part.strip().split("=", 1)[1])
        return any(key and secrets.compare_digest(key, self.server_ref.token) for key in keys)

    def send(self, status, body, content_type="application/json; charset=utf-8", extra=None):
        if body is None:
            # 有的命令本来就是“做完就完”，没有返回值。别拿 None 去算长度，
            # 那会把连接直接掐断，前端只看到一句“卡住了”。
            body = {"ok": True}
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        if not self.authorised(query):
            return self.send(403, {"error": "需要网页端访问密钥，请用中转工具显示的地址打开。"})
        if parsed.path == "/":
            page = Path(__file__).with_name("web") / "index.html"
            body = page.read_text(encoding="utf-8")
            return self.send(200, body, "text/html; charset=utf-8",
                             {"Set-Cookie": f"relay_key={self.server_ref.token}; Path=/; SameSite=Lax"})
        if parsed.path in {"/app.js", "/app.css"}:
            asset = Path(__file__).with_name("web") / parsed.path.lstrip("/")
            if not asset.is_file():
                return self.send(404, {"error": "没有这个资源"})
            kind = "text/javascript; charset=utf-8" if asset.suffix == ".js" else "text/css; charset=utf-8"
            return self.send(200, asset.read_text(encoding="utf-8"), kind)
        if parsed.path == "/state":
            quick = getattr(self.server_ref.app, "quick_state", None)
            if quick is not None:
                return self.send(200, quick())
            return self.answer({"cmd": "state", "payload": {}})
        if parsed.path.startswith("/file/"):
            parts = parsed.path.split("/", 3)
            if len(parts) != 4:
                return self.send(404, {"error": "附件地址不完整"})
            sha, name = parts[2], unquote(parts[3])
            try:
                path = self.server_ref.app.web_file(sha, name)
            except ValueError as error:
                return self.send(404, {"error": str(error)})
            if not path.is_file():
                return self.send(404, {"error": "附件已不在缓存中"})
            data = path.read_bytes()
            return self.send(200, data, mime(name))
        return self.send(404, {"error": "没有这个页面"})

    def do_POST(self):
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        if not self.authorised(query):
            return self.send(403, {"error": "需要网页端访问密钥。"})
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length > 80 * 1024 * 1024:
            return self.send(413, {"error": "请求过大"})
        raw = self.rfile.read(length) if length else b""
        try:
            payload = json.loads(raw or b"{}")
        except ValueError:
            return self.send(400, {"error": "请求不是合法 JSON"})
        if parsed.path == "/upload":
            return self.answer({"cmd": "upload", "payload": payload})
        if parsed.path != "/act":
            return self.send(404, {"error": "没有这个接口"})
        if not isinstance(payload, dict) or "cmd" not in payload:
            return self.send(400, {"error": "缺少 cmd"})
        return self.answer({"cmd": str(payload["cmd"]), "payload": payload.get("payload") or {}})

    def answer(self, request):
        try:
            result = self.server_ref.app.command(request["cmd"], request["payload"])
        except Exception as error:
            traceback.print_exc()
            return self.send(500, {"ok": False, "error": str(error) or error.__class__.__name__})
        return self.send(200, result)


def mime(name):
    suffix = Path(name).suffix.lower()
    return {
        ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp",
        ".gif": "image/gif", ".bmp": "image/bmp", ".svg": "image/svg+xml",
        ".txt": "text/plain; charset=utf-8", ".md": "text/markdown; charset=utf-8",
        ".json": "application/json; charset=utf-8", ".pdf": "application/pdf",
        ".mp4": "video/mp4", ".webm": "video/webm", ".mov": "video/quicktime",
        ".zip": "application/zip",
    }.get(suffix, "application/octet-stream")

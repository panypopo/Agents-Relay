import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from doubao_cli import NO_WINDOW, claim, stop
from relay import MAX_FILES, checked_text, uid, valid_link


SCRIPTS = Path(__file__).resolve().parent
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".tiff", ".tif", ".bmp"}


class ChatGPTWeb:
    def __init__(self, relay):
        self.relay = relay
        self.profile = relay.directory / "chatgpt-chrome"
        self.owner = relay.directory / "chatgpt-browser"
        self.process = None
        self.task_id = None
        self.lock = None
        self.setup = False
        self.lingering = False

    def command(self):
        node = shutil.which("node")
        if not node or not (SCRIPTS / "node_modules/playwright-core/package.json").is_file():
            raise OSError("找不到 Node.js 或 Playwright，请使用完整发布包或运行 npm ci")
        return [node, str(SCRIPTS / "chatgpt_web.cjs")]

    def acquire(self):
        try:
            return claim(self.owner)
        except OSError as error:
            raise ValueError(
                "专用 ChatGPT 浏览器正在使用，请先完成当前投递、读取，或关闭填充/登录窗口") from error

    def launch(self, argv, request, task_id):
        payload = json.dumps(dict(request, profile=str(self.profile)), ensure_ascii=False).encode("utf-8")
        with tempfile.TemporaryFile() as stream:
            stream.write(payload)
            stream.seek(0)
            self.process = subprocess.Popen(argv, cwd=SCRIPTS, stdin=stream,
                                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                            creationflags=NO_WINDOW)
        self.task_id = task_id

    def release(self):
        if self.lock is not None:
            self.lock.close()
        self.lock = self.process = self.task_id = None
        self.setup = self.lingering = False

    def poll_setup(self):
        if self.setup and self.process is not None and self.process.poll() is not None:
            status = self.process.returncode
            self.release()
            return status
        return None

    def poll_idle(self):
        if self.lock is not None and self.process is not None and not self.setup and self.task_id is None:
            if self.process.poll() is not None:
                self.release()

    def shutdown(self):
        if self.process is not None and not self.setup and self.process.poll() is None:
            stop(self.process)
        if self.lock is not None:
            self.release()

    def open(self, url=""):
        self.poll_setup()
        chrome = None
        for location in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
            if os.environ.get(location):
                candidate = Path(os.environ[location]) / "Google/Chrome/Application/chrome.exe"
                if candidate.is_file():
                    chrome = candidate
                    break
        if chrome is None:
            raise OSError("未找到 Google Chrome，无法打开专用浏览器")
        self.lock = self.acquire()
        try:
            self.process = subprocess.Popen(
                [str(chrome), f"--user-data-dir={self.profile}", "--new-window",
                 url if valid_link(url) else "https://chatgpt.com/"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=NO_WINDOW,
            )
            self.task_id = None
            self.setup = True
        except OSError:
            self.release()
            raise

    def read(self, config, expect_role=None):
        argv = self.command()
        url = config["chatgpt"]
        if not valid_link(url):
            raise ValueError("请先绑定有效的 ChatGPT 私有会话地址")
        self.lock = self.acquire()
        try:
            folder = self.relay.directory / "web-reads" / uid()
            folder.mkdir(parents=True, exist_ok=True)
            result = folder / "result.json"
            payload = json.dumps(dict(mode="read", url=url, output=str(folder), result=str(result),
                                      profile=str(self.profile)), ensure_ascii=False).encode("utf-8")
            try:
                subprocess.run(argv, cwd=SCRIPTS, input=payload, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, creationflags=NO_WINDOW, timeout=240, check=False)
            except subprocess.TimeoutExpired as error:
                raise ValueError("读取 ChatGPT 最新消息超时，请检查专用浏览器窗口和网络") from error
            output = None
            try:
                output = json.loads(result.read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError):
                pass
            if not isinstance(output, dict) or output.get("status") != "read":
                reason = output.get("reason") if isinstance(output, dict) else ""
                raise ValueError(reason or "ChatGPT 网页没有返回可读取的结果，请检查专用浏览器登录状态")
            if expect_role and str(output.get("role") or "") != expect_role:
                raise ValueError("最新一条还不是 ChatGPT 的回复。请确认本轮回复已生成后再读取")
            text = checked_text(str(output.get("text") or ""))
            warnings = [item for item in output.get("warnings") or [] if isinstance(item, str)]
            names = output.get("images") if isinstance(output.get("images"), list) else []
            files, known = [], set()
            for number, name in enumerate(names, 1):
                if len(files) >= MAX_FILES:
                    warnings.append(f"图片超过 {MAX_FILES} 件，其余图片请手动补加。")
                    break
                if (not isinstance(name, str) or Path(name).name != name
                        or Path(name).suffix.lower() not in IMAGE_SUFFIXES):
                    warnings.append(f"图片 {number} · 文件名不受支持，请在 ChatGPT 中另存后补加。")
                    continue
                try:
                    item = self.relay.cache_file(folder / name, [folder])
                except (OSError, ValueError) as error:
                    warnings.append(f"图片 {number} · {error}")
                    continue
                item["original"] = "ChatGPT 回复中的图片"
                if item["sha256"] not in known:
                    known.add(item["sha256"])
                    files.append(item)
            if not text.strip() and not files:
                raise ValueError("ChatGPT 最新回复没有可导入的正文和图片，请在中转页手动粘贴")
            if not text.strip():
                text = "（ChatGPT 最新回复只有图片，已作为附件附上，请核对。）"
            return text, {"files": files, "warnings": warnings}
        finally:
            self.release()

    def send(self, task, force=False):
        return self.web_task(task, compose=False, force=force)

    def fill(self, task):
        return self.web_task(task, compose=True)

    def web_task(self, task, compose, force=False):
        self.poll_setup()
        argv = self.command()
        url = task["config"]["chatgpt"]
        if not valid_link(url):
            raise ValueError("请先绑定有效的 ChatGPT 私有会话地址")
        draft = task["draft"]
        files = []
        for item in draft["files"]:
            if Path(item["name"]).suffix.lower() in IMAGE_SUFFIXES and item["size"] > 20 * 1024 * 1024:
                raise ValueError(f"图片超过 ChatGPT 的 20 MiB 单文件上限：{item['name']}")
            files.append(str(self.relay.file_path(item)))
        self.lock = self.acquire()
        queued = None
        try:
            queued = self.relay.fill_ready(task) if compose else self.relay.copy_ready(task, web=True, force=force)
            if queued["state"] != "web_running":
                self.release()
                return queued
            logs = self.relay.web_logs(queued)
            logs.mkdir(parents=True, exist_ok=True)
            result = logs / "result.json"
            if result.is_file():
                self.release()
                return self.relay.web_result(queued, "clean", "发现此前的网页草稿记录，请在 ChatGPT 中核对")
            self.launch(argv, {"mode": "compose" if compose else "send", "url": url, "text": draft["text"],
                               "files": files, "result": str(result)}, queued["id"])
            return queued
        except (OSError, ValueError) as error:
            self.release()
            if queued is not None and queued["state"] == "web_running":
                return self.relay.web_result(queued, "clean", f"浏览器尚未启动：{error}")
            raise

    def poll(self, task):
        if task["state"] != "web_running":
            return task
        if self.task_id == task["id"]:
            if self.process.poll() is None:
                output = self.read_result(task)
                if output and output["status"] == "filled":
                    updated = self.result(task, output)
                    self.task_id = None
                    self.lingering = True
                    return updated
                if output and output["status"] != "sent" and output.get("keep_open") is True:
                    updated = self.result(task, output)
                    self.task_id = None
                    return updated
                if reason := self.relay.timeout(task):
                    return self.cancel(task, reason)
                return task
            try:
                return self.result(task)
            finally:
                self.release()
        result = self.relay.web_logs(task) / "result.json"
        return self.result(task) if result.is_file() else task

    def read_result(self, task):
        try:
            output = json.loads((self.relay.web_logs(task) / "result.json").read_text(encoding="utf-8"))
            if output["status"] not in {"sent", "filled", "clean", "uncertain"} or not isinstance(output["reason"], str):
                raise ValueError("Invalid result")
        except (OSError, ValueError, KeyError, TypeError):
            return None
        return output

    def result(self, task, output=None):
        current = self.relay.get_task(task["id"])
        if current["revision"] != task["revision"]:
            return current
        output = output or self.read_result(task)
        if output is None:
            return self.relay.web_result(task, "uncertain", "没有可靠的网页回执，请在 ChatGPT 核对正文与附件")
        return self.relay.web_result(task, output["status"], output["reason"])

    def cancel(self, task, reason):
        if self.task_id == task["id"]:
            result = self.relay.web_logs(task) / "result.json"
            stop(self.process)
            try:
                return self.result(task) if result.is_file() else self.relay.web_result(task, "uncertain", reason)
            finally:
                self.release()
        with self.acquire():
            if (self.relay.web_logs(task) / "result.json").is_file():
                return self.result(task)
            return self.relay.web_result(task, "uncertain", reason)

    def close_setup(self):
        if self.setup and self.process is not None:
            self.release()

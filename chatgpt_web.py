import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from adapters import PlannerAdapter
from doubao_cli import NO_WINDOW, claim, stop
from relay import MAX_FILES, checked_text, uid, valid_link


SCRIPTS = Path(__file__).resolve().parent
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".tiff", ".tif", ".bmp"}


class ChatGPTWeb(PlannerAdapter):
    kind = "chatgpt"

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
        # 以前 console 直接丢进 DEVNULL，浏览器一崩就只剩一句“page closed”，查不出原因。
        # 每次投递写一份 agent.log，出事直接看这里。
        log_path = Path(request.get("result") or (self.relay.directory / "web.log")).with_name("agent.log")
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            stream = open(log_path, "wb", buffering=0)
        except OSError:
            stream = subprocess.DEVNULL
        try:
            with tempfile.TemporaryFile() as stdin:
                stdin.write(payload)
                stdin.seek(0)
                self.process = subprocess.Popen(argv, cwd=SCRIPTS, stdin=stdin,
                                                stdout=stream, stderr=subprocess.STDOUT,
                                                creationflags=NO_WINDOW)
        finally:
            if stream is not subprocess.DEVNULL:
                stream.close()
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
        # 没在跑的投递不能攥着锁：否则下一条投递永远报“专用浏览器正在使用”，
        # 自动重试还会无限循环。进程没了、也没挂任务，就把锁放掉。
        if self.lock is not None and not self.setup and self.task_id is not None:
            # 挂着的那条任务已经不是“正在投网页”了（被停、被接管、被丢弃）：
            # 锁还攥着的话，后面每一条投递都会撞“正在使用”，只能重启程序。
            try:
                task = self.relay.get_task(self.task_id)
            except (KeyError, ValueError, OSError):
                task = None
            if not task or task.get("state") != "web_running":
                if self.process is not None and self.process.poll() is None:
                    stop(self.process)
                self.release()
                return
        if self.lock is not None and not self.setup and self.task_id is None:
            if self.process is None or self.process.poll() is not None:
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

    def web_setup(self, mode, prompt, workdir, url="", files=None):
        self.poll_setup()
        argv = self.command()
        folder = Path(workdir) / f"run-{time.time_ns()}"
        folder.mkdir(parents=True, exist_ok=True)
        result, meta = folder / "result.json", folder / "conversation.json"
        self.lock = self.acquire()
        try:
            payload = json.dumps({
                "mode": mode, "url": url, "text": prompt, "files": files or [],
                "output": str(folder), "result": str(result), "meta": str(meta),
                "profile": str(self.profile),
            }, ensure_ascii=False).encode("utf-8")
            try:
                subprocess.run(argv, cwd=SCRIPTS, input=payload, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, creationflags=NO_WINDOW, timeout=900, check=False)
            except subprocess.TimeoutExpired as error:
                raise ValueError(f"{mode} 等待 ChatGPT 回复超时，请查看专用浏览器") from error
            output = None
            try:
                output = json.loads(result.read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError):
                pass
            if not isinstance(output, dict):
                raise ValueError("ChatGPT 网页没有返回立项结果，请检查专用浏览器登录状态")
            url_value = str(output.get("url") or url or "")
            url_value = url_value.split("#", 1)[0].split("?", 1)[0]
            if not valid_link(url_value):
                try:
                    url_value = str(json.loads(meta.read_text(encoding="utf-8")).get("url") or "")
                    url_value = url_value.split("#", 1)[0].split("?", 1)[0]
                except (OSError, ValueError, TypeError):
                    pass
            if mode == "bootstrap" and not valid_link(url_value):
                raise ValueError(output.get("reason") or "ChatGPT 新建对话后没有拿到 /c/<uuid> 地址")
            if output.get("status") not in {"bootstrapped", "bootstrapped_no_reply", "ask"}:
                raise ValueError(output.get("reason") or "ChatGPT 立项调用未完成")
            text = checked_text(str(output.get("text") or ""))
            if mode == "ask" and not text.strip():
                raise ValueError("ChatGPT 没有返回设计正文")
            return {"url": url_value, "text": text, "status": output["status"],
                    "message_id": str(output.get("message_id") or ""),
                    "warnings": [item for item in output.get("warnings") or [] if isinstance(item, str)]}
        finally:
            self.release()

    def bootstrap(self, prompt, workdir, files=None):
        return self.web_setup("bootstrap", prompt, workdir, files=files)

    def ask(self, url, prompt, workdir, files=None):
        return self.web_setup("ask", prompt, workdir, url=url, files=files)

    def probe(self, config, text):
        """这条草稿到底发出去了没有：回会话里找有没有同一条用户消息，别让用户去翻网页。"""
        argv = self.command()
        url = config["chatgpt"]
        if not valid_link(url):
            raise ValueError("请先绑定有效的 ChatGPT 私有会话地址")
        needle = " ".join((text or "").split())[:60]
        if not needle:
            raise ValueError("草稿是空的，无法核对是否已发送")
        self.lock = self.acquire()
        try:
            folder = self.relay.directory / "web-reads" / uid()
            folder.mkdir(parents=True, exist_ok=True)
            result = folder / "result.json"
            payload = json.dumps(dict(mode="probe", url=url, needle=needle, result=str(result),
                                      profile=str(self.profile)), ensure_ascii=False).encode("utf-8")
            try:
                subprocess.run(argv, cwd=SCRIPTS, input=payload, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, creationflags=NO_WINDOW, timeout=240, check=False)
            except subprocess.TimeoutExpired as error:
                raise ValueError("核对会话是否已发出时超时，请检查专用浏览器窗口和网络") from error
            try:
                output = json.loads(result.read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError):
                output = None
            if not isinstance(output, dict) or output.get("status") != "probe":
                reason = output.get("reason") if isinstance(output, dict) else ""
                raise ValueError(reason or "没能打开会话核对发送结果")
            return bool(output.get("found"))
        finally:
            self.release()

    @property
    def verify_file(self):
        return self.relay.directory / "web-verify.json"

    def verify_open(self):
        """验证窗口是不是还占着这份 profile。占着的时候绝不能再开第二个浏览器。

        句柄本身也可能过期：窗口被关掉、进程崩了、cookie 已落盘。过期了必须自己作废，
        否则用户会被一个已经不存在的窗口永久挡在门外（又是“没有入口”）。
        """
        try:
            info = json.loads(self.verify_file.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return None
        if not isinstance(info, dict):
            return None
        folder = Path(info.get("folder") or "")
        pid = info.get("pid")
        fresh = 60
        beat = None
        for name in ("usable.json",):
            try:
                beat = (folder / name).stat().st_mtime
            except OSError:
                beat = None
        stale = False
        if isinstance(pid, int) and not self._alive(pid):
            stale = True
        elif beat is not None and time.time() - beat > 20:
            stale = True
        elif beat is None and time.time() - float(info.get("at") or 0) > fresh:
            stale = True
        elif (folder / "result.json").is_file():
            stale = True
        if stale:
            try:
                self.verify_file.unlink()
            except OSError:
                pass
            return None
        return info

    def open_window(self, config, wait=25):
        """把绑定会话直接摆到人面前：人机验证只能人点一下，点完由这个窗口自己关、自己交还 profile。"""
        argv = self.command()
        url = config["chatgpt"]
        if not valid_link(url):
            raise ValueError("请先绑定有效的 ChatGPT 私有会话地址")
        if self.verify_open():
            raise ValueError("验证窗口已经开着，先在那个窗口过验证，点「验证完成并重发」即可")
        self.lock = self.acquire()
        try:
            folder = self.relay.directory / "web-reads" / uid()
            folder.mkdir(parents=True, exist_ok=True)
            result = folder / "result.json"
            payload = json.dumps(dict(mode="open", url=url, result=str(result),
                                      profile=str(self.profile)), ensure_ascii=False).encode("utf-8")
            process = subprocess.Popen(argv, cwd=SCRIPTS, stdin=subprocess.PIPE,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                       creationflags=NO_WINDOW)
            process.stdin.write(payload)
            process.stdin.close()
            deadline = time.time() + wait
            while time.time() < deadline:
                if (folder / "usable.json").is_file() or result.is_file():
                    break
                if process.poll() is not None:
                    break
                time.sleep(0.5)
            self.verify_file.write_text(json.dumps({"folder": str(folder), "pid": process.pid,
                                                    "at": time.time()}, ensure_ascii=False),
                                        encoding="utf-8")
            return True
        finally:
            self.release()

    def verify_state(self):
        info = self.verify_open()
        if not info:
            return {}
        folder = Path(info.get("folder") or "")
        state = {}
        try:
            state = json.loads((folder / "usable.json").read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            pass
        done = (folder / "result.json").is_file()
        return {"open": True, "usable": bool(state.get("usable")), "closed": done,
                "at": state.get("at") or info.get("at")}

    def finish_verify(self, wait=40):
        """人点完了：让窗口自己关、把 cookie 落盘、交还 profile，之后投递才不会再弹验证。"""
        info = self.verify_open()
        if not info:
            return {"closed": True}
        folder = Path(info.get("folder") or "")
        try:
            (folder / "close.now").write_text("1", encoding="utf-8")
        except OSError:
            pass
        deadline = time.time() + wait
        while time.time() < deadline:
            if (folder / "result.json").is_file():
                break
            # 窗口进程自己退出了也算关掉，别把用户卡在“正在关闭”。
            if not any(p for p in [info.get("pid")] if p and self._alive(int(p))):
                break
            time.sleep(0.5)
        try:
            self.verify_file.unlink()
        except OSError:
            pass
        return self.verify_state() or {"closed": True}

    @staticmethod
    def _alive(pid):
        """Windows 上 os.kill(pid, 0) 对活进程也会报 WinError 87，必须走 OpenProcess，
        否则所有窗口都会被判成“已关闭”，按钮永远不出现。"""
        if not pid:
            return False
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            handle = kernel32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
            if not handle:
                return False
            try:
                code = wintypes.DWORD()
                if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return False
                return code.value == 259  # STILL_ACTIVE
            finally:
                kernel32.CloseHandle(handle)
        try:
            os.kill(pid, 0)
        except OSError:
            return False
        return True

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
            raw_id = str(output.get("message_id") or "")
            message_id = raw_id if re.fullmatch(r"[A-Za-z0-9_-]{1,128}", raw_id) else ""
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
            return text, {"files": files, "warnings": warnings, "message_id": message_id}
        finally:
            self.release()

    def send(self, task, force=False):
        return self.web_task(task, compose=False, force=force)

    def fill(self, task):
        return self.web_task(task, compose=True)

    def sweep(self):
        """清掉占着专用 profile 的僵尸 Chrome。

        上一次投递崩掉时窗口会留在后台，Playwright 再起就会报
        “Target page, context or browser has been closed”，
        用户看到的就是一条“需要人工”。只要当前没有在飞的投递，就先把残留收掉。
        """
        if self.task_id is not None or (self.process is not None and self.process.poll() is None):
            return
        if os.name != "nt":
            return
        script = ("Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | "
                  f"Where-Object {{ $_.CommandLine -like '*{self.profile}*' }} | "
                  "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }; "
                  # 上次被打断的 node 脚本也会一直攥着 profile，一起收掉。
                  "Get-CimInstance Win32_Process -Filter \"Name='node.exe'\" | "
                  "Where-Object { $_.CommandLine -like '*chatgpt_web.cjs*' } | "
                  "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }")
        try:
            subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           creationflags=NO_WINDOW, timeout=25, check=False)
        except (OSError, subprocess.SubprocessError):
            pass

    def web_task(self, task, compose, force=False):
        self.poll_setup()
        if self.verify_open():
            # 同一份 profile 同时开两个浏览器 = 两边抢 cookie，验证会无限重弹。
            raise ValueError("验证窗口还开着：先在窗口里过验证，再点「验证完成并重发」")
        self.sweep()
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
        # 停掉就等于“这次投递结果不明”：别再去读 result.json 当成 sent，
        # 那会把任务推进到下一状态，用户点了停止却还在往前跑。
        if self.task_id == task["id"]:
            stop(self.process)
            try:
                return self.relay.web_result(task, "uncertain", reason)
            finally:
                self.release()
        with self.acquire():
            return self.relay.web_result(task, "uncertain", reason)

    def busy(self):
        return bool(self.task_id or self.lingering or
                    (self.process is not None and not self.setup))

    def close_setup(self):
        if self.setup and self.process is not None:
            self.release()

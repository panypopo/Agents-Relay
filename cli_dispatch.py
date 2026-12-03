import json
import os
import subprocess
import time
from pathlib import Path

import antigravity_cli
import doubao_cli
import opencode_cli
from adapters import ExecutorAdapter


STILL_ACTIVE = 259


def pid_alive(pid):
    """落盘 pid 还活着吗。Windows 上 os.kill(pid, 0) 对活进程会抛 WinError 87，只能走 kernel32。"""
    if not pid:
        return False
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        handle = kernel32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return False
        try:
            code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    except (OSError, AttributeError, TypeError, ValueError):
        return False


def cpu_seconds(pid):
    """进程自己烧掉的 CPU 秒数。拿不到就返回 None。

    agy 这类 CLI 只在跑完时吐一行 JSON，stdout 整轮都是空的，
    光看日志时间戳会把正在干活的进程当成卡死，所以还要看它吃不吃 CPU。
    """
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
        handle = kernel32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return None
        try:
            creation, exit_code, kernel, user = (wintypes.FILETIME() for _ in range(4))
            if not kernel32.GetProcessTimes(handle, creation, exit_code, kernel, user):
                return None
            ticks = sum((stamp.dwHighDateTime << 32) | stamp.dwLowDateTime for stamp in (kernel, user))
            return ticks / 10_000_000
        finally:
            kernel32.CloseHandle(handle)
    except (OSError, AttributeError, TypeError, ValueError):
        return None


class LocalCliDispatch(ExecutorAdapter):
    """本地 CLI 执行端的共同骨架。

    轮次、回执、日志锁、进程丢失后的补收都在这里；厂商差异只落在
    `driver`（命令、暂存、启动、终态解析、会话导出）和 `label` 上。
    """

    kind = "base"
    label = "CLI"
    driver = None

    def __init__(self, relay):
        self.relay = relay
        self.processes = {}
        self.claims = {}
        self.cpu_seen = {}
        self.recover_at = {}

    # —— 厂商差异 ——
    def launch(self, argv, project, binding, payload, logs):
        raise NotImplementedError(f"{self.kind} 尚未实现 launch")

    def parse(self, logs, code, binding):
        """拿着回执和日志要一个可确认的终态；不认识就抛错，别猜。"""
        return self.driver.terminal(logs / "stdout.jsonl", code, (binding or {}).get("session") or "")

    # —— 共同流程 ——
    def dispatch(self, task):
        argv = self.driver.command()
        queued = self.relay.copy_ready(task, cli=True)
        if queued["state"] != "cli_running":
            return queued
        binding, draft = queued["config"]["cli"], queued["draft"]
        logs = self.relay.cli_logs(queued)
        claim = None
        try:
            claim = self.driver.claim(logs)
            current = self.relay.get_task(queued["id"])
            if current["revision"] != queued["revision"]:
                claim.close()
                return current
            # 重试会复用同一个草稿号和日志目录：先把上一轮的日志挪走，
            # 否则启动时 "xb" 撞旧文件、暂存目录 mkdir 撞已存在，重试永远起不来。
            stamp = f"retry-{time.time_ns()}"
            if not self.rotate_logs(logs, stamp):
                claim.close()
                return self.relay.cli_problem(
                    queued, f"上一轮的日志还占着句柄，{self.label} 这轮没能启动，请到这轮日志目录核对后再开始")
            try:
                (logs / "pid.txt").unlink()
            except OSError:
                pass
            project, _, payload = self.driver.stage(binding["project"], draft["id"], draft["files"],
                                                   self.relay.file_path, draft["text"])
            started = time.time()
            process = self.remember(self.launch(argv, project, binding, payload, logs), logs)
            queued = self.bind_started(queued, started, logs)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            if claim is not None:
                claim.close()
            return self.relay.cli_problem(queued, f"{self.label} CLI 启动未确认：{error}")
        self.processes[queued["id"]] = process
        self.claims[queued["id"]] = claim
        return queued

    def bind_started(self, task, started, logs, timeout=2.5):
        """启动那一秒就把会话认下来：回执会丢，会话 ID 不能丢。"""
        if (task["config"]["cli"].get("session") or ""):
            return task
        detect = getattr(self.driver, "started_session", None)
        if detect is None:
            return task
        log = logs / self.log_name if getattr(self, "log_name", "") else None
        try:
            session = detect(started, log, timeout)
        except (OSError, ValueError):
            return task
        if not session:
            return task
        try:
            return self.relay.cli_bind(task, session)
        except ValueError:
            # 认到了但库里刚被别处改过：这一轮照跑，补收时还能从回执补绑。
            return task

    def cancel(self, task, reason):
        process = self.processes.get(task["id"])
        if process is None:
            # 程序重启过、句柄丢了，进程可能还挂着：按落盘 pid 收掉，别让按钮变成摆设。
            if not self.kill_orphan(self.relay.cli_logs(task)):
                raise ValueError(f"当前程序既没持有该进程，也找不到落盘的 pid，请到{self.label}核对")
            claim = self.claims.pop(task["id"], None)
            if claim is not None:
                claim.close()
            return self.relay.cli_problem(task, reason + "。请核对远端状态")
        self.driver.stop(process)
        del self.processes[task["id"]]
        with self.claims.pop(task["id"]):
            return self.relay.cli_problem(task, reason + "。请核对远端状态")

    def remember(self, process, logs):
        """把 pid 落盘：程序重启后句柄没了，也得能找回这个进程去收尾。"""
        try:
            (logs / "pid.txt").write_text(str(process.pid), encoding="utf-8")
        except OSError:
            pass
        return process

    def orphan_pid(self, logs):
        try:
            return int((logs / "pid.txt").read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return 0

    def kill_orphan(self, logs):
        """按落盘 pid 杀进程树。返回 True 表示确实收掉了一个残留进程。"""
        pid = self.orphan_pid(logs)
        if not pid:
            return False
        taskkill = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/taskkill.exe"
        try:
            run = subprocess.run([str(taskkill), "/PID", str(pid), "/T", "/F"],
                                 stdin=subprocess.DEVNULL, capture_output=True, timeout=20, check=False,
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.SubprocessError):
            return False
        if run.returncode:
            return False
        try:
            (logs / "pid.txt").unlink()
        except OSError:
            pass
        return True

    def rotate_logs(self, logs, stamp, tries=12):
        """把上一轮的日志挪走。残留进程可能还占着句柄，所以要重试几次再认输。"""
        for name in ("stdout.jsonl", "stderr.log", "exit.json", "agy.log"):
            old = logs / name
            if not old.exists():
                continue
            target = logs / f"{name}.before-supplement-{stamp}"
            for _ in range(tries):
                try:
                    old.replace(target)
                    break
                except OSError:
                    time.sleep(0.5)
            else:
                return False
        return True

    def supplement(self, task, text):
        """带补充信息在同一会话里续跑当前轮。"""
        if task["state"] not in {"cli_running", "cli_unknown"}:
            raise ValueError(f"只有正在运行或待核对的{self.label} CLI 任务可以补充信息")
        text = (text or "").strip()
        if not text:
            raise ValueError("补充信息不能为空")
        if len(text) > 10000:
            raise ValueError("补充信息最多 10000 字")
        binding, draft = task["config"]["cli"], task["draft"]
        logs = self.relay.cli_logs(task)
        argv = self.driver.command()
        stamp = str(time.time_ns())
        process = self.processes.get(task["id"])
        if process is not None:
            self.driver.stop(process)
            del self.processes[task["id"]]
        claim = self.claims.pop(task["id"], None)
        if claim is not None:
            claim.close()
        prompt = (
            f"用户在第 {task['round']} 轮执行期间补充了以下信息，请把它纳入当前任务并继续完成；"
            "不要重做已经完成的工作，若补充与当前进度冲突，以补充信息为准。\n\n"
            f"{text}\n\n"
            "继续完成本轮剩余的施工、取证和交付。"
        )
        payload = prompt.encode("utf-8")
        if (len(payload) > getattr(self.driver, "MAX_INPUT_BYTES", 1024 * 1024)
                or len(prompt) > getattr(self.driver, "MAX_INPUT_CHARS", 262_144)):
            raise ValueError(f"补充信息加上续跑说明超过{self.label} CLI 输入上限")
        if not self.rotate_logs(logs, stamp):
            return self.relay.cli_problem(
                task, f"补充续跑没能启动：上一轮日志仍被其他进程占用。请先点「停止本地任务」清理残留的{self.label}进程，再补充一次。")
        try:
            claim = self.driver.claim(logs)
        except OSError:
            return self.relay.cli_problem(
                task, "补充续跑没能启动：本轮日志锁被其他程序占着。请先点「停止本地任务」清理残留进程后再补充。")
        try:
            resumed = self.relay.cli_resume(task)
        except ValueError as error:
            claim.close()
            raise ValueError(str(error)) from error
        try:
            process = self.remember(self.launch(argv, binding["project"], binding, payload, logs), logs)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            claim.close()
            return self.relay.cli_problem(resumed, f"补充后续跑未启动：{error}")
        self.processes[task["id"]] = process
        self.claims[task["id"]] = claim
        return resumed

    def takeover(self, task):
        try:
            claim = self.driver.claim(self.relay.cli_logs(task))
        except OSError as error:
            raise ValueError("另一个中转工具实例仍持有该 CLI 任务，请在原实例中处理") from error
        with claim:
            return self.relay.cli_takeover(task)

    def bootstrap(self, prompt, project, workdir, session=""):
        """立项专用：同步开新会话或续写，返回 session 与最终正文。"""
        argv = self.driver.command()
        logs = Path(workdir) / f"cli-{time.time_ns()}"
        logs.mkdir(parents=True, exist_ok=True)
        claim = self.driver.claim(logs)
        try:
            payload = prompt.encode("utf-8")
            if (len(payload) > getattr(self.driver, "MAX_INPUT_BYTES", 1024 * 1024)
                    or len(prompt) > getattr(self.driver, "MAX_INPUT_CHARS", 262_144)):
                raise ValueError(f"立项提示词超过{self.label} CLI 输入上限")
            process = self.remember(self.launch(argv, project, {"session": session}, payload, logs), logs)
            deadline = time.monotonic() + 900
            while process.poll() is None and time.monotonic() < deadline:
                time.sleep(2)
            if process.poll() is None:
                self.driver.stop(process)
                raise ValueError(f"{self.label}立项会话超时，请到{self.label}核对后继续")
            code = process.returncode
            (logs / "exit.json").write_text(json.dumps({"exit_code": code}), encoding="utf-8")
            session_id, raw = self.driver.terminal(logs / "stdout.jsonl", code, session)
            return {"session": session_id, "text": raw}
        finally:
            claim.close()

    def poll(self, task):
        if task["state"] not in {"cli_running", "cli_unknown"}:
            return task
        log_dir = self.relay.cli_logs(task)
        if not task["config"]["cli"].get("session"):
            # 启动那一秒没认出来（机器慢、会话建得晚）就每个 tick 再试一次，只读文件，不等。
            task = self.bind_started(task, task.get("started") or 0, log_dir, timeout=0)
        receipt = log_dir / "exit.json"
        if task["state"] == "cli_unknown":
            # 已经判过“待核对”的任务，只要日志里后来冒出了合格结果，就自动补收，不再等人。
            return self.reconcile(task, log_dir, receipt)
        process = self.processes.get(task["id"])
        if process is not None:
            code = process.poll()
            if code is None:
                reason = self.relay.timeout(task)
                moving = self.alive(task, process, log_dir)
                # 进程还活着就不按“多久没吭声”判死：豆包一轮最长能跑两小时，中间可以长时间零输出。
                # 唯一的时间闸是用户自己定的单轮/总时限，而且只要它还在吃 CPU 或还在落文件就续命。
                if not reason:
                    return task
                if moving:
                    return self.relay.renew(task, 30)
                # 时限到了但进程还活着：正在干活的东西不能一刀切掉（豆包一轮两小时是常态）。
                # 先自动加 30 分钟并把选择权交回人，最多给一小时的宽限，再超就停。
                base = (task.get("round_at") or task.get("started") or time.time()) \
                    + 60 * (task["config"].get("round_minutes") or 120)
                extended = max(base, task.get("round_extension") or 0)
                if extended < base + 3600:
                    renewed = self.relay.renew(task, 30)
                    return self.relay.attention(
                        renewed, f"{self.label} 还在跑，但已到这一轮的时间上限，先自动加了 30 分钟；"
                                 f"再跑不完就点「停止本地任务」")
                return self.cancel(task, reason)
            temporary = receipt.with_suffix(".tmp")
            temporary.write_text(json.dumps({"exit_code": code}), encoding="utf-8")
            temporary.replace(receipt)
            del self.processes[task["id"]]
            with self.claims.pop(task["id"]):
                return self.complete(task, log_dir, receipt)
        if not receipt.is_file():
            return self.reconcile(task, log_dir, receipt)
        try:
            claim = self.driver.claim(log_dir)
        except OSError:
            return task
        with claim:
            return self.complete(task, log_dir, receipt)

    def working(self, log_dir, idle=600):
        """日志还在写，说明 CLI 仍在本轮里干活，别拿时限把它掐掉。"""
        log = log_dir / "stdout.jsonl"
        try:
            return time.time() - log.stat().st_mtime < idle
        except OSError:
            return False

    def output_dir(self, task, log_dir):
        """本轮交付目录。有的 CLI 不写日志，只往这里落文件。"""
        try:
            project = (task.get("config") or {}).get("cli", {}).get("project")
            draft_id = (task.get("draft") or {}).get("id")
            if project and draft_id:
                return Path(project) / ".ai-relay" / draft_id / "output"
        except (AttributeError, TypeError):
            pass
        return None

    def alive(self, task, process, log_dir):
        """进程这一拍有没有真在动：日志/交付目录在长，或者 CPU 时间在涨。

        agy 整轮只到最后才吐一行 JSON，stdout 一直是空的；
        只按日志时间戳判活，会把正在写代码的进程当卡死收掉。
        """
        marks = [log_dir / "stdout.jsonl", self.output_dir(task, log_dir)]
        now = time.time()
        for mark in marks:
            if mark is None:
                continue
            try:
                if now - mark.stat().st_mtime < 600:
                    return True
            except OSError:
                continue
        pid = getattr(process, "pid", None)
        if not pid:
            return False
        spent = cpu_seconds(pid)
        if spent is None:
            return False
        before = self.cpu_seen.get(task["id"])
        self.cpu_seen[task["id"]] = spent
        return before is not None and spent > before + 0.2

    def reconcile(self, task, log_dir, receipt):
        """进程句柄丢了、回执也没写：只按“进程还在不在”判，绝不按安静了多久判。"""
        log = log_dir / "stdout.jsonl"
        if not log.is_file():
            return task
        try:
            idle = time.time() - log.stat().st_mtime
        except OSError:
            return task
        if idle < 180:
            return task
        alive = pid_alive(self.orphan_pid(log_dir))
        try:
            claim = self.driver.claim(log_dir)
        except OSError:
            # 锁还被占着。豆包一轮能跑两小时，锁在手上就是还在跑，哪怕一个字都没吐；
            # 只有落盘 pid 已经死了，才说明这是残留进程攥着锁。
            if not alive:
                self.kill_orphan(log_dir)
                try:
                    claim = self.driver.claim(log_dir)
                except OSError:
                    return self.relay.executor_aborted(
                        task, f"{self.label} CLI 进程已结束，本轮日志锁仍被残留占用")
            else:
                return task
        with claim:
            if self.driver.has_result(log):
                temporary = receipt.with_suffix(".tmp")
                temporary.write_text(json.dumps({"exit_code": 0, "recovered": True}), encoding="utf-8")
                temporary.replace(receipt)
                return self.complete(task, log_dir, receipt, 0)
        if alive:
            # 程序重启过、锁松了，但进程还在跑：这一轮没结束，继续等。
            return task
        if task["state"] == "cli_unknown":
            # 已经判过“待核对”的任务，先自己救一次：会话里有没有本轮答复？
            # 取回来就直接进审阅；连着两次都取不到才交给人。
            return self.auto_recover(task, log_dir)
        recovered = self.auto_recover(task, log_dir)
        if recovered.get("state") != task["state"] or (recovered.get("draft") or {}) != (task.get("draft") or {}):
            return recovered
        return self.relay.cli_problem(
            recovered, f"{self.label} CLI 已不在本程序跟踪中，日志里也没有结束回执。请点「从{self.label}补收本轮结果」取回这条会话的最后答复，"
                       f"或到{self.label}核对后接管。")

    def auto_recover(self, task, log_dir):
        """进程丢了别先叫人：试着从会话里把最后一条答复补回来。

        补收要现开一个 CLI 读会话（几十秒到几分钟），别每个 tick 都撞一次：
        撞一次界面就卡一次。
        """
        last = self.recover_at.get(task["id"], 0)
        if time.time() - last < 180:
            return task
        self.recover_at[task["id"]] = time.time()
        if not self.relay.retry_budget(task):
            return task
        try:
            spent = self.relay.spend_retry(task, "CLI 进程丢失，自动补收本轮结果")
            return self.recover(spent)
        except (OSError, ValueError):
            # 补收也失败了：拿最新那份继续往下判，别拿旧 revision 去改库。
            return self.relay.get_task(task["id"])

    def complete(self, task, log_dir, receipt, code=None):
        current = self.relay.get_task(task["id"])
        if current["revision"] != task["revision"]:
            return current
        try:
            binding = task["config"]["cli"]
            if code is None:
                code = json.loads(receipt.read_text(encoding="utf-8"))["exit_code"]
            session, raw = self.parse(log_dir, code, binding)
            output = Path(binding["project"]) / ".ai-relay" / task["draft"]["id"] / "output"
            files, warnings = self.relay.cli_files(output)
            received = self.relay.cli_result(task, session, raw, files, warnings)
        except (KeyError, OSError, ValueError) as error:
            if task["state"] == "cli_unknown":
                return task
            return self.relay.cli_problem(task, str(error))
        if received.get("manual_attention"):
            received = self.relay.clear_attention(received)
        return self.relay.capture(received, raw, "executor")

    def recover(self, task):
        """CLI 不归本程序管：用会话的最后答复和交付目录补收本轮结果。"""
        if task["state"] not in {"cli_running", "cli_unknown"}:
            raise ValueError(f"当前没有等待{self.label}结果的轮次")
        if self.owns(task):
            raise ValueError("这条 CLI 仍在本程序里运行，等它结束或先补充信息")
        binding = task["config"]["cli"]
        if not binding.get("session"):
            raise ValueError(f"此任务还没绑定{self.label}会话，无法补收，请到{self.label}核对后接管")
        raw = self.latest(binding)
        return self.commit_recovery(task, raw)

    def latest(self, binding):
        """读回绑定会话的最后一条答复；工作线程和小窗补收都走这里。"""
        return self.driver.read_latest(binding["project"], binding["session"])

    def commit_recovery(self, task, raw):
        """在工作线程之外补登记：取交付目录、写事件、生成草稿。"""
        binding = task["config"]["cli"]
        output = Path(binding["project"]) / ".ai-relay" / task["draft"]["id"] / "output"
        files, warnings = self.relay.cli_files(output)
        if not files:
            warnings.append(f"本轮交付目录里没有可带入的附件，请到{self.label}核对产物。")
        warnings = [f"补收的是{self.label}会话最后一条答复，请核对是否为第 {task['round']} 轮的结果。", *warnings]
        received = self.relay.cli_result(task, binding["session"], raw, files, warnings)
        return self.relay.capture(received, raw, "executor")

    def busy(self):
        return bool(self.processes)


class DoubaoDispatch(LocalCliDispatch):
    kind = "doubao"
    label = "豆包"
    driver = doubao_cli

    def launch(self, argv, project, binding, payload, logs):
        return doubao_cli.start(argv, project, (binding or {}).get("session") or "", payload, logs)


class OpencodeDispatch(LocalCliDispatch):
    kind = "opencode"
    label = "OpenCode"
    driver = opencode_cli

    def launch(self, argv, project, binding, payload, logs):
        return opencode_cli.start(argv, project, binding, payload, logs)


class AntigravityDispatch(LocalCliDispatch):
    kind = "antigravity"
    label = "Antigravity"
    driver = antigravity_cli
    log_name = "agy.log"

    def launch(self, argv, project, binding, payload, logs):
        return antigravity_cli.start(argv, project, binding, payload, logs)

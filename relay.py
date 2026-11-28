import hashlib
import json
import re
import sqlite3
import tempfile
import time
import uuid
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

import doubao_cli
from doubao_cli import file_sha256, valid_session
import relay_protocol as protocol


WAITING = {"planning": "planner", "executing": "executor", "reviewing": "planner"}
TERMINAL = {"accepted", "stopped"}
AFTER_SEND = {"goal": "planning", "work": "executing", "review": "reviewing"}
MAX_FILE = 50 * 1024 * 1024
MAX_FILES = 12
MAX_TEXT = 1_000_000
FILE_TYPES = set((
    ".png .jpg .jpeg .webp .gif .bmp .tif .tiff .pdf .txt .log .md .csv .tsv .json "
    ".yaml .yml .xml .html .css .js .jsx .ts .tsx .py .cs .cpp .h .c .java .rs .go "
    ".swift .kt .lua .sql .ps1 .sh .toml .ini .diff .patch .docx .xlsx .pptx"
).split())


def uid():
    return uuid.uuid4().hex


def encode(value):
    return json.dumps(value, ensure_ascii=False)


def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def normalize_newlines(value):
    return value.replace("\r\n", "\n").replace("\r", "\n")


def checked_text(value):
    if len(value) > MAX_TEXT or "\x00" in value:
        raise ValueError("内容超过 100 万字符或含有空字符，请将长内容作为附件")
    return value


def valid_link(link):
    return re.fullmatch(
        r"https://chatgpt\.com/(?:g/[A-Za-z0-9_-]+/)?c/"
        r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}/?", link,
    ) is not None


def draft(target, kind, text, approval=False):
    return {
        "id": uid(), "target": target, "kind": kind, "text": text, "files": [],
        "approval": approval,
    }


class AttachmentOutsideRoots(ValueError):
    def __init__(self, path):
        super().__init__("文件不在此任务的授权目录中")
        self.path = path


class Relay:
    def __init__(self, directory):
        self.directory = Path(directory).resolve()
        self.directory.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.directory / "relay.sqlite3")
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA foreign_keys = ON;
            PRAGMA journal_mode = WAL;
            CREATE TABLE IF NOT EXISTS workflows (
                id TEXT PRIMARY KEY, name TEXT UNIQUE NOT NULL, data TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS tasks (
                id TEXT PRIMARY KEY, workflow TEXT NOT NULL REFERENCES workflows(id),
                seq INTEGER NOT NULL, revision INTEGER NOT NULL, active INTEGER NOT NULL,
                data TEXT NOT NULL
            );
            CREATE UNIQUE INDEX IF NOT EXISTS one_active_task ON tasks(workflow) WHERE active = 1;
            CREATE UNIQUE INDEX IF NOT EXISTS one_cli_run ON tasks((1))
                WHERE json_extract(data, '$.state') = 'cli_running';
            CREATE UNIQUE INDEX IF NOT EXISTS one_web_run ON tasks((1))
                WHERE json_extract(data, '$.state') = 'web_running';
            CREATE TABLE IF NOT EXISTS events (
                seq INTEGER PRIMARY KEY, task TEXT NOT NULL REFERENCES tasks(id),
                at REAL NOT NULL, kind TEXT NOT NULL, data TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS events_task ON events(task, seq);
        """)

    def workflows(self):
        rows = self.db.execute("SELECT * FROM workflows ORDER BY name")
        return [dict(json.loads(row["data"]), id=row["id"], name=row["name"]) for row in rows]

    def save_workflow(self, workflow_id, name, chatgpt, doubao, roots, mode, rounds, round_minutes, total_minutes,
                      cli=None, chatgpt_auto=True, chatgpt_after_cli=False):
        if not name.strip() or not doubao.strip() or not valid_link(chatgpt):
            raise ValueError("请填写工作流名称、豆包会话名称和 ChatGPT 私有会话链接")
        if mode not in {"manual", "guided"} or not (1 <= rounds <= 99 and 1 <= round_minutes <= total_minutes <= 10080):
            raise ValueError("轮数应为 1–99，分钟数应为 1–10080，且总时限至少等于单轮时限")
        if any(not Path(root).is_dir() or Path(root).resolve() == Path(Path(root).anchor) for root in roots):
            raise ValueError("授权目录必须存在，且不能授权整个磁盘")
        workflow_id = workflow_id or uid()
        configuration = dict(chatgpt=chatgpt, doubao=doubao.strip(), roots=roots, mode=mode,
                             rounds=rounds, round_minutes=round_minutes, total_minutes=total_minutes,
                             chatgpt_auto=bool(chatgpt_auto), chatgpt_after_cli=bool(chatgpt_auto and chatgpt_after_cli))
        if cli is not None:
            path = Path(cli["project"]).resolve(strict=True)
            if not path.is_dir() or path == Path(path.anchor):
                raise ValueError("请选择具体的豆包 CLI 项目目录")
            session = cli["session"]
            if session and not valid_session(session):
                raise ValueError("请输入有效的豆包 CLI 会话 ID")
            configuration["cli"] = {"project": str(path), "session": session}
        with self.db:
            self.db.execute(
                "INSERT INTO workflows VALUES (?, ?, ?) ON CONFLICT(id) DO UPDATE SET name=excluded.name, data=excluded.data",
                (workflow_id, name.strip(), encode(configuration)),
            )
        return workflow_id

    def get_tasks(self, workflow):
        rows = self.db.execute("SELECT * FROM tasks WHERE workflow=? ORDER BY seq DESC", (workflow,))
        return [dict(json.loads(row["data"]), revision=row["revision"]) for row in rows]

    def get_task(self, task_id):
        row = self.db.execute("SELECT data, revision FROM tasks WHERE id=?", (task_id,)).fetchone()
        return dict(json.loads(row["data"]), revision=row["revision"])

    def active_tasks(self):
        rows = self.db.execute("SELECT data, revision FROM tasks WHERE active=1")
        return [dict(json.loads(row["data"]), revision=row["revision"]) for row in rows]

    def events(self, task):
        rows = self.db.execute("SELECT * FROM events WHERE task=? ORDER BY seq", (task,))
        return [dict(row, data=json.loads(row["data"])) for row in rows]

    def _event(self, task, kind, details):
        self.db.execute(
            "INSERT INTO events(task, at, kind, data) VALUES (?, ?, ?, ?)",
            (task["id"], time.time(), kind, encode(dict(
                details, round=task["round"], state=task["state"],
            ))),
        )

    def start(self, workflow, goal="", source="planner"):
        if source not in WAITING.values():
            raise ValueError("无效的来源")
        task_id = uid()
        now = time.time()
        mode = "manual" if source == "executor" else workflow["mode"]
        task = dict(id=task_id, config=workflow, mode=mode, started=now,
                    round_at=now, round=1, state="planning" if source == "planner" else "executing",
                    goal=checked_text(goal), draft=None, reason="", resume="", last_failure=False)
        if source == "executor" and (workflow.get("cli") or {}).get("session"):
            task["history_import"] = True
        if source == "planner" and mode == "manual":
            task["chatgpt_import"] = True
        if mode == "guided":
            if not goal.strip():
                raise ValueError("请输入初始目标")
            task["state"] = "draft"
            task["draft"] = draft("planner", "goal", protocol.planner_prompt(workflow["id"], task_id, goal))
        try:
            with self.db:
                self.db.execute(
                    "INSERT INTO tasks VALUES (?, ?, (SELECT COALESCE(MAX(seq), 0)+1 FROM tasks), 0, 1, ?)",
                    (task_id, workflow["id"], encode(task)),
                )
                self._event(task, "start", {"goal": goal, "source": source})
        except sqlite3.IntegrityError as error:
            raise ValueError("此工作流仍有任务，请先完成或停止该任务") from error
        return dict(task, revision=0)

    def _change(self, task, kind, details, *, bind_session=False, enable_auto=False, **changes):
        if enable_auto:
            config = task["config"]
            changes.update(config=dict(config, chatgpt_auto=True, chatgpt_after_cli=bool(config.get("cli"))),
                           cli_disabled=False)
        revised = dict(task, **changes)
        revision = revised.pop("revision")
        with self.db:
            changed = self.db.execute(
                "UPDATE tasks SET data=?, active=?, revision=revision+1 WHERE id=? AND revision=?",
                (encode(revised), int(revised["state"] not in TERMINAL), revised["id"], revision),
            )
            if not changed.rowcount:
                raise ValueError("记录已变化，请刷新后再操作")
            if bind_session or enable_auto:
                workflow = revised["config"]["id"]
                row = self.db.execute("SELECT data FROM workflows WHERE id=?", (workflow,)).fetchone()
                config = json.loads(row["data"])
                previous = dict(config)
                if bind_session and config.get("cli") == task["config"]["cli"]:
                    config["cli"] = revised["config"]["cli"]
                if enable_auto and all(config.get(key) == task["config"].get(key) for key in ("chatgpt", "cli")):
                    config.update(chatgpt_auto=True, chatgpt_after_cli=bool(config.get("cli")))
                if config != previous:
                    self.db.execute("UPDATE workflows SET data=? WHERE id=?", (encode(config), workflow))
            self._event(revised, kind, details)
        return dict(revised, revision=revision + 1)

    def _hold(self, task, reason, **details):
        return self._change(task, "paused", dict(details, reason=reason),
                            state="paused", resume=task["state"], reason=reason)

    def capture(self, task, raw, source, *, history=None):
        if task["state"] not in WAITING or source != WAITING[task["state"]] or not raw.strip():
            raise ValueError("请核对来源会话，并粘贴该会话的完整回复")
        checked_text(raw)
        meta = dict(raw=raw, sha256=digest(raw), source=source)
        received = history if history is not None else (
            task.get("cli_received") if source == "executor" else None)
        if received:
            meta.update(files=received["files"], warnings=received["warnings"])
        config, number = task["config"], task["round"]
        if task["mode"] == "guided":
            try:
                action, content, approval = protocol.parse(raw, source, config["id"], task["id"], number, task["state"])
            except protocol.ProtocolError as error:
                return self._hold(task, str(error), **meta)
        else:
            action, content, approval = ("REWORK" if task["state"] == "reviewing" else "EXECUTE"), raw, False

        if source == "executor":
            if task["mode"] == "guided" and (action == "BLOCKED" or approval):
                return self._hold(task, "执行报告需要用户介入，请处理后再提交完整报告", **meta)
            if action == "FAILED" and task["last_failure"]:
                return self._hold(task, "连续两轮执行失败", **meta)
            outgoing = protocol.review_prompt(config["id"], task["id"], number, raw) if task["mode"] == "guided" else raw
            if received and received["warnings"] and history is None:
                outgoing += "\n\n附件提示\n" + "\n".join(received["warnings"])
            review = draft("planner", "review", outgoing)
            review["files"] = received["files"] if received else []
            if received and received["warnings"]:
                review["warnings"] = received["warnings"]
            reason = ("部分图片未自动导入。可查看执行记录并补加原图。"
                      if history and history["warnings"] else "")
            return self._change(task, "captured", meta, state="draft", draft=review, cli_received=None,
                                last_failure=action == "FAILED", reason=reason)
        if action == "PAUSE":
            return self._hold(task, "ChatGPT 请求用户决策", **meta)
        if action in {"ACCEPT", "STOP"}:
            return self._change(task, action.lower(), meta, state="accepted" if action == "ACCEPT" else "stopped")

        next_round = number + int(action == "REWORK")
        if next_round > config["rounds"]:
            return self._hold(task, "已到最大迭代轮数", **meta)
        intent = digest(normalize_newlines(content))
        if any(event["data"].get("intent") == intent for event in self.events(task["id"]) if event["kind"] == "sent"):
            return self._hold(task, "检测到已经执行过的相同指令，请提供具体的修改内容", **meta)
        outgoing = protocol.executor_prompt(config["id"], task["id"], next_round, content) if task["mode"] == "guided" else content
        prepared = dict(draft("executor", "work", outgoing, approval), intent=intent)
        reason = ""
        if received:
            prepared["files"] = received["files"]
            if received["warnings"]:
                prepared["warnings"] = received["warnings"]
                reason = "部分图片未自动读取，可在执行记录查看原因并补加。"
        return self._change(task, "captured", dict(meta, source_round=number), state="draft",
                            draft=prepared, round=next_round, reason=reason,
                            round_at=time.time() if next_round != number else task["round_at"],
                            round_extension=0 if next_round != number else task.get("round_extension", 0))

    def save_draft(self, task, outgoing, files):
        if task["state"] != "draft" or not (outgoing.strip() or files):
            raise ValueError("仅可保存待确认且有内容的草稿")
        checked_text(outgoing)
        ids = {item["sha256"] for item in files}
        if len(ids) != len(files) or len(ids) > MAX_FILES:
            raise ValueError(f"请移除重复文件，每条消息最多 {MAX_FILES} 个附件")
        prepared = dict(task["draft"], text=outgoing, files=files)
        return self._change(task, "draft_saved", {}, draft=prepared)

    def copy_ready(self, task, *, cli=False, web=False, force=False):
        if task["state"] != "draft":
            raise ValueError("暂无可复制的草稿")
        save = task["draft"]
        if cli and (save["kind"] != "work" or not task["config"].get("cli") or task.get("cli_disabled")):
            raise ValueError("此草稿无法交给豆包 CLI")
        if web and (save["target"] != "planner" or not (force or task["config"].get("chatgpt_auto", True))):
            raise ValueError("此草稿无法交给 ChatGPT 自动发送")
        for item in save["files"]:
            self.check_file(item)
        fingerprint = digest(encode([save["target"], normalize_newlines(save["text"]),
                                     sorted(item["sha256"] for item in save["files"])]))
        if any(event["data"].get("fingerprint") == fingerprint for event in self.events(task["id"]) if event["kind"] == "sent"):
            return self._hold(task, "相同内容与附件已经确认发送")
        prepared = dict(save, fingerprint=fingerprint)
        prepared.pop("web_mode", None)
        prepared.pop("web_from", None)
        prepared.pop("web_attempt", None)
        try:
            if web:
                prepared = dict(prepared, web_attempt=uid())
                return self._change(task, "web_started", prepared, state="web_running", draft=prepared, reason="")
            return self._change(task, "cli_started" if cli else "handoff", prepared,
                                state="cli_running" if cli else "pending", draft=prepared, reason="")
        except sqlite3.IntegrityError as error:
            if web:
                raise ValueError("另有 ChatGPT 网页发送任务正在执行或待核对") from error
            raise ValueError("有另一条豆包 CLI 任务正在执行或待核对") from error

    def fill_ready(self, task):
        if task["state"] not in {"draft", "pending"}:
            raise ValueError("暂无可填入 ChatGPT 的草稿")
        save = task["draft"]
        if save["target"] != "planner":
            raise ValueError("此草稿的目标不是 ChatGPT")
        if not (save["text"].strip() or save["files"]):
            raise ValueError("草稿还没有正文或附件")
        for item in save["files"]:
            self.check_file(item)
        prepared = dict(save, web_mode="fill", web_from=task["state"], web_attempt=uid())
        try:
            return self._change(task, "web_fill_started", prepared, state="web_running",
                                draft=prepared, reason="")
        except sqlite3.IntegrityError as error:
            raise ValueError("另有 ChatGPT 网页任务正在执行或待核对") from error

    def web_logs(self, task):
        return self.directory / "web-runs" / task["draft"]["web_attempt"]

    def defer_web(self, task, reason):
        return self._change(task, "web_problem", {"reason": reason}, reason=reason)

    def web_result(self, task, status, reason=""):
        if task["state"] != "web_running":
            raise ValueError("当前没有正在处理的 ChatGPT 网页草稿")
        sent = task["draft"]
        if status == "sent":
            return self._change(task, "sent", dict(sent, channel="web"),
                                state=AFTER_SEND[sent["kind"]], draft=None, reason="")
        if status == "filled" and sent.get("web_mode") == "fill":
            return self._change(task, "web_filled", {"message_id": sent["id"]}, state="pending",
                                reason="正文和附件已填入 ChatGPT 网页，请在网页确认发送")
        if status not in {"clean", "uncertain"}:
            raise ValueError("未知的网页发送结果")
        if sent.get("web_mode") == "fill":
            return self._change(task, "web_problem", {"message_id": sent["id"], "reason": reason},
                                state=sent.get("web_from") or "draft", reason=reason)
        return self._change(task, "web_problem", {"message_id": sent["id"], "reason": reason},
                            state="draft" if status == "clean" else "pending", reason=reason)

    def cli_logs(self, task):
        return self.directory / "cli-runs" / task["draft"]["id"]

    def read_doubao_history(self, config):
        binding = config["cli"]
        project = Path(binding["project"])
        raw = checked_text(doubao_cli.read_latest(str(project), binding["session"]))
        roots = [project, *(Path(root).resolve() for root in config["roots"])]
        files, warnings = [], []
        known = set()
        deadline = time.monotonic() + 45
        with tempfile.TemporaryDirectory(dir=self.directory) as scratch:
            folder = Path(scratch)
            for number, source in enumerate(dict.fromkeys(
                    [*doubao_cli.image_references(raw), *doubao_cli.windows_image_paths(raw)]), 1):
                if len(files) == MAX_FILES or number > 2 * MAX_FILES or time.monotonic() >= deadline:
                    warnings.append("部分图片未自动读取，请在豆包中另存后补加。")
                    break
                name = f"图片 {number}"
                try:
                    if re.match(r"https?://", source, re.I):
                        path = doubao_cli.download_image(source, folder, number)
                        item = self.cache_file(path, [folder])
                        item["original"] = "豆包回复中的图片"
                    else:
                        path = Path(source)
                        if not path.is_absolute():
                            path = project / source
                        path = path.resolve(strict=False)
                        if (source.startswith(("//", "\\\\"))
                                or not any(path.is_relative_to(root) for root in roots)):
                            raise ValueError("图片不在此任务的授权目录中")
                        name = path.name or name
                        if path.suffix.lower() not in doubao_cli.IMAGE_SUFFIXES:
                            raise ValueError("此图片引用无法自动读取")
                        item = self.cache_file(path, roots)
                    if item["sha256"] not in known:
                        files.append(item)
                        known.add(item["sha256"])
                except OSError:
                    warnings.append(f"{name} · 无法读取原图，请在豆包中另存后补加。")
                except ValueError as error:
                    warnings.append(f"{name} · {error}")
        return raw, {"files": files, "warnings": warnings}

    def defer_history(self, task, reason):
        return self._change(task, "history_problem", {"reason": reason}, reason=reason)

    def planner_history_problem(self, task, reason):
        return self._change(task, "planner_history_problem", {"reason": reason},
                            reason=f"读取 ChatGPT 最新回复失败：{reason}")

    def cli_result(self, task, session, raw, files, warnings):
        if task["state"] != "cli_running":
            raise ValueError("没有可登记结果的 CLI 任务")
        binding = task["config"]["cli"]
        if not valid_session(session) or (binding["session"] and session != binding["session"]):
            raise ValueError("返回会话与任务绑定不一致")
        checked_text(raw)
        config = dict(task["config"], cli=dict(binding, session=session))
        sent = dict(task["draft"], channel="cli", session=session)
        return self._change(task, "sent", sent, bind_session=not binding["session"], config=config, draft=None,
                            state="executing", cli_received=dict(raw=raw, files=files, warnings=warnings))

    def cli_problem(self, task, reason):
        if task["state"] != "cli_running":
            raise ValueError("此 CLI 任务已完成或已被人工接管")
        return self._change(task, "cli_problem", {"reason": reason, "message_id": task["draft"]["id"]},
                            state="cli_unknown", reason=reason)

    def cli_takeover(self, task):
        if task["state"] not in {"cli_running", "cli_unknown"}:
            raise ValueError("此任务无需接管")
        return self._change(task, "cli_takeover", {"message_id": task["draft"]["id"]}, draft=None,
                            state="executing", reason="", cli_disabled=True)

    def enable_cli(self, task):
        if task["state"] != "draft" or task["draft"]["target"] != "executor":
            raise ValueError("只有发给豆包的待确认草稿才能恢复自动发送")
        if not task["config"].get("cli"):
            raise ValueError("此工作流没有配置豆包 CLI")
        return self._change(task, "cli_enabled", {}, cli_disabled=False)

    def cli_files(self, output):
        root = Path(output)
        if root.resolve() != root or not root.is_dir():
            return [], ["豆包交付目录不可用，请核对项目中的产物。"]
        files, warnings = [], []
        known = set()
        for path in sorted(root.rglob("*")):
            if not path.is_file():
                continue
            if len(files) == MAX_FILES:
                warnings.append(f"超过 {MAX_FILES} 件附件，剩余文件需手动选择。")
                break
            try:
                item = self.cache_file(path, [root])
                if item["sha256"] not in known:
                    known.add(item["sha256"])
                    files.append(item)
            except (OSError, ValueError) as error:
                warnings.append(f"{path.name} · {error}")
        return files, warnings

    def can_enable_auto(self, task):
        state = task["state"]
        if state not in WAITING and state not in {"pending", "draft"}:
            return False
        config = task["config"]
        cli_needs_auto = config.get("cli") and (not config.get("chatgpt_after_cli") or task.get("cli_disabled"))
        if config.get("chatgpt_auto", True) and not cli_needs_auto:
            return False
        if state == "pending":
            message_id = task["draft"]["id"]
        else:
            last_sent = self.db.execute(
                "SELECT json_extract(data, '$.id') AS id FROM events WHERE task=? AND kind='sent' ORDER BY seq DESC LIMIT 1",
                (task["id"],),
            ).fetchone()
            if last_sent is None:
                return False
            message_id = last_sent["id"]
        latest = self.db.execute(
            "SELECT kind FROM events WHERE task=? AND kind IN ('handoff', 'web_started') "
            "AND json_extract(data, '$.id')=? ORDER BY seq DESC LIMIT 1",
            (task["id"], message_id),
        ).fetchone()
        return latest is not None and latest["kind"] == "handoff"

    def enable_auto_delivery(self, task):
        if task["state"] == "pending" or not self.can_enable_auto(task):
            raise ValueError("请先确认本次手动发送")
        return self._change(task, "auto_enabled", {}, enable_auto=True)

    def resolve(self, task, sent, *, enable_auto=False):
        if task["state"] != "pending":
            raise ValueError("当前没有待核对的发送记录")
        if enable_auto and (not sent or not self.can_enable_auto(task)):
            raise ValueError("确认本次手动发送后才能启用后续自动投递")
        current = task["draft"]
        if not sent:
            return self._change(task, "unsent", {"message_id": current["id"]}, state="draft", reason="")
        if any(event["data"].get("id") == current["id"] for event in self.events(task["id"]) if event["kind"] == "sent"):
            raise ValueError("已登记该消息的发送结果")
        if enable_auto:
            current = dict(current, auto_enabled=True)
        return self._change(task, "sent", current, state=AFTER_SEND[current["kind"]], draft=None, reason="",
                            enable_auto=enable_auto)

    def record_partial(self, task):
        if task["state"] != "pending":
            raise ValueError("当前没有待核对的发送记录")
        return self._change(task, "partial", task["draft"], state="stopped")

    def control(self, task, action):
        state = task["state"]
        if state == "pending":
            raise ValueError("请先核对远端消息是否已经发出")
        if state == "cli_running":
            raise ValueError("请先结束或接管正在运行的 CLI 任务")
        if state == "web_running":
            raise ValueError("请先结束或核对当前的 ChatGPT 网页发送")
        if state == "cli_unknown" and action != "stopped":
            raise ValueError("请核对豆包的实际状态后再接管")
        if state in TERMINAL:
            raise ValueError("此任务已结束")
        if action in {"accepted", "stopped"}:
            return self._change(task, action, {}, state=action)
        if action == "pause" and state != "paused":
            return self._hold(task, "用户已暂停")
        if action in {"resume", "manual"} and state == "paused":
            if self.timeout(task, include_paused=True):
                raise ValueError("时限已到，请先延长时限")
            mode = "manual" if action == "manual" else task["mode"]
            return self._change(task, "resumed", {"mode": mode}, state=task["resume"],
                                reason="", resume="", mode=mode, last_failure=False)
        if action == "skip" and state == "executing":
            config = task["config"]
            body = f"第 {task['round']} 轮由用户跳过，请据此决定是否安排下一轮。"
            outgoing = protocol.review_prompt(config["id"], task["id"], task["round"], body)
            return self._change(task, "skipped", {}, state="draft", draft=draft("planner", "review", outgoing))
        raise ValueError("当前状态不支持此操作")

    def timeout(self, task, include_paused=False):
        ignored = TERMINAL | {"pending", "cli_unknown"}
        if not include_paused:
            ignored.add("paused")
        if task["state"] in ignored:
            return ""
        now = time.time()
        if now >= max(task["started"] + 60 * task["config"]["total_minutes"], task.get("total_extension", 0)):
            return "达到任务总时限"
        if now >= max(task["round_at"] + 60 * task["config"]["round_minutes"], task.get("round_extension", 0)):
            return "达到单轮时限"
        return ""

    def expire(self, task):
        if task["state"] in {"cli_running", "web_running"}:
            return task
        reason = self.timeout(task)
        return self._hold(task, reason) if reason else task

    def extend(self, task, minutes):
        if task["state"] != "paused" or not self.timeout(task, include_paused=True) or not 1 <= minutes <= 10080:
            raise ValueError("只能为时限已到的暂停任务延长时间")
        deadline = time.time() + 60 * minutes
        return self._change(task, "extended", {"minutes": minutes},
                            round_extension=max(deadline, task.get("round_extension", 0)),
                            total_extension=max(deadline, task.get("total_extension", 0)))

    def file_path(self, item):
        return self.directory / "files" / item["sha256"] / item["name"]

    def check_file(self, item):
        path = self.file_path(item)
        if not path.is_file() or path.stat().st_size != item["size"]:
            raise ValueError(f"缓存附件缺失或已变化，请重新选择原始文件：{item['name']}")
        if file_sha256(path) != item["sha256"]:
            raise ValueError(f"缓存附件已变化，请重新选择原始文件：{item['name']}")

    def cache_file(self, source, roots, *, approved_path=None):
        path = Path(source).resolve(strict=True)
        if path != approved_path and not any(path.is_relative_to(Path(root).resolve(strict=False)) for root in roots):
            raise AttachmentOutsideRoots(path)
        if not path.is_file() or path.suffix.lower() not in FILE_TYPES or ":" in path.name:
            raise ValueError("文件还在下载，或文件类型不在支持列表中")
        initial = path.stat()
        if not 0 < initial.st_size <= MAX_FILE:
            raise ValueError("附件必须非空且不超过 50 MiB")
        cache = self.directory / "files"
        if path.is_relative_to(cache):
            raise ValueError("请选择原始附件")
        cache.mkdir(exist_ok=True)
        sha256 = hashlib.sha256()
        size = 0
        with tempfile.NamedTemporaryFile(dir=cache, delete=False) as temporary:
            temporary_path = Path(temporary.name)
            try:
                with path.open("rb") as original:
                    while chunk := original.read(1024 * 1024):
                        size += len(chunk)
                        if size > MAX_FILE:
                            raise ValueError("附件超过 50 MiB")
                        sha256.update(chunk)
                        temporary.write(chunk)
                final = path.stat()
                if size != initial.st_size or final.st_mtime_ns != initial.st_mtime_ns or final.st_size != size:
                    raise ValueError("附件仍在写入，请稍后选择")
                item = dict(name=path.name, sha256=sha256.hexdigest(), size=size, original=str(path))
                destination = self.file_path(item)
                destination.parent.mkdir(exist_ok=True)
                temporary.close()
                temporary_path.replace(destination)
            finally:
                temporary.close()
                temporary_path.unlink(missing_ok=True)
        return item

    def export_workflow(self, workflow, target):
        records = [dict(task, events=self.events(task["id"])) for task in self.get_tasks(workflow["id"])]
        files = {}
        cli_runs = set()
        for task in records:
            entries = [task.get("draft") or {}, task.get("cli_received") or {}]
            entries.extend(event["data"] for event in task["events"])
            for entry in entries:
                for item in entry.get("files", []):
                    files[(item["sha256"], item["name"])] = item
            cli_runs.update(event["data"]["id"] for event in task["events"] if event["kind"] == "cli_started")
        target = Path(target)
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as temporary:
            staging = Path(temporary.name)
        try:
            with ZipFile(staging, "w", ZIP_DEFLATED) as archive:
                archive.writestr("记录.json", encode(dict(workflow=workflow, tasks=records)))
                for (sha256, name), item in files.items():
                    self.check_file(item)
                    archive.write(self.file_path(item), f"files/{sha256}/{name}")
                for run_id in sorted(cli_runs):
                    logs = self.directory / "cli-runs" / run_id
                    for name in ("stdout.jsonl", "stderr.log", "exit.json"):
                        path = logs / name
                        if path.is_file() and path.resolve().is_relative_to(logs):
                            archive.write(path, f"cli-runs/{run_id}/{name}")
            staging.replace(target)
        finally:
            staging.unlink(missing_ok=True)

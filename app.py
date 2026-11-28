import argparse
import base64
import json
import os
import queue
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import tkinter as tk
import webbrowser
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk
from tkinter.scrolledtext import ScrolledText
from urllib.parse import quote

import doubao_cli
import webui
from chatgpt_web import ChatGPTWeb
from cli_dispatch import DoubaoDispatch
from relay import MAX_FILES, TERMINAL, WAITING, AttachmentOutsideRoots, Relay, file_sha256

sys.path.insert(0, str(Path(__file__).with_name("_libs")))

try:
    from PIL import Image, ImageTk
except ImportError:
    Image = ImageTk = None

IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tif", ".tiff"}


NAMES = {"planner": "ChatGPT", "executor": "豆包"}
STATES = {
    "planning": "等待 ChatGPT 方案", "executing": "等待豆包执行结果",
    "reviewing": "等待 ChatGPT 审阅", "draft": "草稿待确认",
    "pending": "发送结果待核对", "paused": "暂停",
    "cli_running": "等待豆包 CLI", "cli_unknown": "豆包 CLI 待核对",
    "web_running": "发送至 ChatGPT 网页",
    "accepted": "验收通过", "stopped": "已停止",
}
MODES = {"manual": "手动中转", "guided": "协议辅助"}
EVENTS = {
    "start": "启动", "captured": "导入原始回复", "draft_saved": "保存草稿",
    "handoff": "复制中转草稿", "sent": "用户确认已发送", "unsent": "用户确认未发送",
    "paused": "暂停", "resumed": "继续", "accepted": "验收通过",
    "accept": "验收通过", "stop": "停止", "stopped": "停止", "skipped": "跳过本轮",
    "partial": "登记部分发送并停止", "extended": "延长时限",
    "cli_started": "投递豆包 CLI", "cli_problem": "豆包 CLI 待核对", "cli_takeover": "接管豆包结果",
    "cli_enabled": "恢复豆包自动发送",
    "web_started": "投递 ChatGPT 网页", "web_problem": "ChatGPT 网页待核对",
    "web_fill_started": "填入 ChatGPT 网页", "web_filled": "已填入 ChatGPT 网页",
    "history_problem": "读取豆包最新回复失败",
    "planner_history_problem": "读取 ChatGPT 最新回复失败",
    "auto_enabled": "启用后续自动投递",
}
BACKENDS = ("桌面手动发送", "CLI 绑定已有会话", "CLI 首轮新建会话")
WEB_SEND = ("手动发送", "确认草稿后自动上传并发送", "豆包完成后自动发送回执和附件")


def event_title(event):
    if event["kind"] == "sent":
        if event["data"].get("auto_enabled"):
            return "确认已发送并启用自动投递"
        channel = event["data"].get("channel")
        if channel == "web":
            return "ChatGPT 网页确认发送"
        if channel == "cli":
            return "CLI 已确认发送"
    return EVENTS.get(event["kind"], event["kind"])


def button(parent, label, action, **options):
    control = ttk.Button(parent, text=label, command=action)
    control.pack(**options)
    return control


def field(parent, value, label, row):
    ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w", padx=8, pady=3)
    entry = ttk.Entry(parent, width=57)
    entry.grid(row=row, column=1, sticky="ew", padx=8, pady=3)
    entry.insert(0, value)
    return entry


class WorkflowDialog(simpledialog.Dialog):
    def __init__(self, parent, options, save):
        self.options, self.save = options, save
        self.session_timer = None
        super().__init__(parent, "工作流设置")

    def body(self, frame):
        self.entries = []
        for row, (key, label, default) in enumerate((
            ("name", "工作流名称", ""),
            ("chatgpt", "ChatGPT 私有会话地址", ""),
            ("doubao", "豆包会话名称", ""),
            ("rounds", "最大轮数", 5),
            ("round_minutes", "单轮时限（分钟）", 120),
            ("total_minutes", "总时限（分钟）", 480),
        )):
            self.entries.append(field(frame, self.options.get(key, default), label, row))
        ttk.Label(frame, text="模式").grid(row=6, column=0, padx=8, sticky="w")
        self.mode = ttk.Combobox(frame, values=list(MODES.values()), state="readonly")
        self.mode.set(MODES[self.options.get("mode", "guided")])
        self.mode.grid(row=6, column=1, padx=8, sticky="ew")
        ttk.Label(frame, text="附件授权目录").grid(row=7, column=0, padx=8, sticky="nw")
        self.roots = tk.Listbox(frame, height=4)
        self.roots.grid(row=7, column=1, padx=8, pady=5, sticky="ew")
        for path in self.options.get("roots", []):
            self.roots.insert("end", path)
        actions = ttk.Frame(frame)
        actions.grid(row=8, column=1, sticky="w", padx=8)
        button(actions, "添加目录", self.add_root, side="left")
        button(actions, "移除选择", self.remove_root, side="left", padx=3)
        cli = self.options.get("cli")
        ttk.Label(frame, text="豆包执行方式").grid(row=9, column=0, padx=8, sticky="w")
        self.backend = ttk.Combobox(frame, values=BACKENDS, state="readonly")
        self.backend.current(0 if cli is None else 1 if cli["session"] else 2)
        self.backend.grid(row=9, column=1, sticky="ew", padx=8, pady=3)
        self.project = field(frame, (cli or {}).get("project", ""), "CLI 项目目录", 10)
        self.session = field(frame, (cli or {}).get("session", ""), "CLI 会话 ID", 11)
        controls = ttk.Frame(frame)
        controls.grid(row=12, column=1, sticky="ew", padx=8, pady=3)
        button(controls, "选择项目目录", self.choose_project, side="left")
        self.list_button = button(controls, "读取已有会话", self.list_sessions, side="left", padx=4)
        self.session_query = ttk.Entry(controls, width=20)
        self.session_query.pack(side="left", padx=4)
        self.session_query.bind("<KeyRelease>", self.filter_sessions)
        self.sessions = ttk.Combobox(frame, state="disabled")
        self.sessions.grid(row=13, column=1, sticky="ew", padx=8, pady=3)
        self.sessions.bind("<<ComboboxSelected>>", self.choose_session)
        ttk.Label(frame, text="ChatGPT 投递方式").grid(row=14, column=0, padx=8, sticky="w")
        self.web_mode = ttk.Combobox(frame, values=WEB_SEND, state="readonly")
        self.web_mode.current(2 if self.options.get("chatgpt_after_cli") else int(self.options.get("chatgpt_auto", True)))
        self.web_mode.grid(row=14, column=1, sticky="ew", padx=8, pady=3)
        ttk.Label(frame, text="跟随发送会上传豆包本轮交付目录收回的附件。").grid(
            row=15, column=1, sticky="w", padx=8)
        ttk.Label(frame, text="执行方式与绑定变更从下一个任务生效。").grid(row=16, column=1, sticky="w", padx=8)
        return self.entries[0]

    def choose_project(self):
        selected = filedialog.askdirectory(parent=self)
        if selected:
            self.project.delete(0, "end")
            self.project.insert(0, selected)

    def list_sessions(self):
        self.list_button.configure(state="disabled")
        result = queue.Queue()

        def read():
            try:
                result.put(doubao_cli.sessions())
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                result.put(error)

        def display():
            self.session_timer = None
            try:
                records = result.get_nowait()
            except queue.Empty:
                self.session_timer = self.after(150, display)
                return
            self.list_button.configure(state="normal")
            if isinstance(records, Exception):
                messagebox.showerror("无法读取豆包会话", str(records), parent=self)
            elif not records:
                messagebox.showinfo("豆包会话", "未找到可选择的会话。", parent=self)
            else:
                self.session_rows = records
                self.filter_sessions()

        threading.Thread(target=read, daemon=True).start()
        self.session_timer = self.after(150, display)

    def destroy(self):
        if self.session_timer is not None:
            self.after_cancel(self.session_timer)
        super().destroy()

    def filter_sessions(self, event=None):
        if not hasattr(self, "session_rows"):
            return
        query = self.session_query.get().strip().casefold()
        self.session_matches = [(identifier, title) for identifier, title in self.session_rows
                                if query in title.casefold() or query in identifier.casefold()]
        self.sessions.configure(state="readonly" if self.session_matches else "disabled",
                                values=[f"{title}  [{identifier}]" for identifier, title in self.session_matches])
        self.sessions.set("")

    def choose_session(self, event):
        identifier, title = self.session_matches[self.sessions.current()]
        self.backend.current(1)
        for entry, value in ((self.session, identifier), (self.entries[2], title)):
            entry.delete(0, "end")
            entry.insert(0, value)

    def add_root(self):
        selected = filedialog.askdirectory(parent=self)
        if selected:
            path = str(Path(selected).resolve())
            if path not in self.roots.get(0, "end"):
                self.roots.insert("end", path)

    def remove_root(self):
        for index in reversed(self.roots.curselection()):
            self.roots.delete(index)

    def validate(self):
        name, chatgpt, doubao, rounds, single, total = [entry.get().strip() for entry in self.entries]
        mode = next(key for key, label in MODES.items() if label == self.mode.get())
        try:
            cli = None
            if self.backend.current():
                project, session = self.project.get().strip(), self.session.get().strip()
                if not project or (self.backend.current() == 1 and not session):
                    raise ValueError("请指定 CLI 项目目录及所选会话 ID")
                cli = dict(project=project, session=session if self.backend.current() == 1 else "")
            if self.web_mode.current() == 2 and cli is None:
                raise ValueError("豆包完成后自动投递需要选择豆包 CLI")
            self.result = self.save(self.options.get("id"), name, chatgpt, doubao,
                                    list(self.roots.get(0, "end")), mode, int(rounds), int(single), int(total), cli,
                                    self.web_mode.current() > 0, self.web_mode.current() == 2)
            return True
        except (ValueError, OSError, sqlite3.Error) as error:
            messagebox.showerror("无法保存", str(error), parent=self)
            return False


def auto_delivery_detail(cli):
    if cli:
        return "以后确认发给豆包 CLI 的草稿后，执行回执和附件会自动发到绑定的 ChatGPT 会话。"
    return "以后确认 ChatGPT 草稿后，专用 Chrome 会自动上传附件并发送。"


class ConfirmSentDialog(simpledialog.Dialog):
    def __init__(self, parent, target, cli):
        self.target, self.cli = target, cli
        super().__init__(parent, "确认已发送")

    def body(self, frame):
        ttk.Label(frame, text=f"确认正文和全部附件已发到以下会话？\n{self.target}",
                  wraplength=440, justify="left").pack(anchor="w", pady=5)
        self.enable_auto = tk.BooleanVar(master=self, value=False)
        ttk.Checkbutton(frame, text="从下一次起启用自动投递", variable=self.enable_auto).pack(anchor="w", pady=5)
        ttk.Label(frame, text=auto_delivery_detail(self.cli), wraplength=440, justify="left").pack(anchor="w")

    def buttonbox(self):
        actions = ttk.Frame(self)
        actions.pack(pady=8)
        button(actions, "确认已发送", self.ok, side="left", padx=4)
        button(actions, "取消", self.cancel, side="left", padx=4)
        self.bind("<Return>", self.ok)
        self.bind("<Escape>", self.cancel)

    def apply(self):
        self.result = self.enable_auto.get()


def export_attachments(folder, files, source):
    folder.mkdir(parents=True, exist_ok=True)
    manifest = folder / "manifest.json"
    try:
        previous = json.loads(manifest.read_text(encoding="utf-8")).get("files", [])
    except (OSError, ValueError, AttributeError):
        previous = []
    saved = []
    for item in files:
        origin = source(item)
        if not origin.is_file():
            raise ValueError(f"缓存附件缺失：{item['name']}")
        if file_sha256(origin) != item["sha256"]:
            raise ValueError(f"缓存附件已变化：{item['name']}")
        stem, suffix = Path(item["name"]).stem, Path(item["name"]).suffix
        target = folder / item["name"]
        index = 2
        while target.exists() and file_sha256(target) != item["sha256"]:
            target = folder / f"{stem}-{index}{suffix}"
            index += 1
        if not target.exists():
            shutil.copy2(origin, target)
        saved.append(target.name)
    for stale in set(previous) - set(saved):
        (folder / stale).unlink(missing_ok=True)
    manifest.write_text(json.dumps({"files": saved}, ensure_ascii=False, indent=2), encoding="utf-8")
    return saved


class App:
    def __init__(self, root, relay, web_host="0.0.0.0", web_port=8799):
        self.root, self.relay = root, relay
        self.dispatch = DoubaoDispatch(relay)
        self.web = ChatGPTWeb(relay)
        self.workflow = self.task = None
        self.files = []
        self.history_items = []
        self.web_jobs = queue.Queue()
        self.web_trust = False
        self.server = None
        self.web_urls = {}
        self.web_host, self.web_port = web_host, web_port
        self.reading_history = set()
        root.title("AI 协同中转")
        root.geometry("1270x760")
        root.minsize(1040, 630)
        root.report_callback_exception = self.error
        root.protocol("WM_DELETE_WINDOW", self.close)
        ttk.Style(root).configure("Title.TLabel", font=("Microsoft YaHei UI", 12, "bold"))
        columns = ttk.Panedwindow(root, orient="horizontal")
        columns.pack(fill="both", expand=True, padx=12, pady=10)
        left, center, right = (ttk.Frame(columns, padding=8) for _ in range(3))
        for frame, weight in ((left, 1), (center, 6), (right, 2)):
            columns.add(frame, weight=weight)
        ttk.Label(left, text="工作流", style="Title.TLabel").pack(anchor="w")
        self.workflow_list = tk.Listbox(left, exportselection=False, width=19)
        self.workflow_list.pack(fill="both", expand=True, pady=8)
        self.workflow_list.bind("<<ListboxSelect>>", self.select_workflow)
        button(left, "新建工作流", lambda: self.configure_workflow(False), fill="x")
        button(left, "编辑工作流", lambda: self.configure_workflow(True), fill="x", pady=4)
        button(left, "导出执行记录 ZIP", self.export, fill="x")

        self.tabs = ttk.Notebook(center)
        self.tabs.pack(fill="both", expand=True)
        transfer, history = ttk.Frame(self.tabs, padding=8), ttk.Frame(self.tabs, padding=8)
        self.tabs.add(transfer, text="中转")
        self.latest = {}
        for side, label in NAMES.items():
            panel = ttk.Frame(self.tabs, padding=8)
            self.tabs.add(panel, text=f"{label} 原文")
            self.latest[side] = ScrolledText(panel, wrap="word", state="disabled")
            self.latest[side].pack(fill="both", expand=True)
        self.tabs.add(history, text="执行记录")
        self.incoming_label = ttk.Label(transfer, text="粘贴完整回复")
        self.incoming_label.pack(anchor="w")
        self.incoming = ScrolledText(transfer, height=8, wrap="word", undo=True)
        self.incoming.pack(fill="both", expand=True, pady=(4, 0))
        self.capture_button = button(transfer, "核对来源并导入回复", self.capture, anchor="e", pady=4)
        self.outgoing_label = ttk.Label(transfer, text="发送草稿")
        self.outgoing_label.pack(anchor="w")
        self.outgoing = ScrolledText(transfer, height=8, wrap="word", undo=True)
        self.outgoing.pack(fill="both", expand=True, pady=4)
        self.attachments = tk.Listbox(transfer, height=3, exportselection=False)
        self.attachments.pack(fill="x")
        self.preview_label = ttk.Label(transfer, text="附件预览 · 暂无附件")
        self.preview_label.pack(anchor="w", pady=(4, 0))
        self.preview_canvas = tk.Canvas(transfer, height=126, highlightthickness=0, background="#f3f3f3")
        self.preview_canvas.pack(fill="x")
        self.preview_scroll = tk.Scrollbar(transfer, orient="horizontal", command=self.preview_canvas.xview)
        self.preview_canvas.configure(xscrollcommand=self.preview_scroll.set)
        self.preview_scroll.pack(fill="x")
        self.preview = tk.Frame(self.preview_canvas, background="#f3f3f3")
        self.preview_canvas.create_window((0, 0), window=self.preview, anchor="nw")
        self.preview.bind("<Configure>",
                          lambda event: self.preview_canvas.configure(scrollregion=self.preview_canvas.bbox("all")))
        self.thumbnails = {}
        file_actions = ttk.Frame(transfer)
        file_actions.pack(fill="x", pady=4)
        self.add_files_button = button(file_actions, "选原始附件", self.add_files, side="left")
        self.remove_file_button = button(file_actions, "移除选择", self.remove_file, side="left", padx=4)
        button(file_actions, "查看附件位置", self.open_file, side="left")
        self.paths_button = button(file_actions, "复制附件路径", self.copy_paths, side="left", padx=4)
        self.gather_button = button(file_actions, "汇总附件到目录", self.gather_files, side="left", padx=4)
        self.save_button = button(file_actions, "保存草稿", self.save_draft, side="right")
        self.manual_copy_button = button(file_actions, "改用手动发送", lambda: self.copy(manual=True), side="right", padx=4)

        self.history = tk.Listbox(history, height=12, exportselection=False)
        self.history.pack(fill="x")
        self.history.bind("<<ListboxSelect>>", self.show_history)
        self.details = ScrolledText(history, wrap="word", state="disabled")
        self.details.pack(fill="both", expand=True, pady=(6, 0))

        ttk.Label(right, text="会话与任务", style="Title.TLabel").pack(anchor="w")
        self.binding = ttk.Label(right, wraplength=240, justify="left")
        self.binding.pack(fill="x", pady=8)
        button(right, "打开绑定的 ChatGPT 会话", self.open_chatgpt, fill="x")
        button(right, "登录专用 ChatGPT 浏览器", self.open_web_profile, fill="x")
        button(right, "打开豆包", self.open_doubao, fill="x", pady=(0, 6))
        self.new_planner = button(right, "开始任务", lambda: self.start("planner"), fill="x")
        self.new_executor = button(right, "开始 豆包 → ChatGPT", lambda: self.start("executor"), fill="x")
        ttk.Separator(right).pack(fill="x", pady=8)
        self.status = ttk.Label(right, wraplength=240, justify="left")
        self.status.pack(fill="x", pady=(0, 7))
        self.copy_button = button(right, "核对目标并复制草稿", self.copy, fill="x")
        self.fill_button = button(right, "复制文本和附件到 ChatGPT", self.fill_chatgpt, fill="x")
        self.sent_button = button(right, "确认已发送", self.confirm_sent_or_enable_auto, fill="x")
        self.unsent_button = button(right, "确认未发送", lambda: self.resolve(False), fill="x")
        self.partial_button = button(right, "登记部分发送并停止", self.record_partial, fill="x")
        self.pause_button = button(right, "暂停", lambda: self.control("pause"), fill="x")
        self.resume_button = button(right, "继续", lambda: self.control("resume"), fill="x")
        self.extend_button = button(right, "延长时限", self.extend, fill="x")
        self.manual_button = button(right, "接管为手动中转", lambda: self.control("manual"), fill="x")
        self.skip_button = button(right, "跳过本轮", lambda: self.control("skip"), fill="x")
        self.accept_button = button(right, "标记验收通过", lambda: self.control("accepted"), fill="x")
        self.stop_button = button(right, "停止本地任务", lambda: self.control("stopped"), fill="x")
        self.notice = ttk.Label(right, wraplength=240, justify="left")
        self.notice.pack(fill="x", pady=(8, 0))
        ttk.Separator(right).pack(fill="x", pady=8)
        ttk.Label(right, text="网页端（手机/iPad 同屏操作）", style="Title.TLabel").pack(anchor="w")
        self.web_label = ttk.Label(right, wraplength=240, justify="left", foreground="#0b6b3a")
        self.web_label.pack(fill="x", pady=4)
        self.web_button = button(right, "在浏览器打开网页端", self.open_web, fill="x")
        self.web_copy_button = button(right, "复制网页端地址", self.copy_web_url, fill="x")
        self.load_workflows()
        self.refresh()
        self.start_server()
        root.after(1000, self.tick)
        root.after(150, self.pump_web)

    def start_server(self):
        if self.web_port is None:
            self.web_label.config(text="网页端已关闭（--no-web）")
            self.web_button.config(state="disabled")
            self.web_copy_button.config(state="disabled")
            return
        try:
            self.server = webui.RelayServer(self, self.relay.directory, self.web_host, self.web_port)
        except OSError as error:
            self.web_label.config(text=f"网页端没起来：{error}\n换端口用 --web-port 启动。")
            self.web_button.config(state="disabled")
            self.web_copy_button.config(state="disabled")
            return
        self.web_label.config(text=f"{self.server.url}\n同一局域网可直接打开，首次访问会记住密钥。")
        self.web_urls = {"lan": self.server.url}
        tail = webui.tailscale_ip()
        if tail:
            self.web_urls["tail"] = f"http://{tail}:{self.server.port}/?k={self.server.token}"
        lines = [f"局域网 {self.web_urls['lan']}"]
        lines.append(f"Tailscale {self.web_urls['tail']}" if tail else
                     "Tailscale 没登录，登录并重启本工具后这里会显示外网地址")
        self.web_label.config(text="\n".join(lines))

    def web_state(self):
        task = self.task or {}
        state = task.get("state")
        draft = task.get("draft") or {}
        filling = state == "web_running" and draft.get("web_mode") == "fill"
        files = [{
            "name": item["name"], "sha256": item["sha256"], "size": item["size"],
            "image": Path(item["name"]).suffix.lower() in IMAGE_SUFFIXES,
            "url": f"/file/{item['sha256']}/{quote(item['name'])}",
        } for item in self.files]
        widgets = {
            "copy": self.copy_button, "fill": self.fill_button, "sent": self.sent_button,
            "unsent": self.unsent_button, "partial": self.partial_button, "pause": self.pause_button,
            "resume": self.resume_button, "extend": self.extend_button, "manual": self.manual_button,
            "skip": self.skip_button, "accept": self.accept_button, "stop": self.stop_button,
            "save": self.save_button, "gather": self.gather_button,
            "planner": self.new_planner, "executor": self.new_executor,
            "capture": self.capture_button,
        }
        labels = {key: widget.cget("text") for key, widget in widgets.items()}
        def clip(text, limit):
            text = text or ""
            return text if len(text) <= limit else text[:limit] + "\n…（已截断，完整内容在桌面端看）"

        history = []
        for event in self.history_items[:120]:
            data = event["data"]
            history.append({
                "at": datetime.fromtimestamp(event["at"]).strftime("%m-%d %H:%M"),
                "task": event["task"][:8], "round": data.get("round"),
                "title": event_title(event), "detail": clip(self.history_text(event), 1500),
            })
            if len(history) >= 30:
                break
        latest = {}
        for side, widget in self.latest.items():
            latest[side] = clip(widget.get("1.0", "end-1c"), 4000)
        config = task.get("config") if state and state not in TERMINAL else self.workflow
        buttons = {key: str(widget.cget("state")) == "normal" for key, widget in widgets.items()}
        buttons["send"] = bool(state == "draft" and draft.get("target") == "planner"
                               and ((draft.get("text") or "").strip() or self.files))
        buttons["sendcli"] = bool(state == "draft" and draft.get("target") == "executor"
                                  and draft.get("kind") == "work" and (config or {}).get("cli"))
        labels["send"] = "填入并自动发送"
        labels["sendcli"] = "发送到豆包"
        return {
            "ok": True,
            "workflows": [{"id": item["id"], "name": item["name"]} for item in self.workflows],
            "workflow": ({"id": self.workflow["id"], "name": self.workflow["name"],
                          "mode": self.workflow.get("mode"), "chatgpt": self.workflow.get("chatgpt"),
                          "doubao": self.workflow.get("doubao")} if self.workflow else None),
            "task": ({"id": task["id"], "round": task.get("round"), "state": state} if task else None),
            "state": state, "state_text": "填充 ChatGPT 网页" if filling else STATES.get(state, "暂无任务"),
            "binding": self.binding.cget("text"), "status": self.status.cget("text"),
            "notice": self.notice.cget("text"),
            "config": ({"chatgpt": config.get("chatgpt"), "doubao": config.get("doubao")} if config else None),
            "draft": {"target": draft.get("target"), "kind": draft.get("kind"),
                      "text": self.outgoing.get("1.0", "end-1c"), "files": files,
                      "approval": bool(draft.get("approval"))},
            "incoming": {"text": self.incoming.get("1.0", "end-1c"),
                         "enabled": str(self.incoming.cget("state")) == "normal"},
            "buttons": buttons,
            "labels": labels, "history": history, "latest": latest,
        }

    def web_file(self, sha, name):
        if not re.fullmatch(r"[0-9a-f]{64}", sha or ""):
            raise ValueError("附件哈希不合法")
        if not name or name != Path(name).name:
            raise ValueError("附件名不合法")
        return self.relay.file_path({"sha256": sha, "name": name})

    def open_web(self):
        if self.server:
            webbrowser.open(self.server.local_url)

    def copy_web_url(self):
        if not self.server:
            raise ValueError("网页端没有启动")
        self.root.clipboard_clear()
        self.root.clipboard_append((self.web_urls or {}).get("tail") or self.server.url)

    def pump_web(self):
        while True:
            try:
                job = self.web_jobs.get_nowait()
            except queue.Empty:
                break
            try:
                with self.trusted():
                    result = self.execute(job["cmd"], job["payload"])
                job["result"] = {"ok": True, "data": result, "state": self.web_state()}
            except Exception as error:
                job["result"] = {"ok": False, "error": str(error) or error.__class__.__name__,
                                 "state": self.web_state()}
            finally:
                job["event"].set()
        self.root.after(150, self.pump_web)

    def command(self, cmd, payload):
        job = {"cmd": cmd, "payload": payload or {}, "event": threading.Event(), "result": None}
        self.web_jobs.put(job)
        if not job["event"].wait(45):
            raise TimeoutError("桌面端 45 秒没有响应，可能被弹窗挡住或正在忙。")
        return job["result"]

    @contextmanager
    def trusted(self):
        previous = self.web_trust
        self.web_trust = True
        try:
            yield
        finally:
            self.web_trust = previous

    def ask(self, title, message):
        if self.web_trust:
            return True
        return messagebox.askyesno(title, message, parent=self.root)

    def execute(self, cmd, payload):
        if cmd == "state":
            return None
        self.sync_task()
        if cmd == "select":
            return self.web_select(payload.get("id"))
        if cmd == "draft":
            return self.web_draft(payload.get("text", ""))
        if cmd == "upload":
            return self.web_upload(payload)
        if cmd == "remove":
            return self.web_remove(payload.get("sha256"))
        if cmd == "capture":
            return self.web_capture(payload.get("text", ""))
        if cmd == "copy":
            self.copy()
            return None
        if cmd == "fill":
            self.fill_chatgpt()
            return None
        if cmd == "send":
            self.web_send()
            return None
        if cmd == "sendcli":
            self.web_send_cli()
            return None
        if cmd == "enablecli":
            self.web_enable_cli()
            return None
        if cmd == "resolve":
            self.resolve(bool(payload.get("sent")), enable_auto=bool(payload.get("enable_auto", False)))
            return None
        if cmd == "control":
            self.control(str(payload.get("action")))
            return None
        if cmd == "partial":
            self.record_partial()
            return None
        if cmd == "extend":
            self.extend(int(payload.get("minutes") or 0) or None)
            return None
        if cmd == "start":
            self.start(str(payload.get("source")), goal=payload.get("goal"))
            return None
        if cmd == "save":
            self.save_draft()
            return None
        if cmd == "gather":
            self.gather_files()
            return None
        if cmd == "export":
            return self.web_export()
        raise ValueError(f"网页端不认识这个操作：{cmd}")

    def web_select(self, identifier):
        self.workflows = self.relay.workflows()
        match = next((item for item in self.workflows if item["id"] == identifier), None)
        if not match:
            raise ValueError("没有这个工作流")
        self.workflow = match
        self.workflow_list.selection_clear(0, "end")
        for index, item in enumerate(self.workflows):
            if item["id"] == identifier:
                self.workflow_list.selection_set(index)
        self.refresh()
        return None

    def web_draft(self, text):
        task = self.task or {}
        if not task or task.get("state") != "draft":
            raise ValueError("只有「草稿待确认」时才能改正文")
        self.set_text(self.outgoing, text, True)
        self.files = list((task.get("draft") or {}).get("files") or [])
        self.save_draft()
        return None

    def web_send(self):
        task = self.actual_task()
        if task["state"] != "draft":
            raise ValueError("只有「草稿待确认」时才能直接发送")
        draft = task["draft"]
        if draft["target"] != "planner":
            raise ValueError("当前草稿不是发给 ChatGPT 的")
        if not (draft.get("text") or "").strip() and not draft.get("files"):
            raise ValueError("草稿是空的")
        self.web.send(self.save_draft(refresh=False), force=True)
        self.refresh()

    def web_send_cli(self):
        task = self.actual_task()
        if task["state"] != "draft":
            raise ValueError("只有「草稿待确认」时才能发送")
        draft = task["draft"]
        if draft["target"] != "executor":
            raise ValueError("当前草稿不是发给豆包的")
        if draft["kind"] != "work":
            raise ValueError("这条草稿不是执行任务，不能交给豆包 CLI")
        cli = task["config"].get("cli")
        if not cli:
            raise ValueError("此工作流没有配置豆包 CLI，不能从网页直接发送")
        if task.get("cli_disabled"):
            self.task = self.relay.enable_cli(task)
        self.dispatch.dispatch(self.save_draft(refresh=False))
        self.refresh()

    def web_enable_cli(self):
        task = self.actual_task()
        self.relay.enable_cli(task)
        self.refresh()

    def web_export(self):
        if not self.workflow:
            raise ValueError("先选一个工作流")
        handle, name = tempfile.mkstemp(suffix=".zip")
        os.close(handle)
        path = Path(name)
        try:
            self.relay.export_workflow(self.workflow, path)
            data = path.read_bytes()
        finally:
            path.unlink(missing_ok=True)
        return {"name": f"{self.workflow['name']}-执行记录.zip",
                "data": base64.b64encode(data).decode("ascii")}

    def web_upload(self, payload):
        task = self.actual_task()
        if task.get("state") != "draft":
            raise ValueError("只有草稿阶段才能加附件")
        name = Path(str(payload.get("name") or "upload.bin")).name
        try:
            data = base64.b64decode(str(payload.get("data") or ""), validate=True)
        except (ValueError, TypeError):
            raise ValueError("上传内容不是有效的 base64")
        if not data:
            raise ValueError("上传内容为空")
        if len(data) > 50 * 1024 * 1024:
            raise ValueError("单个附件不能超过 50 MiB")
        if len(self.files) >= MAX_FILES:
            raise ValueError(f"一条消息最多 {MAX_FILES} 个附件")
        handle, tmp_path = tempfile.mkstemp(suffix=Path(name).suffix)
        os.close(handle)
        temp = Path(tmp_path)
        try:
            temp.write_bytes(data)
            roots = list(task["config"].get("roots") or [])
            if cli := task["config"].get("cli"):
                roots.append(cli["project"])
            item = self.relay.cache_file(temp, roots, approved_path=temp)
        finally:
            temp.unlink(missing_ok=True)
        if not item:
            raise ValueError("附件没有缓存成功")
        known = {entry["sha256"] for entry in self.files}
        if item["sha256"] in known:
            return None
        self.files.append(item)
        self.save_draft()
        return None

    def web_remove(self, sha):
        task = self.task or {}
        if task.get("state") != "draft":
            raise ValueError("只有草稿阶段才能移除附件")
        self.files = [item for item in self.files if item["sha256"] != sha]
        self.save_draft()
        return None

    def web_capture(self, text):
        task = self.actual_task()
        side = WAITING.get(task["state"])
        if not side:
            raise ValueError("现在不是导入回复的阶段")
        if not text.strip():
            raise ValueError("回复正文是空的")
        self.set_text(self.incoming, text, True)
        self.relay.capture(task, text, side)
        self.set_text(self.incoming, "", True)
        self.refresh()
        return None

    def error(self, error_type, error, traceback):
        messagebox.showerror("操作未完成", str(error), parent=self.root)
        self.refresh()

    def load_workflows(self, selected=None):
        self.workflows = self.relay.workflows()
        self.workflow_list.delete(0, "end")
        for index, workflow in enumerate(self.workflows):
            self.workflow_list.insert("end", workflow["name"])
            if workflow["id"] == selected:
                self.workflow_list.selection_set(index)
        if self.workflows and not self.workflow_list.curselection():
            self.workflow_list.selection_set(0)
        self.select_workflow()

    def configure_workflow(self, edit):
        if edit and not self.workflow:
            return
        dialog = WorkflowDialog(self.root, self.workflow if edit else {}, self.relay.save_workflow)
        if dialog.result:
            self.load_workflows(dialog.result)

    def select_workflow(self, event=None):
        indexes = self.workflow_list.curselection()
        selected = self.workflows[indexes[0]] if indexes else None
        if selected != self.workflow:
            self.set_text(self.incoming, "", True)
        self.workflow = selected
        self.refresh()

    def set_text(self, widget, value, editable):
        widget.configure(state="normal")
        widget.delete("1.0", "end")
        widget.insert("1.0", value)
        widget.edit_reset()
        widget.configure(state="normal" if editable else "disabled")

    def tick(self):
        try:
            changed = False
            setup_status = self.web.poll_setup()
            if setup_status:
                messagebox.showerror("浏览器未打开", "请检查 Chrome 安装和专用窗口状态", parent=self.root)
            self.web.poll_idle()
            for task in self.relay.active_tasks():
                if task["state"] == "cli_running":
                    updated = self.dispatch.poll(task)
                    draft = updated.get("draft") or {}
                    if (updated["state"] == "draft" and draft.get("target") == "planner" and not draft.get("warnings")
                            and updated["config"].get("chatgpt_after_cli")):
                        try:
                            updated = self.web.send(updated)
                        except (OSError, ValueError) as error:
                            updated = self.relay.defer_web(updated, str(error))
                elif task["state"] == "web_running":
                    updated = self.web.poll(task)
                else:
                    updated = self.relay.expire(task)
                changed |= self.workflow is not None and task["config"]["id"] == self.workflow["id"] and updated != task
                if updated["config"] != task["config"]:
                    self.reload_current_workflow()
            if changed:
                self.refresh()
        finally:
            self.root.after(1000 if self.dispatch.processes or self.web.process else 5000, self.tick)

    def reload_current_workflow(self):
        self.workflows = self.relay.workflows()
        if self.workflow:
            self.workflow = next(item for item in self.workflows if item["id"] == self.workflow["id"])

    def refresh(self, *, keep_draft=False):
        tasks = self.relay.get_tasks(self.workflow["id"]) if self.workflow else []
        self.task = self.relay.expire(tasks[0]) if tasks else None
        task = self.task or {}
        state = task.get("state")
        draft = task.get("draft") or {}
        config = task.get("config") if state and state not in TERMINAL else self.workflow
        mode = task.get("mode") if state and state not in TERMINAL else (config or {}).get("mode")
        cli = (config or {}).get("cli") if state in TERMINAL or not task.get("cli_disabled") else None
        reading = task.get("id") in self.reading_history and state in {"executing", "planning", "reviewing"}
        retry_history = state == "executing" and task.get("history_import") and not reading
        retry_chatgpt = ((state == "planning" and task.get("chatgpt_import"))
                         or state == "reviewing") and not reading
        auto_web = draft.get("target") == "planner" and (config or {}).get("chatgpt_auto", True)
        auto_cli = cli and draft.get("kind") == "work"
        filling = state == "web_running" and draft.get("web_mode") == "fill"
        backend = " · 豆包 CLI" if cli else ""
        self.binding.config(text=(f"{config['name']}\n豆包会话 · {config['doubao']}\n{MODES[mode]}{backend}"
                                  if config else "新建工作流以保存两端会话。"))
        reason = task.get("reason", "")
        if reading:
            reason = ("正在读取 ChatGPT 最新回复和图片…" if state == "planning"
                      else "正在读取 ChatGPT 审阅回复和图片…" if state == "reviewing"
                      else "正在读取已绑定豆包会话的最新回复和图片…")
        state_text = "填充 ChatGPT 网页" if filling else STATES.get(state, "暂无任务")
        self.status.config(text=(f"{state_text} · 第 {task['round']} 轮\n任务 {task['id']}\n{reason}".rstrip()
                                 if task else "暂无任务"))
        incoming = WAITING.get(state) if not reading else None
        self.incoming_label.config(text=f"{NAMES[incoming]}完整回复" if incoming else "原始回复")
        self.incoming.configure(state="normal" if incoming else "disabled")
        if incoming == "executor" and task.get("cli_received") and not self.incoming.get("1.0", "end-1c").strip():
            self.set_text(self.incoming, task["cli_received"]["raw"], True)
        self.outgoing_label.config(text=f"发送草稿 · {NAMES[draft['target']]}" if draft else "发送草稿")
        if not keep_draft:
            self.set_text(self.outgoing, draft.get("text", ""), state == "draft")
            self.files = list(draft.get("files", []))
        self.show_files()
        owns_process = bool(task and task["id"] in self.dispatch.processes)
        owns_web = bool(task and task["id"] == self.web.task_id)
        needs_takeover = state == "cli_unknown" or (state == "cli_running" and not owns_process)
        can_switch = bool(task) and state != "pending" and self.relay.can_enable_auto(task)
        enabled = {
            self.new_planner: self.workflow and (not state or state in TERMINAL or retry_chatgpt),
            self.new_executor: retry_history or (self.workflow and (mode == "manual" or (cli or {}).get("session"))
                                                 and (not state or state in TERMINAL)),
            self.capture_button: incoming, self.copy_button: state == "draft",
            self.fill_button: bool(state in {"draft", "pending"} and draft.get("target") == "planner"
                                  and (draft.get("text", "").strip() or draft.get("files"))),
            self.manual_copy_button: state == "draft" and (auto_web or auto_cli),
            self.save_button: state == "draft", self.add_files_button: state == "draft",
            self.remove_file_button: state == "draft",
            self.gather_button: bool(self.files),
            self.sent_button: state == "pending" or can_switch, self.unsent_button: state == "pending",
            self.partial_button: state == "pending",
            self.pause_button: bool(state and state not in TERMINAL | {"pending", "paused", "cli_running", "cli_unknown", "web_running"}),
            self.resume_button: state == "paused" or needs_takeover, self.manual_button: state == "paused" and mode == "guided",
            self.extend_button: state == "paused" and self.relay.timeout(task, include_paused=True),
            self.skip_button: state == "executing",
            self.accept_button: bool(state and state not in TERMINAL | {"pending", "cli_running", "cli_unknown", "web_running"}),
            self.stop_button: owns_process or bool(state and state not in TERMINAL | {"pending", "cli_running"}),
        }
        for control, active in enabled.items():
            control.configure(state="normal" if active else "disabled")
        self.new_planner.config(text="正在读取 ChatGPT 最新回复…" if reading and state == "planning" else
                                "重新读取 ChatGPT 最新回复" if retry_chatgpt and state == "planning" else
                                "正在读取 ChatGPT 审阅回复…" if reading and state == "reviewing" else
                                "读取 ChatGPT 审阅回复" if retry_chatgpt else
                                "输入初始目标" if mode != "manual" else "开始 ChatGPT → 豆包")
        self.new_executor.config(text="重新读取豆包最新回复" if retry_history else "开始 豆包 → ChatGPT")
        self.copy_button.config(text="确认并发送至 ChatGPT" if auto_web else
                                "确认并发送至豆包 CLI" if auto_cli else "核对目标并复制草稿")
        self.sent_button.config(text="启用后续自动投递" if can_switch else "确认已发送")
        self.resume_button.config(text="核对后接管豆包结果" if needs_takeover else "继续")
        self.stop_button.config(text="停止豆包 CLI" if owns_process else
                                "中止填充并关闭窗口" if filling else
                               "中止网页投递" if owns_web else
                                "核对网页投递" if state == "web_running" else "停止本地任务")
        notice = "在目标会话中粘贴草稿、选择附件并发送，然后回到这里登记结果。"
        if state == "pending":
            notice = ("正文和附件已填入专用 Chrome，请核对后手动点发送，再回来点「确认已发送」；不要提前关闭窗口。"
                      if draft.get("web_mode") == "fill" else
                      "请检查已绑定会话中的正文和附件。结果不确定时保留此状态。")
        elif state in {"cli_running", "cli_unknown"}:
            notice = ("等待豆包 CLI 返回终态。" if owns_process else "请先在豆包中核对任务状态。")
            if draft:
                notice += f"\n本地日志 {self.relay.cli_logs(task)}"
        elif state == "web_running":
            notice = ("正在把正文和附件填入专用 Chrome，不会自动发送。完成后请在网页确认并手动发送。"
                      if filling else
                      "正在核对 ChatGPT 会话、上传附件和确认发送。" if owns_web else "请核对上一轮网页投递是否送达。")
        elif state == "draft" and auto_web:
            notice = "确认后由专用 Chrome 投递所选正文与附件。首次使用请先登录专用浏览器。"
        elif state == "reviewing":
            notice = ("正在从专用 Chrome 读取 ChatGPT 审阅回复和图片，读回后自动生成下一轮草稿。"
                      if reading else
                      "可点「读取 ChatGPT 审阅回复」自动取回最新回复；读不到时复制回复并点「核对来源并导入回复」。")
        elif state in {"planning", "reviewing", "draft"} and cli and config.get("chatgpt_after_cli"):
            notice = "确认发给豆包 CLI 后，执行回执和附件会自动发到 ChatGPT。"
        self.notice.configure(text=notice)
        self.history_items = []
        self.history.delete(0, "end")
        self.set_text(self.details, "", False)
        for entry in tasks:
            for event in reversed(self.relay.events(entry["id"])):
                details = event["data"]
                moment = datetime.fromtimestamp(event["at"]).strftime("%m-%d %H:%M:%S")
                self.history_items.append(event)
                self.history.insert("end", f"{moment} · {entry['id'][:8]} · 第 {details['round']} 轮 · {event_title(event)}")
        for side, widget in self.latest.items():
            latest = next((event for event in self.history_items
                           if event["data"].get("source") == side and "raw" in event["data"]), None)
            self.set_text(widget, self.history_text(latest) if latest else "", False)

    def sync_task(self):
        if not self.workflow:
            return
        tasks = self.relay.get_tasks(self.workflow["id"])
        latest = self.relay.expire(tasks[0]) if tasks else None
        if latest and (not self.task or latest["id"] != self.task["id"]
                       or latest["revision"] != self.task["revision"]):
            self.task = latest

    def actual_task(self):
        self.sync_task()
        current = self.task
        if not current:
            raise ValueError("请先开始任务")
        checked = self.relay.expire(current)
        if checked != current:
            self.refresh()
            raise ValueError(checked["reason"])
        return current

    def start(self, source, goal=None):
        task = self.task or {}
        reread = bool(source == "planner" and task.get("state") == "reviewing")
        if source == "planner" and not reread and self.workflow["mode"] == "guided" and goal is None:
            goal = simpledialog.askstring("初始目标", "输入 ChatGPT 需要规划和验收的目标", parent=self.root)
            if not goal:
                return
        retry = ((source == "executor" and task.get("history_import") and task["state"] == "executing")
                 or (source == "planner" and task.get("chatgpt_import") and task["state"] == "planning"))
        task = self.actual_task() if retry or reread else self.relay.start(self.workflow, goal or "", source)
        if source == "executor" and task.get("history_import"):
            self.read_history(task)
        elif source == "planner" and (reread or (task.get("chatgpt_import") and task["state"] == "planning")):
            self.read_chatgpt_history(task)
        if not reread:
            self.set_text(self.incoming, "", True)
        self.tabs.select(0)
        self.refresh()

    def read_history(self, task):
        task_id = task["id"]
        if task_id in self.reading_history:
            return
        self.reading_history.add(task_id)
        result = queue.Queue(1)

        def read():
            try:
                result.put((self.relay.read_doubao_history(task["config"]), ""))
            except Exception as error:
                result.put((None, str(error) or "读取豆包最新回复失败"))

        def finish():
            try:
                payload, reason = result.get_nowait()
            except queue.Empty:
                self.root.after(150, finish)
                return
            self.reading_history.remove(task_id)
            current = self.relay.expire(self.relay.get_task(task_id))
            if current["revision"] == task["revision"]:
                if payload is None:
                    self.relay.defer_history(current, reason)
                else:
                    raw, images = payload
                    self.relay.capture(current, raw, "executor", history=images)
            if self.workflow and current["config"]["id"] == self.workflow["id"]:
                self.refresh()

        threading.Thread(target=read, daemon=True).start()
        self.root.after(150, finish)

    def read_chatgpt_history(self, task):
        task_id = task["id"]
        if task_id in self.reading_history:
            return
        self.reading_history.add(task_id)
        result = queue.Queue(1)

        def read():
            try:
                role = "assistant" if task["state"] == "reviewing" else None
                payload, history = self.web.read(task["config"], role)
                result.put((payload, history, ""))
            except Exception as error:
                result.put((None, None, str(error) or "读取 ChatGPT 最新回复失败"))

        def finish():
            try:
                payload, history, reason = result.get_nowait()
            except queue.Empty:
                self.root.after(150, finish)
                return
            self.reading_history.discard(task_id)
            current = self.relay.expire(self.relay.get_task(task_id))
            if current["revision"] == task["revision"] and current["state"] in {"planning", "reviewing"}:
                if payload is None:
                    self.relay.planner_history_problem(current, reason)
                else:
                    self.relay.capture(current, payload, "planner", history=history)
            if self.workflow and current["config"]["id"] == self.workflow["id"]:
                self.refresh()

        threading.Thread(target=read, daemon=True).start()
        self.root.after(150, finish)

    def identify(self, task, side):
        return task["config"]["chatgpt"] if side == "planner" else task["config"]["doubao"]

    def capture(self):
        task = self.actual_task()
        side = WAITING[task["state"]]
        raw = self.incoming.get("1.0", "end-1c")
        if not raw.strip():
            raise ValueError("请粘贴完整回复")
        if messagebox.askyesno("核对回复来源", f"确认这是以下会话的当前完整回复？\n{self.identify(task, side)}"):
            updated = self.relay.capture(self.actual_task(), raw, side)
            if updated["state"] != "paused":
                self.set_text(self.incoming, "", True)
            self.refresh()

    def save_draft(self, refresh=True):
        for attempt in (0, 1):
            try:
                task = self.relay.save_draft(self.actual_task(), self.outgoing.get("1.0", "end-1c"), self.files)
                break
            except ValueError as error:
                if attempt or "记录已变化" not in str(error):
                    raise
                self.sync_task()
        if refresh:
            self.refresh()
        return task

    def copy(self, manual=False):
        task = self.actual_task()
        prepared = task["draft"]
        cli = task["config"].get("cli")
        if not manual and cli and prepared["kind"] == "work" and not task.get("cli_disabled"):
            return self.send_cli(task, cli)
        if not manual and prepared["target"] == "executor" and cli and task.get("cli_disabled"):
            raise ValueError("豆包 CLI 已停用，请用网页端「发送到豆包」自动恢复，或点「改用手动发送」走复制粘贴。")
        if not manual and prepared["target"] == "planner" and task["config"].get("chatgpt_auto", True):
            if self.ask(
                "确认发送至 ChatGPT",
                f"{task['config']['chatgpt']}\n将自动发送当前草稿和 {len(self.files)} 件已选附件。",
            ):
                self.web.send(self.save_draft(refresh=False))
                self.refresh()
            return
        target = self.identify(task, prepared["target"])
        risk = "\n本轮标记了人工授权。请确认有权执行草稿中列出的操作。" if prepared["approval"] else ""
        if not self.ask(
            "核对中转草稿", f"目标为 {NAMES[prepared['target']]}\n{target}\n"
            f"请检查正文和 {len(self.files)} 个已选附件。确认后复制正文。{risk}",
        ):
            return
        updated = self.relay.copy_ready(self.save_draft(refresh=False))
        if updated["state"] == "pending":
            self.root.clipboard_clear()
            if updated["draft"]["text"]:
                self.root.clipboard_append(updated["draft"]["text"])
        self.refresh()

    def fill_chatgpt(self):
        task = self.actual_task()
        draft = task["draft"]
        if draft["target"] != "planner":
            if self.web_trust:
                raise ValueError("只有目标为 ChatGPT 的草稿才能填入网页")
            messagebox.showinfo("填入 ChatGPT", "只有目标为 ChatGPT 的草稿才能填入网页。", parent=self.root)
            return
        extra = ("\n当前任务处于「发送结果待核对」，填入不会清除该状态；"
                 "如果上一轮可能已经发过，请自己确认不要重复提交。" if task["state"] == "pending" else "")
        if not self.ask(
            "填入 ChatGPT（不发送）",
            f"{task['config']['chatgpt']}\n将在专用 Chrome 中填入当前正文和 {len(self.files)} 个附件，"
            f"不会自动点发送。请在网页核对后自行发送，再回到这里点「确认已发送」。{extra}",
        ):
            return
        try:
            if task["state"] == "draft":
                task = self.save_draft(refresh=False)
            self.web.fill(task)
        except ValueError as error:
            if self.web_trust:
                raise
            messagebox.showwarning("填入 ChatGPT", str(error), parent=self.root)
        self.refresh()

    def send_cli(self, task, cli):
        identity = cli["session"] or "新建会话，首次成功后绑定"
        risk = "\n此任务标记为需要授权，请核对具体操作。" if task["draft"]["approval"] else ""
        followup = "\n豆包完成后将自动把审阅草稿及交付附件发送到 ChatGPT。" if task["config"].get("chatgpt_after_cli") else ""
        if not self.ask(
            "确认发送至豆包 CLI",
            f"会话 · {task['config']['doubao']}\n{identity}\n项目目录 · {cli['project']}\n"
            f"将发送当前草稿和 {len(self.files)} 件已选文件。{risk}{followup}",
        ):
            return
        self.dispatch.dispatch(self.save_draft(refresh=False))
        self.refresh()

    def resolve(self, sent, enable_auto=None):
        task = self.actual_task()
        draft = task["draft"]
        target = self.identify(task, draft["target"])
        if sent and self.relay.can_enable_auto(task) and enable_auto is None:
            choice = ConfirmSentDialog(self.root, target, task["config"].get("cli")).result
            if choice is None:
                return
            enable_auto = choice
        else:
            question = "正文及全部附件都已在该会话发送？" if sent else "已检查该会话，确认正文和附件都未发送？"
            if not self.ask("核对发送结果", f"{question}\n{target}"):
                return
        self.relay.resolve(task, sent, enable_auto=bool(enable_auto))
        if enable_auto:
            self.reload_current_workflow()
        self.refresh()

    def confirm_sent_or_enable_auto(self):
        task = self.actual_task()
        if task["state"] == "pending":
            return self.resolve(True)
        if messagebox.askyesno("启用后续自动投递", auto_delivery_detail(task["config"].get("cli")), parent=self.root):
            self.relay.enable_auto_delivery(task)
            self.reload_current_workflow()
            self.refresh(keep_draft=task["state"] == "draft")

    def control(self, action):
        if self.task and self.task["state"] == "web_running" and action == "stopped":
            filling = (self.task.get("draft") or {}).get("web_mode") == "fill"
            if self.ask("中止或核对网页投递",
                        "确认关闭填充窗口并核对目标会话中的正文和附件？" if filling else
                        "确认结束本地投递并核对目标会话中的正文和附件？"):
                self.web.cancel(self.actual_task(), "填充已中止，请核对 ChatGPT 网页里是否已有草稿" if filling else
                                "网页投递已中止或未恢复，请在 ChatGPT 核对是否送达")
                self.refresh()
            return
        if self.task and self.task["state"] in {"cli_running", "cli_unknown"}:
            if action == "resume":
                if self.task["id"] in self.dispatch.processes:
                    raise ValueError("请先停止正在运行的豆包 CLI")
                if self.ask("接管豆包结果", "确认已在豆包核对该任务，不确定的发送记录将保留。继续？"):
                    self.dispatch.takeover(self.actual_task())
                    self.refresh()
                return
            if action == "stopped" and self.task["id"] in self.dispatch.processes:
                if self.ask("停止豆包 CLI", "中止当前本地 CLI 进程？如有远端执行，请到豆包核对。"):
                    self.dispatch.cancel(self.actual_task(), "用户已停止豆包 CLI")
                    self.refresh()
                return
        labels = {
            "manual": "接管后由你决定如何处理协议异常，后续回复将按原文生成草稿。继续？",
            "accepted": "确认本轮已验收通过？",
            "stopped": "停止本地任务？远端任务请在对应应用中处理。",
            "skip": "确认跳过本轮执行结果并准备审阅说明？",
        }
        if action in labels and not self.ask("确认任务操作", labels[action]):
            return
        task = self.task if action in {"accepted", "stopped"} else self.actual_task()
        self.relay.control(task, action)
        self.refresh()

    def record_partial(self):
        if self.ask("核对发送结果", "确认只有部分正文或附件送达，登记并停止此本地任务？"):
            self.relay.record_partial(self.actual_task())
            self.refresh()

    def extend(self, minutes=None):
        if minutes is None:
            minutes = simpledialog.askinteger("延长时限", "从现在起至少保留多少分钟？", minvalue=1,
                                              maxvalue=10080, parent=self.root)
        if minutes is not None:
            self.relay.extend(self.actual_task(), minutes)
            self.refresh()

    def add_files(self):
        task = self.actual_task()
        roots = list(task["config"]["roots"])
        if cli := task["config"].get("cli"):
            roots.append(cli["project"])
        picker = {"initialdir": roots[0]} if roots else {}
        paths = filedialog.askopenfilenames(parent=self.root, **picker)
        failures = []
        previous_count = len(self.files)
        known = {item["sha256"] for item in self.files}
        for path in paths:
            if len(self.files) >= MAX_FILES:
                failures.append(f"一条消息最多 {MAX_FILES} 个附件")
                break
            try:
                try:
                    item = self.relay.cache_file(path, roots)
                except AttachmentOutsideRoots as error:
                    if not messagebox.askyesno(
                        "仅为当前草稿添加文件",
                        f"所选文件在授权目录外：\n{error.path}\n\n"
                        "允许将这一个文件添加到当前草稿？发送前仍可预览和移除。",
                        parent=self.root,
                    ):
                        continue
                    item = self.relay.cache_file(path, roots, approved_path=error.path)
                if item["sha256"] not in known:
                    self.files.append(item)
                    known.add(item["sha256"])
            except (OSError, ValueError) as error:
                failures.append(f"{Path(path).name} · {error}")
        if len(self.files) != previous_count:
            self.save_draft()
        if failures:
            messagebox.showwarning("部分附件未添加", "\n".join(failures))

    def show_files(self):
        self.attachments.delete(0, "end")
        for item in self.files:
            self.attachments.insert("end", f"{item['name']} · {item['size']:,} 字节 · {item['sha256'][:12]}")
        self.paths_button.config(state="normal" if self.files else "disabled")
        self.gather_button.config(state="normal" if self.files else "disabled")
        try:
            self.render_previews()
        except Exception:
            for child in self.preview.winfo_children():
                child.destroy()
            self.preview_label.config(text="附件预览暂不可用，可点「查看附件位置」")

    def render_previews(self):
        for child in self.preview.winfo_children():
            child.destroy()
        self.preview_label.config(text=(f"附件预览 · {len(self.files)} 项，点缩略图打开原图"
                                        if self.files else "附件预览 · 暂无附件"))
        width = 0
        for item in self.files:
            try:
                path = self.relay.file_path(item)
            except ValueError:
                continue
            tile = tk.Frame(self.preview, background="#ffffff", bd=1, relief="solid")
            tile.pack(side="left", padx=4, pady=4)
            photo = None
            if Image is not None and Path(item["name"]).suffix.lower() in IMAGE_SUFFIXES:
                photo = self.thumbnails.get(item["sha256"])
                if photo is None:
                    try:
                        with Image.open(path) as picture:
                            picture.thumbnail((88, 88))
                            photo = ImageTk.PhotoImage(picture)
                    except (OSError, ValueError):
                        photo = None
                    else:
                        self.thumbnails[item["sha256"]] = photo
                        while len(self.thumbnails) > 64:
                            self.thumbnails.pop(next(iter(self.thumbnails)))
            if photo is not None:
                label = tk.Label(tile, image=photo, background="#ffffff")
            else:
                extension = Path(item["name"]).suffix.lstrip(".").upper() or "FILE"
                label = tk.Label(tile, text=extension, width=10, height=3, background="#ffffff",
                                 font=("Segoe UI", 10, "bold"))
            label.pack()
            caption = tk.Label(tile, text=item["name"], wraplength=92, justify="center",
                               background="#ffffff", font=("Segoe UI", 7))
            caption.pack()
            for widget in (tile, label, caption):
                widget.bind("<Button-1>", lambda event, target=path: self.open_path(target))
            width += 112
        self.preview_canvas.configure(scrollregion=(0, 0, max(width, 1), 126))

    def open_path(self, path):
        try:
            os.startfile(path)
        except OSError as error:
            messagebox.showwarning("打开附件", str(error), parent=self.root)

    def remove_file(self):
        indexes = self.attachments.curselection()
        if indexes:
            self.files.pop(indexes[0])
            self.show_files()

    def open_file(self):
        indexes = self.attachments.curselection()
        if indexes:
            os.startfile(self.relay.file_path(self.files[indexes[0]]).parent)

    def copy_paths(self):
        if not self.files:
            return
        for item in self.files:
            self.relay.check_file(item)
        text = " ".join(f'"{self.relay.file_path(item)}"' for item in self.files)
        self.root.clipboard_clear()
        self.root.clipboard_append(text)

    def gift_folder(self):
        name = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', '-', (self.workflow or {}).get("name") or "草稿").strip(" .-")
        seq = (self.task or {}).get("seq") or 0
        return self.relay.directory / "handout" / f"{name or '草稿'}-r{seq}"

    def gather_files(self):
        if not self.files:
            messagebox.showwarning("汇总附件", "当前草稿还没有附件。", parent=self.root)
            return
        try:
            saved = export_attachments(self.gift_folder(), self.files, self.relay.file_path)
        except (OSError, ValueError) as error:
            messagebox.showwarning("汇总附件", str(error), parent=self.root)
            return
        self.open_path(str(self.gift_folder()))
        self.notice.configure(text=f"已汇总 {len(saved)} 个附件到 {self.gift_folder()}，可直接整批拖进 ChatGPT。")

    def show_history(self, event):
        indexes = self.history.curselection()
        if indexes:
            self.set_text(self.details, self.history_text(self.history_items[indexes[0]]), False)

    def history_text(self, record):
        data = record["data"]
        moment = datetime.fromtimestamp(record["at"]).strftime("%Y-%m-%d %H:%M:%S")
        side = NAMES.get(data.get("source") or data.get("target"), "")
        label = event_title(record)
        detail = f"{moment}  {label}  {side}\n任务 {record['task']}"
        raw = data.get("raw") or data.get("text") or data.get("goal") or ""
        files = "\n".join(f"{item['name']}  {item['sha256']}" for item in data.get("files", []))
        warnings = "\n".join(data.get("warnings", []))
        return "\n\n".join(part for part in [detail, data.get("reason", ""), raw, files, warnings] if part)

    def open_chatgpt(self):
        config = self.task["config"] if self.task and self.task["state"] not in TERMINAL else self.workflow
        if not config:
            raise ValueError("请先保存 ChatGPT 私有会话地址")
        if not webbrowser.open(config["chatgpt"]):
            raise OSError("无法启动默认浏览器，请手动打开会话")

    def open_web_profile(self):
        config = self.task["config"] if self.task and self.task["state"] not in TERMINAL else self.workflow
        self.web.open(config["chatgpt"] if config else "")
        messagebox.showinfo("专用 ChatGPT 浏览器", "请在打开的 Chrome 窗口中登录 ChatGPT，完成后关闭该窗口。",
                            parent=self.root)

    def open_doubao(self):
        shortcut = Path(os.environ["APPDATA"]) / "Microsoft/Windows/Start Menu/Programs/豆包.lnk"
        os.startfile(shortcut if shortcut.is_file() else r"shell:AppsFolder\Doubao.ChatApp")

    def export(self):
        if not self.workflow:
            return
        path = filedialog.asksaveasfilename(parent=self.root, defaultextension=".zip",
                                            filetypes=[("ZIP", "*.zip")], initialfile="relay-records.zip")
        if path:
            self.relay.export_workflow(self.workflow, path)
            messagebox.showinfo("导出完成", path)

    def close(self):
        web_busy = bool(self.web.task_id or self.web.lingering
                        or (self.web.process is not None and not self.web.setup))
        if self.dispatch.processes or web_busy:
            if not messagebox.askyesno("退出中转工具",
                                       "退出会关闭专用 ChatGPT 窗口，已填入但未发送的内容会丢失。继续？" if web_busy else
                                       "退出会中止尚在运行的本地投递。继续？", parent=self.root):
                return
            for task in self.relay.active_tasks():
                if task["id"] in self.dispatch.processes:
                    self.dispatch.cancel(task, "中转工具退出")
                if task["id"] == self.web.task_id:
                    self.web.cancel(task, "退出应用中止了网页投递，请核对是否已送达")
            if self.web.task_id is None:
                self.web.shutdown()
        self.web.close_setup()
        if self.server:
            self.server.close()
        self.root.destroy()


def main():
    parser = argparse.ArgumentParser(description="AI 协同中转")
    default_dir = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "AIRelay"
    parser.add_argument("--data-dir", type=Path, default=default_dir)
    parser.add_argument("--web-port", type=int, default=8799, help="网页端端口，0 表示随机")
    parser.add_argument("--web-host", default="0.0.0.0", help="网页端监听地址，只给自己用可填 127.0.0.1")
    parser.add_argument("--no-web", action="store_true", help="不启动网页端")
    options = parser.parse_args()
    root = tk.Tk()
    relay = Relay(options.data_dir)
    try:
        if options.no_web:
            App(root, relay, web_port=None)
        else:
            App(root, relay, options.web_host, options.web_port)
        root.mainloop()
    finally:
        relay.db.close()


if __name__ == "__main__":
    main()

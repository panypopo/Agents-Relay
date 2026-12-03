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
import time
import tkinter as tk
import webbrowser
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk
from tkinter.scrolledtext import ScrolledText
from urllib.parse import quote

import antigravity_cli
import doubao_cli
import maintenance
import opencode_cli
import provisioning
import runtime
import webui
from relay import (BACKOFF, MAX_FILES, TERMINAL, WAITING, AttachmentOutsideRoots, Relay, bare_id,
                   digest, file_sha256, needs_human)

sys.path.insert(0, str(Path(__file__).with_name("_libs")))

try:
    from PIL import Image, ImageTk
except ImportError:
    Image = ImageTk = None

IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tif", ".tiff"}


STATES = {
    "planning": "等待{planner}方案", "executing": "等待{executor}结果",
    "reviewing": "等待{planner}审阅", "draft": "草稿待确认",
    "pending": "发送结果待核对", "paused": "暂停",
    "cli_running": "等待本地 CLI", "cli_unknown": "本地 CLI 待核对",
    "web_running": "发送至{planner}网页",
    "accepted": "验收通过", "stopped": "已停止",
}


def planner_name(config=None):
    """界面上要写真实的那一端：接到哪家就写哪家，别一律叫 ChatGPT。"""
    return runtime.planner_short(runtime.planner_kind(config or {}))


def executor_name(config=None):
    return runtime.executor_short(runtime.executor_kind(config or {}))


def gap(name):
    """中文里夹英文名要留空格（agy），纯中文名不留（豆包）。"""
    return f" {name} " if name.isascii() else name


def state_label(state, config=None, filling=False):
    template = "填充{planner}网页" if filling else STATES.get(state, "暂无任务")
    return template.format(planner=gap(planner_name(config)), executor=gap(executor_name(config)))
MODES = {"manual": "手动中转", "guided": "协议辅助"}
# 规划端回了正文却没带控制区时，用这句话按协议催一次；也拿它当「这一轮已经催过」的标记。
PROTOCOL_NUDGE = "上一条回复没有控制区"
CHATGPT_POLL_SECONDS = 60
# 自动投递失败先自己重试几次再叫人：网页/浏览器抖动是最常见的原因，
# 每次抖动都弹给人，自动化就失去意义了。
AUTO_RETRY_LIMIT = 3
# 浏览器被别的投递占着时多等几轮，但同样要有上限。
CONTENTION_LIMIT = 6
BOARD_BG = "#f2f3f6"
BOARD_COLUMN_BG = "#e9ecf1"
BOARD_COLORS = {
    "backlog": ("#7c83df", "#f0efff", "#5b59b8"),
    "design": ("#5a91db", "#eaf3ff", "#3977bd"),
    "ready": ("#e0a04c", "#fff2df", "#a76320"),
    "running": ("#51ad86", "#e8f6ef", "#247454"),
    "review": ("#da6b7a", "#fdecef", "#b33b51"),
    "done": ("#8d96a8", "#f0f2f5", "#70798a"),
}
PRIORITY_COLORS = {"P0": ("#b53b51", "#fdecef"), "P1": ("#a76320", "#fff2df"),
                   "P2": ("#70798a", "#f0f2f5")}


def run_mode(config):
    """运行模式只管谁按发送键；协议类型始终沿用 task['mode']。"""
    config = config or {}
    return config.get("run_mode") or "manual"
EVENTS = {
    "start": "启动", "captured": "导入原始回复", "draft_saved": "保存草稿",
    "handoff": "复制中转草稿", "sent": "用户确认已发送", "unsent": "用户确认未发送",
    "paused": "暂停", "resumed": "继续", "accepted": "验收通过",
    "accept": "验收通过", "stop": "停止", "stopped": "停止", "skipped": "跳过本轮",
    "partial": "登记部分发送并停止", "extended": "延长时限",
    "cli_started": "投递执行端", "cli_problem": "执行端待核对", "cli_takeover": "接管执行端结果",
    "cli_bound": "启动即绑定会话",
    "quota_wait": "执行端额度用尽 · 等恢复", "quota_resume": "额度已恢复，接着跑",
    "cli_enabled": "恢复执行端自动发送",
    "web_started": "投递网页端", "web_problem": "网页端待核对",
    "web_fill_started": "填入网页端", "web_filled": "已填入网页端",
    "history_problem": "读取执行端最新回复失败",
    "planner_history_problem": "读取规划端最新回复失败",
    "auto_enabled": "启用后续自动投递",
    "rerun": "重跑本轮执行",
    "executor_aborted": "执行端没交结果",
    "executor_delivery": "按交付转审阅",
}
BACKENDS = ("桌面手动发送", "CLI 绑定已有会话", "CLI 首轮新建会话")
WEB_SEND = ("手动发送", "确认草稿后自动上传并发送", "执行端完成后自动发送回执和附件")


def event_title(event):
    if event["kind"] == "sent":
        if event["data"].get("auto_enabled"):
            return "确认已发送并启用自动投递"
        channel = event["data"].get("channel")
        if channel == "web":
            return "网页端确认发送"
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
    entry.insert(0, "" if value is None else value)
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
        kinds = [(item["kind"], item["label"]) for item in runtime.available(runtime.EXECUTORS)
                 if item["enabled"]]
        self.executor_kinds = dict((label, kind) for kind, label in kinds)
        current = str(self.options.get("executor_type") or (cli or {}).get("type") or "doubao")
        ttk.Label(frame, text="执行端").grid(row=9, column=0, padx=8, sticky="w")
        self.executor = ttk.Combobox(frame, values=[label for _, label in kinds], state="readonly")
        labels = [label for _, label in kinds]
        label = runtime.executor_label(current)
        self.executor.current(labels.index(label) if label in labels else 0)
        self.executor.grid(row=9, column=1, sticky="ew", padx=8, pady=3)
        ttk.Label(frame, text="本地执行方式").grid(row=10, column=0, padx=8, sticky="w")
        self.backend = ttk.Combobox(frame, values=BACKENDS, state="readonly")
        self.backend.current(0 if cli is None else 1 if cli.get("session") else 2)
        self.backend.grid(row=10, column=1, sticky="ew", padx=8, pady=3)
        self.project = field(frame, (cli or {}).get("project", ""), "CLI 项目目录", 11)
        self.session = field(frame, (cli or {}).get("session", ""), "CLI 会话 ID", 12)
        self.model = field(frame, (cli or {}).get("model", ""), "执行端模型（可留空，写法随执行端）", 13)
        controls = ttk.Frame(frame)
        controls.grid(row=14, column=1, sticky="ew", padx=8, pady=3)
        button(controls, "选择项目目录", self.choose_project, side="left")
        self.list_button = button(controls, "读取已有会话", self.list_sessions, side="left", padx=4)
        self.session_query = ttk.Entry(controls, width=20)
        self.session_query.pack(side="left", padx=4)
        self.session_query.bind("<KeyRelease>", self.filter_sessions)
        self.sessions = ttk.Combobox(frame, state="disabled")
        self.sessions.grid(row=15, column=1, sticky="ew", padx=8, pady=3)
        self.sessions.bind("<<ComboboxSelected>>", self.choose_session)
        ttk.Label(frame, text="ChatGPT 投递方式").grid(row=16, column=0, padx=8, sticky="w")
        self.web_mode = ttk.Combobox(frame, values=WEB_SEND, state="readonly")
        self.web_mode.current(2 if self.options.get("chatgpt_after_cli") else int(self.options.get("chatgpt_auto", True)))
        self.web_mode.grid(row=16, column=1, sticky="ew", padx=8, pady=3)
        ttk.Label(frame, text="跟随发送会上传执行端本轮交付目录收回的附件。").grid(
            row=17, column=1, sticky="w", padx=8)
        ttk.Label(frame, text="执行方式与绑定变更从下一个任务生效。").grid(row=18, column=1, sticky="w", padx=8)
        return self.entries[0]

    def choose_project(self):
        selected = filedialog.askdirectory(parent=self)
        if selected:
            self.project.delete(0, "end")
            self.project.insert(0, selected)

    def current_kind(self):
        return self.executor_kinds.get(self.executor.get()) or "doubao"

    def list_sessions(self):
        self.list_button.configure(state="disabled")
        result = queue.Queue()
        kind = self.current_kind()
        project = self.project.get().strip()

        def read():
            try:
                if kind == "doubao":
                    result.put(doubao_cli.sessions())
                else:
                    driver = {"opencode": opencode_cli, "antigravity": antigravity_cli}.get(kind)
                    if driver is None:
                        raise ValueError(f"{runtime.executor_label(kind)} 暂不支持读取已有会话")
                    result.put(driver.sessions(project or None))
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
            name = runtime.executor_label(kind)
            if isinstance(records, Exception):
                messagebox.showerror(f"无法读取{name}会话", str(records), parent=self)
            elif not records:
                messagebox.showinfo(f"{name}会话", "未找到可选择的会话。", parent=self)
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
        self.session.delete(0, "end")
        self.session.insert(0, identifier)
        if self.current_kind() == "doubao":
            self.entries[2].delete(0, "end")
            self.entries[2].insert(0, title)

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
        kind = self.current_kind()
        try:
            cli = None
            if self.backend.current():
                project, session = self.project.get().strip(), self.session.get().strip()
                if not project or (self.backend.current() == 1 and not session):
                    raise ValueError("请指定 CLI 项目目录及所选会话 ID")
                cli = dict(project=project, session=session if self.backend.current() == 1 else "",
                           model=self.model.get().strip(), type=kind)
            if self.web_mode.current() == 2 and cli is None:
                raise ValueError("执行端完成后自动投递需要选择本地 CLI")
            self.result = self.save(self.options.get("id"), name, chatgpt, doubao,
                                    list(self.roots.get(0, "end")), mode, int(rounds), int(single), int(total), cli,
                                    self.web_mode.current() > 0, self.web_mode.current() == 2,
                                    executor_type=kind)
            return True
        except (ValueError, OSError, sqlite3.Error) as error:
            messagebox.showerror("无法保存", str(error), parent=self)
            return False


class StoryDialog(simpledialog.Dialog):
    def __init__(self, parent):
        super().__init__(parent, "新建用户故事")

    def body(self, frame):
        ttk.Label(frame, text="标题").grid(row=0, column=0, sticky="w", padx=8, pady=4)
        self.title_entry = ttk.Entry(frame, width=44)
        self.title_entry.grid(row=0, column=1, sticky="ew", padx=8, pady=4)
        ttk.Label(frame, text="优先级").grid(row=1, column=0, sticky="w", padx=8, pady=4)
        self.priority = ttk.Combobox(frame, values=["P0", "P1", "P2"], state="readonly", width=6)
        self.priority.set("P1")
        self.priority.grid(row=1, column=1, sticky="w", padx=8, pady=4)
        ttk.Label(frame, text="验收标准").grid(row=2, column=0, sticky="nw", padx=8, pady=4)
        self.acceptance = tk.Text(frame, width=44, height=4, wrap="word")
        self.acceptance.grid(row=2, column=1, sticky="ew", padx=8, pady=4)
        ttk.Label(frame, text="约束 / 备注").grid(row=3, column=0, sticky="nw", padx=8, pady=4)
        self.note = tk.Text(frame, width=44, height=3, wrap="word")
        self.note.grid(row=3, column=1, sticky="ew", padx=8, pady=4)
        frame.columnconfigure(1, weight=1)
        return self.title_entry

    def apply(self):
        title = self.title_entry.get().strip()
        self.result = {
            "title": title, "priority": self.priority.get(),
            "acceptance": self.acceptance.get("1.0", "end-1c").strip(),
            "note": self.note.get("1.0", "end-1c").strip(),
        }

    def validate(self):
        if not self.title_entry.get().strip():
            messagebox.showwarning("缺少标题", "先写一句能验收的用户故事标题。", parent=self)
            return False
        return True


class ProvisionDialog(simpledialog.Dialog):
    def __init__(self, parent, initial=""):
        self.initial = initial
        super().__init__(parent, "用户故事立项")

    def body(self, frame):
        ttk.Label(frame, text="工作流名称").grid(row=0, column=0, sticky="w", padx=8, pady=4)
        self.name_entry = ttk.Entry(frame, width=46)
        self.name_entry.grid(row=0, column=1, sticky="ew", padx=8, pady=4)
        ttk.Label(frame, text="用户诉求").grid(row=1, column=0, sticky="nw", padx=8, pady=4)
        self.goal_entry = tk.Text(frame, width=46, height=4, wrap="word")
        self.goal_entry.grid(row=1, column=1, sticky="ew", padx=8, pady=4)
        ttk.Label(frame, text="本地项目").grid(row=2, column=0, sticky="w", padx=8, pady=4)
        project_row = ttk.Frame(frame)
        project_row.grid(row=2, column=1, sticky="ew", padx=8, pady=4)
        self.project_entry = ttk.Entry(project_row)
        self.project_entry.insert(0, self.initial)
        self.project_entry.pack(side="left", fill="x", expand=True)
        ttk.Button(project_row, text="选择…", command=self.choose).pack(side="left", padx=(6, 0))
        self.auto_continue = tk.BooleanVar(value=True)
        ttk.Checkbutton(frame, text="故事没有阻塞问题时自动进入设计", variable=self.auto_continue).grid(
            row=3, column=0, columnspan=2, sticky="w", padx=8, pady=6)
        frame.columnconfigure(1, weight=1)
        return self.name_entry

    def choose(self):
        folder = filedialog.askdirectory(parent=self, initialdir=self.project_entry.get() or None)
        if folder:
            self.project_entry.delete(0, "end")
            self.project_entry.insert(0, folder)

    def validate(self):
        if not self.name_entry.get().strip():
            messagebox.showwarning("缺少名称", "先给这次立项一个工作流名称。", parent=self)
            return False
        if not self.goal_entry.get("1.0", "end-1c").strip():
            messagebox.showwarning("缺少诉求", "先写用户想要什么。", parent=self)
            return False
        if not Path(self.project_entry.get().strip()).is_dir():
            messagebox.showwarning("项目目录无效", "选择具体的本地项目目录。", parent=self)
            return False
        return True

    def apply(self):
        self.result = {
            "name": self.name_entry.get().strip(),
            "goal": self.goal_entry.get("1.0", "end-1c").strip(),
            "project": self.project_entry.get().strip(),
            "auto_continue": bool(self.auto_continue.get()),
        }


def auto_delivery_detail(cli, config=None):
    if cli:
        return (f"以后确认发给{executor_name(config)}的草稿后，"
                f"执行回执和附件会自动发到绑定的 {planner_name(config)} 会话。")
    return f"以后确认 {planner_name(config)} 草稿后，专用 Chrome 会自动上传附件并发送。"


class ConfirmSentDialog(simpledialog.Dialog):
    def __init__(self, parent, target, cli, config=None):
        self.target, self.cli, self.config = target, cli, config
        super().__init__(parent, "确认已发送")

    def body(self, frame):
        ttk.Label(frame, text=f"确认正文和全部附件已发到以下会话？\n{self.target}",
                  wraplength=440, justify="left").pack(anchor="w", pady=5)
        self.enable_auto = tk.BooleanVar(master=self, value=False)
        ttk.Checkbutton(frame, text="从下一次起启用自动投递", variable=self.enable_auto).pack(anchor="w", pady=5)
        ttk.Label(frame, text=auto_delivery_detail(self.cli, self.config), wraplength=440, justify="left").pack(anchor="w")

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
    def __init__(self, root, relay, web_host="0.0.0.0", web_port=8799, headless=False):
        self.root, self.relay = root, relay
        self.headless = headless
        self.planners = runtime.planner_registry(relay)
        self.executors = runtime.executor_registry(relay)
        self.workflow = self.task = None
        self.timing, self.timing_at = {}, 0.0
        self.files = []
        self.history_items = []
        self.setup_items = []
        self.setup_signature = None
        self.setup_windows = {}
        self.setup_running = set()
        self.web_jobs = queue.Queue()
        self.web_trust = False
        self.server = None
        self.web_urls = {}
        self.web_host, self.web_port = web_host, web_port
        self.reading_history = set()
        self.auto_reading = set()
        self.auto_verifying = set()
        self.auto_next = {}
        self.auto_sending = set()
        self.auto_chain_at = 0.0
        self.auto_stop_at = 0.0
        self.auto_fail = {}
        self.auto_baseline = {}
        self.cleanup_at = time.monotonic() + 3
        root.title("AI 协同中转")
        root.geometry("1480x860")
        root.minsize(1280, 700)
        root.report_callback_exception = self.error
        root.protocol("WM_DELETE_WINDOW", self.close)
        ttk.Style(root).configure("Title.TLabel", font=("Microsoft YaHei UI", 12, "bold"))
        columns = tk.PanedWindow(root, orient="horizontal", sashwidth=5, bd=0, bg="#eef0f4")
        columns.pack(fill="both", expand=True, padx=12, pady=10)
        left, center, right = (ttk.Frame(columns, padding=8) for _ in range(3))
        left.configure(width=190)
        right.configure(width=300)
        columns.add(left, minsize=190, stretch="never")
        columns.add(center, minsize=620, stretch="always")
        columns.add(right, minsize=300, stretch="never")
        ttk.Label(left, text="工作流", style="Title.TLabel").pack(anchor="w")
        self.workflow_list = tk.Listbox(left, exportselection=False, width=19)
        self.workflow_list.pack(fill="both", expand=True, pady=8)
        self.workflow_list.bind("<<ListboxSelect>>", self.select_workflow)
        ttk.Label(left, text="立项中").pack(anchor="w", pady=(6, 0))
        self.setup_list = tk.Listbox(left, exportselection=False, height=4, width=19)
        self.setup_list.pack(fill="x", pady=(4, 6))
        self.setup_list.bind("<<ListboxSelect>>", self.select_setup)
        button(left, "用户故事立项", self.new_setup, fill="x")
        button(left, "新建工作流", lambda: self.configure_workflow(False), fill="x", pady=4)
        button(left, "编辑工作流", lambda: self.configure_workflow(True), fill="x")
        button(left, "导出执行记录 ZIP", self.export, fill="x", pady=4)

        self.tabs = ttk.Notebook(center)
        self.tabs.pack(fill="both", expand=True)
        board = tk.Frame(self.tabs, bg=BOARD_BG)
        self.tabs.add(board, text="看板")
        transfer, history = ttk.Frame(self.tabs, padding=8), ttk.Frame(self.tabs, padding=8)
        self.tabs.add(transfer, text="中转")
        self.board_tab, self.transfer_tab, self.history_tab = board, transfer, history
        self.board_signature = None
        self.build_board(board)
        self.latest = {}
        self.latest_tabs = {}
        for side in ("planner", "executor"):
            label = planner_name(self.workflow) if side == "planner" else executor_name(self.workflow)
            panel = ttk.Frame(self.tabs, padding=8)
            self.tabs.add(panel, text=f"{label} 原文")
            self.latest[side] = ScrolledText(panel, wrap="word", state="disabled")
            self.latest[side].pack(fill="both", expand=True)
            self.latest_tabs[side] = panel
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
        self.modebar = ttk.Frame(right)
        self.modebar.pack(fill="x", before=self.binding)
        self.mode_auto_button = ttk.Button(self.modebar, text="自动", command=lambda: self.set_mode("auto"))
        self.mode_auto_button.pack(side="left", expand=True, fill="x")
        self.mode_manual_button = ttk.Button(self.modebar, text="手动", command=lambda: self.set_mode("manual"))
        self.mode_manual_button.pack(side="left", expand=True, fill="x", padx=(6, 0))
        self.open_chatgpt_button = button(right, "打开绑定的 ChatGPT 会话", self.open_chatgpt, fill="x")
        self.open_profile_button = button(right, "登录专用 ChatGPT 浏览器", self.open_web_profile, fill="x")
        self.open_doubao_button = button(right, "打开豆包", self.open_doubao, fill="x", pady=(0, 6))
        self.new_planner = button(right, "开始任务", lambda: self.start("planner"), fill="x")
        self.new_executor = button(right, "开始 豆包 → ChatGPT", lambda: self.start("executor"), fill="x")
        ttk.Separator(right).pack(fill="x", pady=8)
        self.status = ttk.Label(right, wraplength=240, justify="left")
        self.status.pack(fill="x", pady=(0, 7))
        self.parallel = ttk.Label(right, wraplength=240, justify="left", foreground="#555555")
        self.parallel.pack(fill="x", pady=(0, 6))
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
        self.primary = ttk.Frame(right)
        self.primary.pack(fill="x", pady=4, before=self.copy_button)
        self.attention_label = ttk.Label(right, wraplength=240, justify="left", foreground="#a33b00")
        self.attention_label.pack(fill="x", pady=(2, 0), before=self.primary)
        self.retry_button = tk.Button(self.primary, text="重试自动", command=self.retry_attention, relief="groove", bd=1)
        self.step_button = tk.Button(self.primary, text="只这一步手动", command=self.step_manual, relief="groove", bd=1)
        self.resumeauto_button = tk.Button(self.primary, text="恢复自动", command=self.resume_auto, relief="groove", bd=1)
        self.supplement_button = tk.Button(self.primary, text="补充信息…", command=self.supplement_cli,
                                            relief="groove", bd=1)
        self.recover_button = tk.Button(self.primary, text="补收本轮结果", command=self.recover_cli,
                                        relief="groove", bd=1)
        self.reopen_button = tk.Button(self.primary, text="用这段回复重开审阅", command=self.reopen_click,
                                       relief="groove", bd=1)
        self.advanced = ttk.Frame(right)
        self.more_open = False
        stale = [self.new_planner, self.new_executor, self.copy_button, self.fill_button, self.sent_button,
                 self.unsent_button, self.pause_button, self.resume_button, self.stop_button,
                 self.partial_button, self.extend_button, self.manual_button, self.skip_button,
                 self.accept_button, self.open_chatgpt_button, self.open_profile_button, self.open_doubao_button]
        for control in stale:
            control.destroy()
        self.new_planner = tk.Button(self.primary, text="开始任务", command=lambda: self.start("planner"),
                                     relief="groove", bd=1)
        self.new_executor = tk.Button(self.primary, text="开始 豆包 → ChatGPT", command=lambda: self.start("executor"),
                                      relief="groove", bd=1)
        self.copy_button = tk.Button(self.primary, text="复制下一条", command=lambda: self.copy(manual=True),
                                     relief="groove", bd=1)
        self.fill_button = tk.Button(self.primary, text="复制文本和附件到 ChatGPT", command=self.fill_chatgpt,
                                     relief="groove", bd=1)
        self.sent_button = tk.Button(self.primary, text="确认已发送", command=self.confirm_sent_or_enable_auto,
                                     relief="groove", bd=1)
        self.unsent_button = tk.Button(self.primary, text="确认未发送", command=lambda: self.resolve(False),
                                       relief="groove", bd=1)
        self.pause_button = tk.Button(self.primary, text="暂停", command=lambda: self.control("pause"), relief="groove", bd=1)
        self.resume_button = tk.Button(self.primary, text="继续", command=lambda: self.control("resume"), relief="groove", bd=1)
        self.stop_button = tk.Button(self.primary, text="停止本地任务", command=lambda: self.control("stopped"),
                                     relief="groove", bd=1)
        self.partial_button = ttk.Button(self.advanced, text="登记部分发送并停止", command=self.record_partial)
        self.extend_button = ttk.Button(self.advanced, text="延长时限", command=self.extend)
        self.manual_button = ttk.Button(self.advanced, text="接管原文（不改模式）", command=lambda: self.control("manual"))
        self.skip_button = ttk.Button(self.advanced, text="跳过本轮", command=lambda: self.control("skip"))
        self.accept_button = ttk.Button(self.advanced, text="标记验收通过", command=lambda: self.control("accepted"))
        self.open_chatgpt_button = ttk.Button(self.advanced, text="打开绑定的 ChatGPT 会话", command=self.open_chatgpt)
        self.open_profile_button = ttk.Button(self.advanced, text="登录专用 ChatGPT 浏览器", command=self.open_web_profile)
        self.open_doubao_button = ttk.Button(self.advanced, text="打开豆包", command=self.open_doubao)
        self.primary_controls = [self.new_planner, self.new_executor, self.copy_button, self.fill_button,
                                 self.sent_button, self.unsent_button, self.pause_button, self.resume_button,
                                 self.supplement_button, self.recover_button, self.reopen_button,
                                 self.resumeauto_button,
                                 self.stop_button]
        self.advanced_controls = [self.open_chatgpt_button, self.open_profile_button, self.open_doubao_button,
                                  self.partial_button, self.extend_button, self.manual_button, self.skip_button,
                                  self.accept_button]
        for control in self.advanced_controls:
            control.pack(fill="x", pady=1)
        self.notice = ttk.Label(right, wraplength=240, justify="left")
        self.notice.pack(fill="x", pady=(8, 0))
        self.more_button = ttk.Button(right, text="更多操作 ▾", command=self.toggle_more)
        self.more_button.pack(fill="x", pady=(4, 0), before=self.notice)
        ttk.Separator(right).pack(fill="x", pady=8)
        ttk.Label(right, text="网页端（手机/iPad 同屏操作）", style="Title.TLabel").pack(anchor="w")
        self.web_label = ttk.Label(right, wraplength=240, justify="left", foreground="#0b6b3a")
        self.web_label.pack(fill="x", pady=4)
        self.web_button = button(right, "在浏览器打开网页端", self.open_web, fill="x")
        self.web_copy_button = button(right, "复制网页端地址", self.copy_web_url, fill="x")
        self.load_workflows()
        if self.headless:
            self.guard_dialogs()
        self.refresh()
        self.start_server()
        root.after(1000, self.tick)
        root.after(150, self.pump_web)
        root.after(1200, self.resume_setups)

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

    def open_app_window(self):
        """桌面端不再单独长一套界面：把同一个网页装进无地址栏的 Chrome 窗口。"""
        if not self.server:
            return
        open_window(self.relay.directory / "ui-chrome", self.server.local_url)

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
            "capture": self.capture_button, "supplement": self.supplement_button,
            "recover": self.recover_button, "reopen": self.reopen_button,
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
        label = runtime.executor_label(runtime.executor_kind(config or {}))
        labels["sendcli"] = f"发送到{label}"
        labels["mode_auto"], labels["mode_manual"] = "自动", "手动"
        labels["retry"], labels["stepmanual"], labels["resumeauto"] = "重试自动", "只这一步手动", "恢复自动"
        buttons["retry"] = buttons["stepmanual"] = buttons["resumeauto"] = True
        labels["rerun"] = "重跑本轮"
        buttons["rerun"] = bool(task and state in {"paused", "draft"} and (config or {}).get("cli")
                               and self.relay.last_work(task))
        mode = run_mode(config)
        attention = needs_human(task) if task else False
        step_manual = bool(task.get("step_manual")) if task else False
        others = [item for item in self.relay.active_tasks() if not task or item["id"] != task["id"]]
        return {
            "ok": True,
            "parallel": [{"id": item["config"]["id"], "name": item["config"]["name"],
                          "state": item["state"],
                          "state_text": state_label(item["state"], item.get("config"))} for item in others],
            "workflows": [{"id": item["id"], "name": item["name"]} for item in self.workflows],
            "workflow": ({"id": self.workflow["id"], "name": self.workflow["name"],
                          "mode": self.workflow.get("mode"), "run_mode": run_mode(self.workflow),
                          "chatgpt": self.workflow.get("chatgpt"),
                          "doubao": self.workflow.get("doubao"),
                          "executor_type": runtime.executor_kind(self.workflow),
                          "planner_type": runtime.planner_kind(self.workflow),
                          "planner_label": runtime.planner_short(runtime.planner_kind(self.workflow)),
                          "executor_short": runtime.executor_short(
                              runtime.executor_kind(self.workflow)),
                          "cli": {key: (self.workflow.get("cli") or {}).get(key)
                                  for key in ("project", "session", "model", "type", "auto")},
                          "executor_label": runtime.executor_label(
                              runtime.executor_kind(self.workflow))} if self.workflow else None),
            "executors": [{"kind": item["kind"], "label": item["label"]}
                          for item in runtime.available(runtime.EXECUTORS) if item.get("enabled")],
            "task": ({"id": task["id"], "round": task.get("round"), "state": state} if task else None),
            "mode": mode, "attention": attention, "step_manual": step_manual,
            "history_import": bool(task.get("history_import")),
            "chatgpt_import": bool(task.get("chatgpt_import")),
            "attention_reason": task.get("reason") if attention else "",
            "deadline": self.relay.deadline(task) if task else {},
            "controls": {"pause": bool(task and state not in {"paused", "accepted", "stopped"}),
                         "resume": bool(task and state == "paused"),
                         "extend": bool(task and state not in {"accepted", "stopped"})},
            "state": state,
            "state_text": self.web_challenge(task) or (
                f"{planner_name(config)} 在等你回一句话"
                if state == "paused" and "请求用户决策"
                in ((task.get("reason") or "") or (task.get("attention_reason") or ""))
                else state_label(state, config, filling=filling)),            "binding": self.binding.cget("text"), "status": self.status.cget("text"),
            "notice": self.notice.cget("text"),
            "config": ({"chatgpt": config.get("chatgpt"), "doubao": config.get("doubao")} if config else None),
            "draft": {"target": draft.get("target"), "kind": draft.get("kind"),
                      "text": self.outgoing.get("1.0", "end-1c"), "files": files,
                      "approval": bool(draft.get("approval"))},
            "incoming": {"text": self.incoming.get("1.0", "end-1c"),
                         "enabled": str(self.incoming.cget("state")) == "normal"},
            "buttons": buttons,
            "repairs": self.web_repairs(task),
            "labels": labels, "history": history, "latest": latest,
            "board": self.web_board(), "setups": self.web_setups(),
            "timing": self.web_timing(),
            "settlements": self.web_settlements(),
            "report": self.web_report(),
            "report_ready": self.report_ready(),
        }

    def report_ready(self):
        """项目是不是已经全部验收——界面据此决定要不要露「生成结项报告」。"""
        if not self.workflow:
            return False
        try:
            return bool(self.relay.workflow_finished(self.workflow["id"]))
        except (OSError, ValueError, KeyError):
            return False

    def web_report(self):
        """当前项目的结项报告；文件没变就不重复读盘。"""
        if not self.workflow:
            return None
        key = self.workflow["id"]
        cache = getattr(self, "report_cache", None)
        if cache is None:
            cache = self.report_cache = {}
        try:
            saved = self.relay.saved_report(key)
        except (OSError, ValueError, KeyError):
            return None
        if not saved:
            cache.pop(key, None)
            return None
        try:
            stamp = Path(saved["path"]).stat().st_mtime
        except OSError:
            stamp = 0
        hit = cache.get(key)
        if hit and hit[0] == stamp:
            return hit[1]
        cache[key] = (stamp, saved)
        return saved

    def maybe_finish_reports(self, now):
        """项目一收口就自动出一份结项报告，不用等人想起这件事。"""
        if now < getattr(self, "report_at", 0):
            return
        self.report_at = now + 120
        for config in self.relay.workflows():
            if (config.get("report") or {}).get("path"):
                continue
            try:
                if not self.relay.workflow_finished(config["id"]):
                    continue
                report = self.relay.write_report(config["id"])
            except (OSError, ValueError, KeyError) as error:
                self.debug_note(f"结项报告没写成：{error}")
                continue
            self.debug_note(f"项目收口，已生成结项报告：{config['name']} → {report['path']}")

    def web_timing(self):
        """耗时统计：算一次要扫全部事件，缓存 20 秒，别每个 tick 都重扫。"""
        if not self.workflow:
            return {}
        key = self.workflow["id"]
        now = time.time()
        if self.timing and self.timing.get("id") == key and now - self.timing_at < 20:
            return self.timing
        try:
            self.timing = self.relay.timings(key, now)
        except (OSError, ValueError, KeyError):
            return self.timing or {}
        self.timing_at = now
        return self.timing

    def web_settlements(self):
        """全库结算摘要：历史项目也要能看，所以不只算当前选中的那个。"""
        now = time.time()
        cache = getattr(self, "settle_list", None)
        if cache and now - cache[0] < 60:
            return cache[1]
        try:
            data = self.relay.settlements(now)
        except (OSError, ValueError, KeyError, sqlite3.Error):
            return cache[1] if cache else {"projects": [], "count": 0}
        labels = {kind: item.get("label", kind) for kind, item in runtime.EXECUTORS.items()}
        for row in data.get("projects") or []:
            row["executor_label"] = labels.get(row.get("executor_kind"), row.get("executor_kind") or "")
        for row in data.get("executors") or []:
            row["label"] = labels.get(row.get("kind"), row.get("kind") or "")
        self.settle_list = (now, data)
        return data

    def web_settlement(self, workflow_id):
        """单个项目的结算明细（故事级耗时、过程账），缓存 30 秒。"""
        if not workflow_id:
            raise ValueError("没带项目号")
        now = time.time()
        cache = getattr(self, "settle_detail", None) or {}
        hit = cache.get(workflow_id)
        if hit and now - hit[0] < 30:
            return hit[1]
        data = self.relay.settlement(workflow_id, now)
        data["executor_info"]["label"] = runtime.EXECUTORS.get(
            data["executor_info"].get("kind"), {}).get("label", data["executor_info"].get("kind") or "")
        cache[workflow_id] = (now, data)
        self.settle_detail = cache
        return data

    def web_challenge(self, task):
        """网页停在人机验证时，界面要直接说清“去点一下”，而不是一句“发送失败”。"""
        if not task or task.get("state") != "web_running":
            return ""
        try:
            flag = self.relay.web_logs(task) / "challenge.json"
            if flag.is_file() and time.time() - flag.stat().st_mtime < 600:
                return "网页在等你点一下真人验证 · 窗口已提到最前，点完这边自己接着发"
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return ""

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
        """网页端命令队列：这个循环一旦断掉，界面上所有按钮都会变成“点了没反应”。

        所以每个动作、每次状态拼接都必须各自兜住异常，且无论如何都要把下一拍排上。
        """
        self.web_pump_at = time.time()
        while True:
            try:
                try:
                    job = self.web_jobs.get_nowait()
                except queue.Empty:
                    break
                try:
                    with self.trusted():
                        result = self.execute(job["cmd"], job["payload"])
                    if job["cmd"] == "logs":
                        # 日志页只差最新几行，别为了它把整页状态重新拼一遍。
                        job["result"] = {"ok": True, "data": result}
                    else:
                        job["result"] = {"ok": True, "data": result, "state": self.safe_state()}
                        self.web_snapshot = job["result"]
                except Exception as error:
                    job["result"] = {"ok": False, "error": str(error) or error.__class__.__name__,
                                     "state": self.safe_state()}
                finally:
                    job["event"].set()
            except Exception:
                # 连取队列都可能失败：绝不能让循环停在这里。
                break
        try:
            self.web_pump_at = time.time()
            self.root.after(150, self.pump_web)
        except Exception:
            pass

    def safe_state(self):
        """拼状态本身也可能抛（任务数据半更新、某个字段突然没了）；不能因此让命令队列停摆。"""
        try:
            return self.web_state()
        except Exception as error:
            import traceback
            self.debug_note("safe_state fallback: " + " | ".join(
                line.strip() for line in traceback.format_exc().strip().splitlines()[-4:]))
            return {"state_text": "界面暂时读不到状态，稍后自动刷新", "status": "busy",
                    "buttons": [], "repairs": [], "workflows": [], "parallel": [], "history": []}

    def revive_pump(self):
        """队列一拍没跑，界面就整片失灵。每次收到网页请求都顺手体检一次。"""
        if time.time() - float(getattr(self, "web_pump_at", 0) or 0) < 3:
            return
        try:
            self.root.after(0, self.pump_web)
        except Exception:
            pass

    def read_logs(self, payload):
        """日志是只读查询，直接在这个线程里查，别再排进那个可能正忙的队列。"""
        connection = None
        try:
            connection = sqlite3.connect(self.relay.directory / "relay.sqlite3", timeout=3)
            connection.row_factory = sqlite3.Row
            return self.relay.log_lines(payload.get("since") or 0, payload.get("limit") or 200,
                                        connection=connection)
        except Exception as error:
            return {"lines": [], "cursor": payload.get("since") or 0,
                    "error": str(error) or "日志暂时读不到"}
        finally:
            if connection is not None:
                connection.close()

    def publish_state(self):
        """把当前状态留成快照，供网页端随时秒读。

        以前 /state 每次都要排队让桌面线程现算，一旦线程在投递就退回一份空壳，
        整页会瞬间变成“暂无工作流”，模式按钮也停在旧值——看起来就是“点了没反应”。
        """
        self.web_state_at = time.time()
        self.web_snapshot = {"ok": True, "state": self.safe_state()}

    def quick_state(self, wait=2.0):
        """网页端读状态：直接给最近一份快照，绝不为了算状态把人晾在那儿。"""
        snapshot = getattr(self, "web_snapshot", None)
        if snapshot and time.time() - float(getattr(self, "web_state_at", 0) or 0) <= 4:
            return snapshot
        job = {"cmd": "state", "payload": {}, "event": threading.Event(), "result": None}
        self.web_jobs.put(job)
        if job["event"].wait(wait) and job.get("result"):
            return job["result"]
        return snapshot or {"ok": True, "state": {
            "state_text": "正在启动，稍等一下会自动刷新", "status": "busy", "buttons": [],
            "repairs": [], "workflows": [], "parallel": [], "history": []}}

    def command(self, cmd, payload, wait=8):
        """网页端下命令：最多等几秒就回话。

        桌面线程正在投递 / 读回复时一投就是几分钟，以前这里硬等 45 秒再报超时，
        用户看到的就是“点了没反应、整页卡死”。现在先回“已收到”，结果靠轮询拿。
        """
        self.revive_pump()
        if cmd == "logs":
            return {"ok": True, "data": self.read_logs(payload or {})}
        job = {"cmd": cmd, "payload": payload or {}, "event": threading.Event(), "result": None}
        self.web_jobs.put(job)
        if job["event"].wait(wait):
            return job["result"]
        state = (getattr(self, "web_snapshot", None) or {}).get("state") or {
            "state_text": "正在处理，页面会自动刷新", "status": "busy", "buttons": [],
            "repairs": [], "workflows": [], "parallel": [], "history": []}
        return {"ok": True, "queued": True, "state": state}

    @contextmanager
    def trusted(self):
        previous = self.web_trust
        self.web_trust = True
        try:
            yield
        finally:
            self.web_trust = previous

    def say(self, text):
        """界面上留一句话就够，别用模态框把主循环占住。"""
        try:
            self.notice.configure(text=str(text)[:200])
        except Exception:
            pass

    def guard_dialogs(self):
        """网页端不弹模态框：一弹就把主循环占死，整个网页跟着僵住，按钮点了没反应。

        提示改成界面上的一行字；确认类对话框在网页端一律视为“用户已经点过按钮”。
        """
        app = self

        class Quiet:
            def __getattr__(self, name):
                def show(title="", message="", *args, **kwargs):
                    app.say(f"{title}：{message}" if message else str(title))
                    return True if name.startswith("ask") else "ok"
                return show

        globals()["messagebox"] = Quiet()

    def ask(self, title, message):
        if self.web_trust:
            return True
        return messagebox.askyesno(title, message, parent=self.root)

    def web_repairs(self, task):
        """兜底动作清单：异常时用户自己就能收拾，不用等人开脚本。"""
        items = []
        try:
            items.extend(self.relay.repairs(task))
        except (ValueError, KeyError):
            pass
        items.append({"key": "open_verify", "label": "打开窗口 · 我去过验证",
                      "hint": "页面停在人机验证时点这个：会话摆到最前，点完这边自动复用，不用重开"})
        browser = self.planners.get((task or {}).get("config") or self.workflow) if (task or self.workflow) else None
        if browser is not None and hasattr(browser, "verify_state"):
            state = browser.verify_state()
            if state.get("open"):
                items.append({"key": "finish_verify",
                              "label": "验证已通过 · 关窗并重发" if state.get("usable") else "验证还没过 · 关窗重来",
                              "hint": "这个窗口占着浏览器 profile，不关掉就没法投递；关掉之后 cookie 落盘，后面不用再验"})
        try:
            report = self.relay.last_report(task) if task else ""
        except (ValueError, KeyError):
            report = ""
        if task and task.get("state") in {"stopped", "failed"} and report.strip():
            items.append({"key": "resend", "label": "重发这一轮",
                          "hint": "投递被验证挡掉、任务收了口：把这轮原报告重新排进投递，不重跑执行"})
        items.append({"key": "clean_browser", "label": f"清理专用 {planner_name((task or {}).get('config'))} 浏览器",
                      "hint": "投递报 page closed，或提示“浏览器正在使用”时点这个"})
        return items

    def repair(self, key):
        if key == "finish_verify":
            config = (self.task or {}).get("config") or self.workflow
            browser = self.planners.get(config) if config else None
            if browser is None or not hasattr(browser, "finish_verify"):
                raise ValueError(f"当前工作流还没绑定 {planner_name((self.task or {}).get('config') or self.workflow)} 网页端")
            state = browser.finish_verify()
            if not state.get("usable"):
                self.notice.configure(text="窗口已关，但验证看起来没过：再点「打开窗口 · 我去过验证」重来一次")
                self.refresh()
                return
            # 验证过了：把这轮没送出去的报告直接重新排进投递，不让人再点第二次。
            task = self.actual_task()
            report = self.relay.last_report(task) if task else ""
            if task and task.get("state") in {"stopped", "failed"} and report.strip():
                self.task = self.relay.reopen(task, report)
                self.notice.configure(text="验证已过，这一轮已重新排进投递")
            else:
                self.notice.configure(text="验证已过，接着往下跑")
            self.refresh()
            return
        if key == "resend":
            task = self.actual_task()
            report = self.relay.last_report(task) if task else ""
            if not report.strip():
                raise ValueError("这一轮没有可重发的执行报告")
            self.task = self.relay.reopen(task, report)
            self.notice.configure(text="这一轮已重新排进投递，验证过了就会自己发出去")
            self.refresh()
            return
        if key == "open_verify":
            config = (self.task or {}).get("config") or self.workflow
            browser = self.planners.get(config) if config else None
            if browser is None or not hasattr(browser, "open_window"):
                raise ValueError(f"当前工作流还没绑定 {planner_name((self.task or {}).get('config') or self.workflow)} 网页端")
            browser.open_window(config)
            self.notice.configure(text="专用窗口已打开：过完验证后不用关，我这边会自动接着发")
            self.refresh()
            return
        if key == "clean_browser":
            config = (self.task or {}).get("config") or self.workflow
            browser = self.planners.get(config) if config else None
            if browser is None or not hasattr(browser, "sweep"):
                raise ValueError(f"当前工作流还没绑定 {planner_name((self.task or {}).get('config') or self.workflow)} 网页端")
            browser.sweep()
            self.notice.configure(text="已清理专用浏览器残留进程")
            self.refresh()
            return
        task = self.actual_task()
        if not task:
            raise ValueError("当前没有正在进行的任务")
        self.task = self.relay.apply_repair(task, key)
        self.refresh()

    def execute(self, cmd, payload):
        if cmd == "state":
            return None
        self.sync_task()
        if cmd == "logs":
            return self.relay.log_lines(payload.get("since") or 0, payload.get("limit") or 200)
        if cmd == "select":
            return self.web_select(payload.get("id"))
        if cmd == "mode":
            self.set_mode(str(payload.get("mode")))
            return None
        if cmd == "retry":
            self.retry_attention()
            return None
        if cmd == "rerun":
            task = self.actual_task()
            if not task:
                raise ValueError("当前没有正在进行的任务")
            self.task = self.relay.control(task, "rerun")
            self.refresh()
            return None
        if cmd == "stepmanual":
            self.step_manual()
            return None
        if cmd == "resumeauto":
            self.resume_auto()
            return None
        if cmd == "intervene":
            task = self.actual_task()
            if not task:
                raise ValueError("当前没有正在进行的任务")
            self.task = self.relay.intervene(task, payload.get("text", ""))
            self.refresh()
            return None
        if cmd == "draft":
            return self.web_draft(payload.get("text", ""))
        if cmd == "upload":
            return self.web_upload(payload)
        if cmd == "remove":
            return self.web_remove(payload.get("sha256"))
        if cmd == "capture":
            return self.web_capture(payload.get("text", ""))
        if cmd == "copy":
            self.copy(manual=bool(payload.get("manual", False)))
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
        if cmd == "supplement":
            self.submit_supplement(str(payload.get("text") or ""))
            return None
        if cmd == "recover":
            self.recover_cli()
            return None
        if cmd == "reopen":
            self.reopen_review(str(payload.get("text") or ""))
            return None
        if cmd == "repair":
            self.repair(str(payload.get("key") or ""))
            return None
        if cmd == "enablecli":
            self.web_enable_cli()
            return None
        if cmd == "workflow_bind":
            return self.web_bind_workflow(payload)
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
        if cmd == "extendresume":
            self.extend_resume(int(payload.get("minutes") or 0) or 30)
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
        if cmd == "open_output":
            return {"notice": self.open_output(str(payload.get("id") or ""))}
        if cmd == "report":
            return self.web_report_action(str(payload.get("action") or "make"),
                                          str(payload.get("id") or ""))
        if cmd == "settle":
            return {"settlement": self.web_settlement(
                str(payload.get("id") or (self.workflow or {}).get("id") or ""))}
        if cmd == "cancel":
            return self.web_cancel_workflow(str(payload.get("id") or payload.get("workflow") or ""))
        if cmd == "export":
            return self.web_export()
        if cmd == "board":
            return self.web_board()
        if cmd == "item":
            if payload.get("archive") is not None:
                self.relay.archive_item(str(payload.get("id") or ""), bool(payload["archive"]))
                self.refresh()
                return None
            if payload.get("archive_done"):
                count = self.relay.archive_done(None)
                self.refresh()
                return count
            outcome = self.board_action(str(payload.get("id") or ""), payload.get("status"),
                                        bool(payload.get("unblock")))
            if isinstance(outcome, dict):
                self.refresh()
                return outcome
            if outcome:
                raise ValueError(outcome)
            return None
        if cmd == "setup_new":
            return self.web_new_setup(payload)
        if cmd == "setup_continue":
            self.run_setup(str(payload.get("id") or ""))
            return None
        if cmd == "setup_answer":
            return self.web_answer_setup(str(payload.get("id") or ""),
                                         payload.get("answers") or {})
        raise ValueError(f"网页端不认识这个操作：{cmd}")

    def web_board(self):
        try:
            return self.relay.board(None)
        except (ValueError, sqlite3.Error):
            return None

    def web_setups(self):
        rows = []
        for item in getattr(self, "setup_items", []) or []:
            rows.append({
                "id": item["id"], "name": item.get("name", ""), "state": item.get("state", ""),
                "label": provisioning.STAGES.get(item.get("state"), item.get("state", "")),
                "error": item.get("error") or "", "wait_reason": item.get("wait_reason") or "",
                "questions": [q for q in item.get("questions") or []],
                "blocking": item.get("blocking") or [],
                "story": (item.get("story") or {}).get("summary", ""),
                "executor": item.get("executor_type") or "doubao",
                "executor_label": runtime.EXECUTORS.get(
                    item.get("executor_type") or "doubao", {}).get("label", "豆包 CLI"),
                "has_design": bool(item.get("design")),
                "workflow_id": item.get("workflow_id") or "",
                "running": item["id"] in getattr(self, "setup_running", set()),
            })
        return rows

    def web_new_setup(self, payload):
        result = provisioning.create(self.relay.directory, str(payload.get("name") or "").strip(),
                                     str(payload.get("goal") or "").strip(),
                                     str(payload.get("project") or "").strip(),
                                     executor_type=str(payload.get("executor_type") or "doubao"))
        self.refresh_setups(force=True)
        self.run_setup(result)
        return result

    def web_answer_setup(self, setup_id, answers):
        setup = self.relay.get_setup(setup_id)
        if setup["state"] != "story_answer":
            raise ValueError("当前立项没有等你回答的阻塞问题")
        cleaned = {str(key): str(value or "").strip() for key, value in answers.items()}
        if not cleaned or not any(cleaned.values()):
            raise ValueError("至少回答一个问题")
        self.setup_running = getattr(self, "setup_running", set())
        if setup_id in self.setup_running:
            raise ValueError("立项正在运行，等这一轮结束再回答")
        self.setup_running.add(setup_id)

        def work():
            output, runner = None, None
            try:
                runner = provisioning.Provisioner(self.relay.directory, setup_id)
                output = runner.answer(cleaned)
                if output.get("state") == "design_running":
                    output = runner.run()
            except (OSError, ValueError, KeyError, sqlite3.Error) as error:
                output = (runner._fail(str(error)) if runner
                          else {"id": setup_id, "state": "failed", "error": str(error)})
            finally:
                if runner:
                    try:
                        runner.close()
                    except sqlite3.Error:
                        pass
                self.root.after(0, lambda: self.setup_done(setup_id, output))

        threading.Thread(target=work, daemon=True).start()
        return None

    def set_mode(self, mode):
        if mode not in {"auto", "manual"}:
            raise ValueError("运行模式只能是自动或手动")
        if not self.workflow:
            raise ValueError("先选一个工作流")
        task = self.actual_task() if self.task and self.task.get("state") not in TERMINAL else None
        result = self.relay.set_run_mode(task, self.workflow, mode)
        if task and result.get("manual_attention"):
            result = self.relay.clear_attention(result, mode=mode, step_manual=False)
        self.workflow = next(item for item in self.relay.workflows()
                             if item["id"] == self.workflow["id"])
        self.task = result if task else None
        self.refresh()

    def retry_attention(self):
        task = self.actual_task()
        if task.get("state") in {"cli_unknown", "failed"} or (task.get("state") == "paused"
                                                             and task.get("quota_until")):
            # 待核对/等额度也是“没跑成”，人点重试就该真重跑，不能回一句“不需要人工”。
            self.auto_fail[task["id"]] = 0
            self.auto_next[task["id"]] = 0
            self.task = self.relay.retry_now(task)
            self.refresh()
            return
        if task.get("state") == "paused":
            # 暂停的任务点“重试自动”就是继续跑；clear_attention 不会把它从暂停里拉出来。
            self.task = self.relay.control(task, "resume")
            self.refresh()
            return
        if not task.get("manual_attention"):
            raise ValueError("当前任务不需要人工处理")
        self.auto_fail[task["id"]] = 0
        self.auto_next[task["id"]] = 0
        self.task = self.relay.clear_attention(task, mode="auto", step_manual=False)
        self.refresh()

    def step_manual(self):
        task = self.actual_task()
        if task.get("state") in {"cli_unknown", "failed"}:
            # 同上：这一步重跑，跑完的下一步仍按“手动”接着走。
            self.auto_fail[task["id"]] = 0
            self.auto_next[task["id"]] = 0
            self.task = self.relay._change(self.relay.retry_now(task), "step_manual", {},
                                           step_manual=True)
            self.refresh()
            return
        if task.get("state") == "paused":
            # 暂停时“只这一步手动”= 用人工模式接着做这一步。
            self.task = self.relay.control(task, "manual")
            self.refresh()
            return
        if not task.get("manual_attention"):
            raise ValueError("当前任务不需要人工处理")
        self.task = self.relay.clear_attention(task, step_manual=True)
        self.refresh()

    def resume_auto(self):
        task = self.actual_task()
        self.auto_fail[task["id"]] = 0
        self.auto_next[task["id"]] = 0
        self.task = self.relay.clear_attention(task, mode="auto", step_manual=False)
        self.refresh()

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
            raise ValueError(f"当前草稿不是发给 {planner_name((self.task or {}).get('config') or self.workflow)} 的")
        if not (draft.get("text") or "").strip() and not draft.get("files"):
            raise ValueError("草稿是空的")
        self.planner_for(task["config"]).send(self.save_draft(refresh=False), force=True)
        self.refresh()

    def web_send_cli(self):
        task = self.actual_task()
        if task["state"] != "draft":
            raise ValueError("只有「草稿待确认」时才能发送")
        draft = task["draft"]
        if draft["target"] != "executor":
            raise ValueError(f"当前草稿不是发给{executor_name((self.task or {}).get('config') or self.workflow)}的")
        if draft["kind"] != "work":
            raise ValueError(f"这条草稿不是执行任务，不能交给{executor_name((self.task or {}).get('config') or self.workflow)}")
        cli = task["config"].get("cli")
        if not cli:
            raise ValueError(f"此工作流没有配置{executor_name((self.task or {}).get('config') or self.workflow)}，不能从网页直接发送")
        if task.get("cli_disabled"):
            self.task = self.relay.enable_cli(task)
        self.executor_for(task["config"]).dispatch(self.save_draft(refresh=False))
        self.refresh()

    def web_enable_cli(self):
        task = self.actual_task()
        self.relay.enable_cli(task)
        self.refresh()

    def web_bind_workflow(self, payload):
        """网页端「执行端设置」：换执行端只重建 CLI 绑定，不动轮次与投递方式。"""
        identifier = str(payload.get("id") or "")
        workflow = self.workflow
        if identifier:
            workflow = next((item for item in self.relay.workflows()
                             if item["id"] == identifier), None)
        if not workflow:
            raise ValueError("先选择一个工作流")
        enabled = {item["kind"] for item in runtime.available(runtime.EXECUTORS) if item.get("enabled")}
        kind = str(payload.get("executor_type") or "").strip()
        if kind not in enabled:
            raise ValueError("这个执行端还没有接入")
        old = workflow.get("cli") or {}
        same_type = (old.get("type") or "") == kind
        # 同一厂商留空 = 沿用旧会话/模型（泳道头只点了个下拉，不该把会话 ID 抹掉）；
        # 换了厂商留空 = 清空，旧会话 ID 不能跨厂商沿用。
        session = str(payload.get("session") or "").strip() or (str(old.get("session") or "") if same_type else "")
        model = payload.get("model")
        if not model and same_type:
            model = old.get("model")
        if old.get("type") and old.get("type") != kind and session == str(old.get("session") or ""):
            session = ""
        self.relay.bind_executor(workflow["id"], kind,
                                 project=str(payload.get("project") or old.get("project") or ""),
                                 session=session, model=model)
        self.load_workflows(workflow["id"])
        self.refresh()
        return {"id": workflow["id"], "executor": kind}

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
        try:
            self.refresh()
        except Exception:  # noqa: BLE001
            # 刷新再出错不能把整个程序带走：一条脏事件不该让人以为“服务挂了”。
            import traceback as _trace
            self.debug_note("刷新失败（界面保持原样）：" + _trace.format_exc(limit=3).replace("\n", " | "))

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

    def new_setup(self):
        initial = (self.workflow.get("roots") or [""])[0] if self.workflow else ""
        dialog = ProvisionDialog(self.root, initial)
        if not dialog.result:
            return
        try:
            setup_id = provisioning.create(self.relay.directory, **dialog.result)
        except (OSError, ValueError, sqlite3.Error) as error:
            messagebox.showerror("无法立项", str(error), parent=self.root)
            return
        self.refresh_setups(force=True)
        self.run_setup(setup_id)

    def resume_setups(self):
        """应用重启后接回被中断的立项；已有 CLI 锁时只提示，不重复开。"""
        try:
            rows = self.relay.setups()
        except sqlite3.Error:
            return
        for item in rows:
            if item.get("state") not in {"story_running", "design_running",
                                         "story_wait", "design_wait"}:
                continue
            if item["id"] in getattr(self, "setup_running", set()):
                continue
            self.notice.configure(text=f"接回立项：{item.get('name', '')}")
            self.run_setup(item["id"])

    def setup_retries(self):
        if not hasattr(self, "_setup_retry"):
            self._setup_retry = {}
        return self._setup_retry

    def schedule_setup_retry(self, setup_id):
        """浏览器/会话被别的任务占用时，自动隔一会儿再试，不需要用户点。"""
        waits = self.setup_retries()
        count = waits.get(setup_id, 0) + 1
        if count > 60:
            waits[setup_id] = 0
            self.notice.configure(text="立项等待太久，已暂停自动重试；空闲后点「继续 / 自动推进」")
            return
        waits[setup_id] = count
        delay = min(15000 + count * 2000, 45000)
        self.root.after(delay, lambda: self.run_setup(setup_id))

    def refresh_setups(self, force=False):
        try:
            rows = self.relay.setups()
        except sqlite3.Error:
            return
        signature = digest(json.dumps([(item["id"], item["name"], item["state"], item["revision"])
                                       for item in rows], ensure_ascii=False))
        if not force and signature == self.setup_signature:
            for item in rows:
                self.update_setup_window(item)
            return
        self.setup_signature, self.setup_items = signature, rows
        self.setup_loading = True
        self.setup_list.delete(0, "end")
        for item in rows:
            self.setup_list.insert("end", f"{provisioning.STAGES.get(item['state'], item['state'])} · {item['name']}")
        self.setup_loading = False
        for item in rows:
            self.update_setup_window(item)

    def select_setup(self, event=None):
        if getattr(self, "setup_loading", False):
            return
        indexes = self.setup_list.curselection()
        if not indexes:
            return
        self.show_setup(self.setup_items[indexes[0]]["id"])

    def show_setup(self, setup_id):
        window = self.setup_windows.get(setup_id)
        if window is not None and window.winfo_exists():
            window.lift()
            window.focus_force()
            return
        setup = self.relay.get_setup(setup_id)
        window = tk.Toplevel(self.root)
        window.title(f"立项 · {setup['name']}")
        window.geometry("760x560")
        window.transient(self.root)
        body = ScrolledText(window, wrap="word", state="disabled", padx=12, pady=10)
        body.pack(fill="both", expand=True, padx=10, pady=(10, 4))
        window._body = body
        bar = ttk.Frame(window)
        bar.pack(fill="x", padx=10, pady=(0, 10))
        ttk.Button(bar, text="继续 / 自动推进", command=lambda: self.run_setup(setup_id)).pack(side="left")
        ttk.Button(bar, text="回答阻塞问题", command=lambda: self.answer_setup(setup_id)).pack(side="left", padx=6)
        ttk.Button(bar, text="打开立项目录", command=lambda: self.open_setup_dir(setup_id)).pack(side="left")
        ttk.Button(bar, text="关闭", command=window.destroy).pack(side="right")
        self.setup_windows[setup_id] = window
        self.update_setup_window(setup)

    def update_setup_window(self, setup):
        window = self.setup_windows.get(setup["id"])
        if window is None or not window.winfo_exists():
            return
        body = getattr(window, "_body", None)
        if body is None:
            return
        questions = setup.get("questions") or []
        lines = [
            f"立项：{setup['name']}", f"状态：{provisioning.STAGES.get(setup['state'], setup['state'])}",
            f"项目：{setup.get('project', '')}", f"用户诉求：{setup.get('goal', '')}",
            f"豆包会话：{(setup.get('doubao') or {}).get('session', '未创建')}",
            f"ChatGPT 会话：{(setup.get('chatgpt') or {}).get('url', '未创建')}",
            f"故事：{(setup.get('story') or {}).get('path', '未生成')}",
            f"设计：{(setup.get('design') or {}).get('path', '未生成')}",
            f"工作流：{setup.get('workflow_id') or '未创建'}",
        ]
        if setup.get("blocking"):
            lines += ["", "阻塞故事：" + "、".join(setup["blocking"])]
        if questions:
            lines += ["", "待回答问题："] + [
                f"{item['id']} · {'[BLOCKING]' if item['blocking'] else '[NONBLOCKING]'} {item['text']}"
                for item in questions]
        if setup.get("error"):
            lines += ["", f"失败原因：{setup['error']}"]
        if (setup.get("design") or {}).get("warning"):
            lines += ["", f"设计警告：{setup['design']['warning']}"]
        if setup.get("state") in {"story_wait", "design_wait"}:
            lines += ["", "正在等另一边（豆包会话或 ChatGPT 浏览器）空闲",
                      "已经自动排队重试，空闲后会自己往下走，不用手动点。"]
        elif setup.get("state") in {"story_running", "design_running"}:
            lines += ["", "后台正在跑，完成后这个窗口会自动更新。"]
        elif setup.get("state") in {"story_answer", "story_ready", "design_ready", "failed"}:
            lines += ["", "点「继续 / 自动推进」进入下一阶段。"]
        body.configure(state="normal")
        body.delete("1.0", "end")
        body.insert("1.0", "\n".join(lines))
        body.configure(state="disabled")

    def open_setup_dir(self, setup_id):
        folder = self.relay.setup_dir(setup_id)
        os.startfile(str(folder))

    def run_setup(self, setup_id):
        self.setup_running = getattr(self, "setup_running", set())
        if setup_id in self.setup_running:
            self.notice.configure(text="立项正在运行，完成后会自动刷新")
            return
        self.setup_running.add(setup_id)

        def work():
            output = None
            runner = None
            try:
                runner = provisioning.Provisioner(self.relay.directory, setup_id)
                current = runner.relay.get_setup(setup_id)
                if current["state"] in {"failed", "story_ready", "design_ready",
                                        "story_wait", "design_wait"}:
                    runner.retry()
                output = runner.run()
            except (OSError, ValueError, KeyError, sqlite3.Error) as error:
                output = {"id": setup_id, "state": "failed", "error": str(error)}
            finally:
                if runner:
                    try:
                        runner.close()
                    except sqlite3.Error:
                        pass
                self.root.after(0, lambda: self.setup_done(setup_id, output))

        threading.Thread(target=work, daemon=True).start()

    def setup_done(self, setup_id, result):
        self.setup_running.discard(setup_id)
        self.refresh_setups(force=True)
        state = (result or {}).get("state")
        if state == "ready":
            self.setup_retries().pop(setup_id, None)
            self.load_workflows(result.get("workflow_id"))
            self.tabs.select(self.board_tab)
            self.notice.configure(text=f"立项完成：{result.get('name', '')}")
        elif state == "story_answer":
            self.setup_retries().pop(setup_id, None)
            self.notice.configure(text=f"{executor_name(self.config)}提了新问题，点「回答阻塞问题」后自动继续")
        elif state in {"story_wait", "design_wait"}:
            self.notice.configure(text="等另一边空闲，稍后自动重试…")
            self.show_setup(setup_id)
            self.schedule_setup_retry(setup_id)
        elif state in {"story_running", "design_running"}:
            self.notice.configure(text="后台还在跑，完成会自动刷新")
            self.show_setup(setup_id)
        elif state == "failed":
            self.setup_retries().pop(setup_id, None)
            self.notice.configure(text=f"立项失败：{(result or {}).get('error', '')[:60]}")
            self.show_setup(setup_id)

    def answer_setup(self, setup_id):
        setup = self.relay.get_setup(setup_id)
        questions = [item for item in setup.get("questions") or [] if item.get("blocking")]
        if setup["state"] != "story_answer" or not questions:
            messagebox.showinfo("没有待回答问题", "当前立项没有需要回答的阻塞问题。", parent=self.root)
            return
        answers = {}
        for item in questions:
            value = simpledialog.askstring(setup["name"], item["text"], parent=self.root)
            if value is None:
                return
            answers[item["id"]] = value.strip()
        self.setup_running = getattr(self, "setup_running", set())
        if setup_id in self.setup_running:
            self.notice.configure(text="立项正在运行，完成后会自动刷新")
            return
        self.setup_running.add(setup_id)

        def work():
            output = None
            runner = None
            try:
                runner = provisioning.Provisioner(self.relay.directory, setup_id)
                output = runner.answer(answers)
                if output.get("state") == "design_running":
                    output = runner.run()
            except (OSError, ValueError, KeyError, sqlite3.Error) as error:
                output = runner._fail(str(error)) if runner else {"id": setup_id, "state": "failed", "error": str(error)}
            finally:
                if runner:
                    try:
                        runner.close()
                    except sqlite3.Error:
                        pass
                self.root.after(0, lambda: self.setup_done(setup_id, output))

        threading.Thread(target=work, daemon=True).start()

    def build_board(self, parent):
        head = tk.Frame(parent, bg="#ffffff", padx=16, pady=11)
        head.pack(fill="x")
        left = tk.Frame(head, bg="#ffffff")
        left.pack(side="left", fill="x", expand=True)
        self.board_title = tk.Label(left, text="工作看板", bg="#ffffff", fg="#171d29",
                                    font=("Microsoft YaHei UI", 16, "bold"), anchor="w")
        self.board_title.pack(anchor="w")
        self.board_sub = tk.Label(left, text="", bg="#ffffff", fg="#8a93a3",
                                  font=("Microsoft YaHei UI", 9), anchor="w")
        self.board_sub.pack(anchor="w", pady=(3, 0))
        self.board_stats = tk.Label(head, text="", bg="#ffffff", fg="#596273",
                                    font=("Microsoft YaHei UI", 9, "bold"), anchor="e")
        self.board_stats.pack(side="right", padx=(12, 0))
        self.board_new = tk.Button(head, text="+ 新建故事", command=self.add_story,
                                   bg="#e8f6ef", fg="#247454", relief="flat", bd=0,
                                   padx=10, pady=4, cursor="hand2", state="disabled",
                                   font=("Microsoft YaHei UI", 8, "bold"))
        self.board_new.pack(side="right", padx=(10, 0))

        self.board_body = tk.Frame(parent, bg=BOARD_BG, padx=6, pady=8)
        self.board_body.pack(fill="both", expand=True)
        for index in range(6):
            self.board_body.columnconfigure(index, weight=1, uniform="board")
        self.board_body.rowconfigure(0, weight=1)

    def refresh_board(self):
        if not hasattr(self, "board_body"):
            return
        if hasattr(self, "board_new"):
            self.board_new.configure(state="normal" if self.workflow else "disabled")
        try:
            board = self.relay.board(None)
            signature = digest(json.dumps(board, ensure_ascii=False, sort_keys=True, default=str))
        except (ValueError, sqlite3.Error):
            board, signature = None, "empty"
        if signature == self.board_signature:
            return
        self.board_signature = signature
        if not board:
            self.board_title.config(text="工作看板")
            self.board_sub.config(text="还没有工作流。先新建一个工作流，卡片会出现在需求池。")
            self.board_stats.config(text="")
            for child in self.board_body.winfo_children():
                child.destroy()
            tk.Label(self.board_body, text="还没有工作流", bg=BOARD_BG, fg="#8a93a3",
                     font=("Microsoft YaHei UI", 12)).grid(row=0, column=0, columnspan=6, pady=80)
            return
        self.board_title.config(text=f"工作看板 · {board['workflow']['name']}")
        running = sum(column["count"] for column in board["columns"] if column["key"] == "running")
        review = sum(column["count"] for column in board["columns"] if column["key"] == "review")
        done = sum(column["count"] for column in board["columns"] if column["key"] == "done")
        self.board_sub.config(
            text=f"{board['workflow_count']} 个工作流 · {board['count']} 张卡 · 阻塞 {board['blocked']}")
        self.board_stats.config(text=f"执行中 {running}    待验收 {review}    已完成 {done}")
        for child in self.board_body.winfo_children():
            child.destroy()
        for index, column in enumerate(board["columns"]):
            self.make_board_column(self.board_body, index, column)

    def make_board_column(self, parent, index, column):
        accent, pale, ink = BOARD_COLORS[column["key"]]
        frame = tk.Frame(parent, bg=BOARD_COLUMN_BG, highlightthickness=1,
                         highlightbackground="#dde1e8", bd=0)
        frame.grid(row=0, column=index, sticky="nsew", padx=(0, 4))
        head = tk.Frame(frame, bg=BOARD_COLUMN_BG, padx=9, pady=8)
        head.pack(fill="x")
        tk.Frame(head, bg=accent, width=6, height=6).pack(side="left", padx=(0, 6))
        tk.Label(head, text=column["label"], bg=BOARD_COLUMN_BG, fg="#354052",
                 font=("Microsoft YaHei UI", 9, "bold")).pack(side="left")
        tk.Label(head, text=str(column["count"]), bg="#dfe3e9", fg="#586274",
                 font=("Microsoft YaHei UI", 8, "bold"), padx=5, pady=1).pack(side="left", padx=5)
        if column["wip"]:
            tk.Label(head, text=column["wip"], bg=BOARD_COLUMN_BG, fg="#8f98a8",
                     font=("Microsoft YaHei UI", 7)).pack(side="right")

        body = tk.Frame(frame, bg=BOARD_COLUMN_BG)
        body.pack(fill="both", expand=True, padx=(7, 5), pady=(0, 8))
        canvas = tk.Canvas(body, bg=BOARD_COLUMN_BG, highlightthickness=0, bd=0)
        scroll = ttk.Scrollbar(body, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=scroll.set)
        canvas.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        inner = tk.Frame(canvas, bg=BOARD_COLUMN_BG)
        window = canvas.create_window((0, 0), window=inner, anchor="nw")
        inner.bind("<Configure>", lambda event, c=canvas: c.configure(scrollregion=c.bbox("all")))
        canvas.bind("<Configure>", lambda event, c=canvas, w=window: c.itemconfigure(w, width=event.width))
        canvas.bind("<MouseWheel>", lambda event, c=canvas: c.yview_scroll(int(-event.delta / 120), "units"))
        if not column["cards"]:
            tk.Label(inner, text="暂无卡片", bg=BOARD_COLUMN_BG, fg="#9aa3b1",
                     font=("Microsoft YaHei UI", 9)).pack(fill="x", pady=24)
        for card in column["cards"]:
            self.make_board_card(inner, card, pale, ink)

    def make_board_card(self, parent, card, pale, ink):
        blocked = card.get("blocked")
        border = "#eaa9b4" if blocked else "#dfe3e9"
        frame = tk.Frame(parent, bg="#ffffff", highlightthickness=1,
                         highlightbackground=border, bd=0, padx=8, pady=7)
        frame.pack(fill="x", pady=(0, 6))
        top = tk.Frame(frame, bg="#ffffff")
        top.pack(fill="x")
        kind = {"story": "US", "slice": "SL", "workflow": "WF"}.get(card.get("type"), "WF")
        tk.Label(top, text=kind, bg="#f0efff" if kind == "US" else "#eaf3ff" if kind == "SL" else "#f0f2f5",
                 fg="#5b59b8" if kind == "US" else "#3977bd" if kind == "SL" else "#70798a",
                 font=("Microsoft YaHei UI", 7, "bold"), padx=4, pady=1).pack(side="left")
        priority = card.get("priority") if kind != "WF" else "WF"
        fg, bg = PRIORITY_COLORS.get(priority, ("#70798a", "#f0f2f5"))
        tk.Label(top, text=priority, bg=bg, fg=fg, font=("Microsoft YaHei UI", 7, "bold"),
                 padx=4, pady=1).pack(side="left", padx=4)
        tk.Label(top, text=str(card.get("id", ""))[:14],
                 bg="#ffffff", fg="#9aa3b2", font=("Consolas", 7)).pack(side="right")
        title = tk.Label(frame, text=card.get("title") or "未命名卡片", bg="#ffffff", fg="#1f2633",
                         justify="left", anchor="w", wraplength=124,
                         font=("Microsoft YaHei UI", 9, "bold"))
        title.pack(fill="x", pady=(5, 0))
        meta = []
        if card.get("round"):
            meta.append(f"第 {card['round']} 轮")
        if card.get("state"):
            meta.append(state_label(card["state"], card.get("config")))
        elif card.get("status_label"):
            meta.append(card["status_label"])
        if meta:
            tk.Label(frame, text=" · ".join(meta), bg="#ffffff", fg="#7a8495", justify="left",
                     anchor="w", wraplength=124, font=("Microsoft YaHei UI", 8)).pack(fill="x", pady=(3, 0))
        if blocked:
            tk.Label(frame, text="阻塞：" + (card.get("blocked_reason") or "需要人工"),
                     bg="#fff1f3", fg="#ad3c51", justify="left", anchor="w", wraplength=124,
                     font=("Microsoft YaHei UI", 7, "bold"), padx=5, pady=3).pack(fill="x", pady=(5, 0))
        foot = tk.Frame(frame, bg="#ffffff")
        foot.pack(fill="x", pady=(6, 0))
        tk.Label(foot, text=card.get("workflow_name") or "", bg="#ffffff", fg="#98a1b1",
                 font=("Microsoft YaHei UI", 7)).pack(side="left")
        tk.Label(foot, text="查看 →", bg="#ffffff", fg=ink, font=("Microsoft YaHei UI", 7, "bold")).pack(side="right")
        actions = []
        if kind != "WF":
            if blocked:
                actions.append(("解除阻塞", "#eef1f5", "#4d586b",
                                lambda item=card["id"]: self.board_action(item, unblock=True)))
            elif card.get("status") == "design":
                actions.append(("批准入队", "#e8f6ef", "#247454",
                                lambda item=card["id"]: self.board_action(item, "ready")))
            elif card.get("status") == "ready":
                actions.append(("开始执行", "#e8f6ef", "#247454",
                                lambda item=card["id"]: self.board_action(item, "running")))
            elif card.get("status") == "running":
                actions.append(("提交验收", "#fff2df", "#a76320",
                                lambda item=card["id"]: self.board_action(item, "review")))
            elif card.get("status") == "review":
                actions.append(("验收通过", "#e8f6ef", "#247454",
                                lambda item=card["id"]: self.board_action(item, "done")))
                actions.append(("退回返工", "#fdecef", "#b33b51",
                                lambda item=card["id"]: self.board_action(item, "ready")))
        if actions:
            rack = tk.Frame(frame, bg="#ffffff")
            rack.pack(fill="x", pady=(6, 0))
            for label, bg, fg, action in actions:
                tk.Button(rack, text=label, command=action, bg=bg, fg=fg, relief="flat",
                          bd=0, padx=6, pady=3, cursor="hand2",
                          font=("Microsoft YaHei UI", 7, "bold")).pack(side="left", padx=(0, 4))
        for widget in [frame, top, title, foot]:
            widget.configure(cursor="hand2")
        self.bind_board_click(frame, card.get("workflow"))

    def _card_queue_file(self):
        return self.relay.directory / "card-queue.json"

    def load_card_queue(self):
        """排队的卡片要能熬过重启：人点过一次「开始」，不该因为我在后台重启就丢掉。"""
        try:
            data = json.loads(self._card_queue_file().read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return {}
        return {str(key): str(value) for key, value in data.items()} if isinstance(data, dict) else {}

    def save_card_queue(self):
        try:
            self._card_queue_file().write_text(
                json.dumps(getattr(self, "card_queue", {}) or {}, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass

    def queue_card(self, workflow_id, item_id):
        """这条工作流正在跑别的轮次：把卡片排上，等它落地就自动开工，别让人先停掉在手的工作。"""
        queue = getattr(self, "card_queue", None)
        if queue is None:
            queue = self.card_queue = self.load_card_queue()
        queue[workflow_id] = item_id
        self.save_card_queue()
        try:
            self.relay.promote_ready(item_id)
        except (ValueError, KeyError):
            pass
        self.notice.configure(text=f"{item_id} 已排队：这一轮结束就自动开始，不用先停它")

    def flush_card_queue(self):
        queue = getattr(self, "card_queue", None)
        if queue is None:
            queue = self.card_queue = self.load_card_queue()
        if not queue:
            return False
        started = False
        for workflow_id, item_id in list(queue.items()):
            busy = [task for task in self.relay.active_tasks()
                    if (task.get("config") or {}).get("id") == workflow_id]
            if busy:
                continue
            item = self.relay.get_item(item_id) if item_id else None
            if not item or item.get("task_id"):
                queue.pop(workflow_id, None)
                continue
            if item.get("status") != "ready":
                # 卡已经不在「待执行」（被验收关掉、或被人工挪走）：留着只会每拍重试一次、
                # 永远开工不了，还一句话都不说。
                queue.pop(workflow_id, None)
                self.notice.configure(text=f"{item_id} 排队作废：它现在是「{item.get('status')}」，不是待执行")
                continue
            workflow = next((entry for entry in self.relay.workflows()
                             if entry["id"] == workflow_id), None)
            if not workflow:
                queue.pop(workflow_id, None)
                continue
            goal = f"{item['id']} {item['title']}"
            if item.get("acceptance"):
                goal += f"\n验收标准：{item['acceptance']}"
            try:
                self.relay.start(workflow, goal, "planner", item_id=item_id)
            except ValueError as error:
                queue.pop(workflow_id, None)
                self.notice.configure(text=f"{item_id} 排队没能开工：{error}")
                continue
            queue.pop(workflow_id, None)
            started = True
            self.notice.configure(text=f"{item_id} 已开工（排在这一轮之后）")
        self.save_card_queue()
        return started

    def board_action(self, item_id, status=None, unblock=False):
        error = None
        queued = ""
        try:
            if unblock:
                self.relay.unblock_item(item_id)
            elif status == "running":
                item = self.relay.get_item(item_id)
                if not item.get("task_id"):
                    workflow = next((entry for entry in self.workflows
                                     if entry["id"] == item["workflow"]), None)
                    if not workflow:
                        raise ValueError("找不到卡片所属的工作流")
                    goal = f"{item['id']} {item['title']}"
                    if item.get("acceptance"):
                        goal += f"\n验收标准：{item['acceptance']}"
                    try:
                        self.relay.start(workflow, goal, "planner", item_id=item_id)
                    except ValueError as problem:
                        if "没结束的任务" not in str(problem) and "仍有任务" not in str(problem):
                            raise
                        # 点「开始」不是要被顶回来：把它排上队，等这一轮落地自己开工。
                        self.queue_card(workflow["id"], item_id)
                        error = None
                        queued = f"{item_id} 已排队，这一轮结束就自动开始"
                else:
                    self.relay.move_item(item_id, status, actor="human", approved=True,
                                         note="看板人工操作")
            else:
                self.relay.move_item(item_id, status, actor="human", approved=True,
                                     note="看板人工操作")
        except ValueError as problem:
            error = str(problem)
        self.refresh()
        if error:
            self.notice.configure(text=f"看板：{error}")
            return error
        return {"notice": queued} if queued else None

    def bind_board_click(self, widget, workflow_id):
        def click(event=None):
            self.open_board_card(workflow_id)
        def bind_tree(item):
            if isinstance(item, tk.Button):
                return
            item.bind("<Button-1>", click)
            for child in item.winfo_children():
                try:
                    child.configure(cursor="hand2")
                except tk.TclError:
                    pass
                bind_tree(child)
        bind_tree(widget)

    def add_story(self):
        if not self.workflow:
            return
        dialog = StoryDialog(self.root)
        if not dialog.result:
            return
        story = dialog.result
        existing = [item for item in self.relay.items(self.workflow["id"])
                    if item.get("type") != "workflow" and item.get("type") != "slice"]
        used = {item.get("id") for item in self.relay.items(self.workflow["id"])}
        number = len(existing) + 1
        while f"US-{number:02d}" in used:
            number += 1
        try:
            self.relay.save_item(self.workflow, {
                "id": f"US-{number:02d}", "type": "story", "status": "backlog",
                "title": story["title"], "priority": story["priority"],
                "acceptance": story.get("acceptance", ""), "note": story.get("note", ""),
                "position": len(existing) + 1,
            }, event="story_created")
        except ValueError as error:
            messagebox.showerror("无法新建故事", str(error), parent=self.root)
            return
        self.refresh()

    def open_board_card(self, workflow_id):
        if not workflow_id:
            return
        match = next((index for index, item in enumerate(self.workflows)
                      if item["id"] == workflow_id), None)
        if match is None:
            return
        self.workflow_list.selection_clear(0, "end")
        self.workflow_list.selection_set(match)
        self.workflow_list.see(match)
        self.select_workflow()

    def select_workflow(self, event=None):
        indexes = self.workflow_list.curselection()
        if not indexes:
            # 列表重建 / 隐藏窗口时会短暂没有选中项。这不是“用户取消了选择”，
            # 照字面执行会把刚选好的工作流清成“暂无工作流”。
            return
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

    def planner_for(self, config=None):
        return self.planners.get(config)

    def executor_for(self, config=None):
        return self.executors.get(config)

    def cleanup_files(self):
        self.cleanup_at = time.monotonic() + 24 * 3600

        def run():
            try:
                maintenance.cleanup(self.relay)
            except (OSError, ValueError, sqlite3.Error):
                pass

        threading.Thread(target=run, daemon=True).start()

    def tick(self):
        try:
            changed = False
            setup_status = None
            for adapter in self.planners.all():
                setup_status = adapter.poll_setup() or setup_status
                adapter.poll_idle()
            if setup_status:
                messagebox.showerror("浏览器未打开", "请检查 Chrome 安装和专用窗口状态", parent=self.root)
            now = time.monotonic()
            if now >= self.cleanup_at:
                self.cleanup_files()
            try:
                self.maybe_finish_reports(now)
            except Exception as error:  # 报告写不出来不能拖垮整轮 tick
                self.debug_note(f"结项报告步骤异常：{error}")
            for task in self.relay.active_tasks():
                try:
                    planner = self.planner_for(task["config"])
                    executor = self.executor_for(task["config"])
                    if task["state"] in {"cli_running", "cli_unknown"}:
                        updated = executor.poll(task)
                        draft = updated.get("draft") or {}
                        if (updated["state"] == "draft" and draft.get("target") == "planner" and not draft.get("warnings")
                                and updated["config"].get("chatgpt_after_cli")
                                and run_mode(updated["config"]) == "auto"):
                            try:
                                updated = planner.send(updated)
                            except (OSError, ValueError) as error:
                                updated = self.relay.defer_web(updated, str(error))
                    elif task["state"] == "web_running":
                        if self.relay.web_overdue(task):
                            # 网页卡住（上传/发送没回执）不能按整轮时限干等两小时：
                            # 取消这次投递，交给“自己去会话核对”那条路判断发没发出去。
                            updated = planner.cancel(task, "网页投递超过 5 分钟没有回执，已自动取消并核对")
                        else:
                            updated = planner.poll(task)
                        if updated["state"] == "draft" and updated.get("reason"):
                            # 网页没投出去（窗口崩了、验证没过、页面卡住）：先自己重试几次，
                            # 只有真的只能人来过（比如网页验证）才立刻叫人，别一失败就弹。
                            if self.worth_retrying(task["id"], updated["reason"]):
                                updated = self.retry_later(updated, updated["reason"], now)
                            else:
                                updated = self.relay.attention(updated, updated["reason"])
                    elif run_mode(task["config"]) == "auto" and (
                            not task.get("manual_attention")
                            or (task["state"] == "paused" and self.resumable(task))
                            or self.dispatchable(task)):
                        updated = self.auto_step(task, now)
                    else:
                        updated = self.relay.expire(task)
                except Exception as problem:
                    # 自动推进自己出意外（比如草稿类型没登记）时，把任务停在这一步等人看，
                    # 不要每个 tick 弹一次 Windows 对话框把人淹了。
                    updated = task
                    try:
                        self.relay.attention(self.relay.get_task(task["id"]),
                                             f"自动推进出错：{problem}")
                    except Exception:
                        pass
                if updated["state"] == "accepted" and task["state"] != "accepted":
                    # 刚验收完的这件事记下来：不管界面当前选的是哪个工作流，
                    # 都要把这条链的下一张卡接上。
                    self.chain_pending = updated
                changed |= self.workflow is not None and task["config"]["id"] == self.workflow["id"] and updated != task
                if updated["config"] != task["config"]:
                    self.reload_current_workflow()
            if self.flush_card_queue():
                changed = True
            if self.maybe_chain_next(now):
                changed = True
            if self.maybe_reopen_after_stop(now):
                changed = True
            if changed:
                self.refresh()
            else:
                others = [item for item in self.relay.active_tasks()
                          if not self.task or item["id"] != self.task["id"]]
                signature = tuple((item["id"], item["state"], item["round"]) for item in others)
                if signature != getattr(self, "parallel_signature", None):
                    self.show_parallel(others)
        finally:
            try:
                self.publish_state()
            except Exception:
                pass
            self.root.after(1000 if self.executors.busy() or self.planners.busy() else 5000, self.tick)

    def accepted_backlog(self):
        """找出“上一件事已经验收、这条链还没接下一张卡”的工作流。"""
        for config in self.relay.workflows():
            try:
                tasks = self.relay.get_tasks(config["id"])
                if not tasks:
                    continue
                latest = self.relay.expire(tasks[0])
                if latest.get("state") != "accepted":
                    continue
                if run_mode(latest.get("config") or config) != "auto":
                    continue
                # 轮到一条没切片的故事就先补一条，否则这条链永远“暂无待执行切片”。
                self.relay.fill_queue(config["id"])
                if self.relay.next_auto_item(config["id"]):
                    return latest
            except (ValueError, KeyError, IndexError):
                continue
        return None

    def maybe_chain_next(self, now):
        """一张卡验收通过后，自动接着起下一张卡，不用人每次再点一下。

        只在自动模式、且上一件事是真的「验收通过」时才接；人手动停掉的（stopped）
        不接，避免把用户有意叫停的工作又拉起来。
        """
        if not self.workflow:
            return False
        if now < self.auto_chain_at:
            return False
        task = getattr(self, "chain_pending", None) or self.actual_task()
        auto_ready = bool(task) and task.get("state") == "accepted" \
            and run_mode(task.get("config") or {}) == "auto"
        if not auto_ready:
            # 当前选中的可能是别的项目（甚至手动项目）：自动链不能因此停摆，
            # 要从库里把“验收完但还没接下一张”的自动工作流捞回来。
            task = self.accepted_backlog() or task
        if not task or task.get("state") != "accepted":
            return False
        if run_mode(task.get("config") or {}) != "auto":
            return False
        workflow = task.get("config") or self.workflow
        self.relay.fill_queue(workflow["id"])
        item = self.relay.next_auto_item(workflow["id"])
        if not item:
            self.chain_pending = None
            return False
        try:
            card = self.relay.promote_ready(item["id"])
            goal = card.get("title") or "按需求卡推进"
            kids = [other["title"] for other in self.relay.items(workflow["id"])
                    if other.get("parent") == item["id"] and other.get("title")]
            if kids:
                goal = goal + "：\n" + "\n".join(f"- {title}" for title in kids)
            started = self.relay.start(workflow, goal, "planner", item["id"])
            if self.workflow and workflow["id"] == self.workflow["id"]:
                self.task = started
            self.chain_pending = None
            self.auto_chain_at = now + 20
            self.debug_note(f"自动接下一张卡 {item['id']}：{card.get('title')}")
            return True
        except (OSError, ValueError, KeyError) as error:
            # 接不上就隔一会儿再试，别每个 tick 都撞一次，也别把用户界面弹满。
            self.auto_chain_at = now + 60
            self.debug_note(f"自动接卡失败：{error}")
            return False

    def maybe_reopen_after_stop(self, now):
        """ChatGPT 判了 STOP 之后，流程不替它收尾：把这一轮证据原样送回去，请它自己给方向。

        返工、降标、拆卡、收部分完成，都是内容决定，只由 planner 来下；这里只负责把问题递到它面前。
        """
        if now < self.auto_stop_at:
            return False
        for task in self.relay.stop_pending():
            if run_mode(task.get("config") or {}) != "auto":
                continue
            try:
                opened = self.relay.reopen_after_stop(task)
            except (OSError, ValueError, KeyError) as error:
                # 这一轮压根没有报告可回放：再等也不会自己长出来，摆到任务页上让人决定。
                if "没有可交回的执行报告" in str(error):
                    self.relay.attention(
                        task, "规划端判了 STOP，但这一轮没有可交回的执行报告。要么让它重新给方向，要么直接收尾。")
                    self.auto_stop_at = now + 600
                    self.debug_note(f"STOP 后没有报告可交回，已摆到任务页：{error}")
                    continue
                # 同一条链上还有别的活在接受（或者裁决次数用完）：隔一会儿再问，别每个 tick 撞一次。
                self.auto_stop_at = now + 60
                self.debug_note(f"STOP 后提请裁决未发出：{error}")
                continue
            self.auto_stop_at = now + 20
            if self.workflow and opened["config"]["id"] == self.workflow["id"]:
                self.task = opened
            self.debug_note("STOP 后已把裁决权交回 ChatGPT，等它给下一步")
            return True
        return False

    def auto_step(self, task, now):
        """自动模式：仍用同一套协议和草稿，只替用户点发送、取回复。"""
        if task.get("step_manual"):
            return self.relay.expire(task)
        quota_until = float(task.get("quota_until") or 0)
        if quota_until:
            # 执行端额度耗尽：到点之前一次都别再试，试一次就是白撞一次墙。
            if time.time() < quota_until:
                return self.relay.expire(task)
            task = self.relay._change(task, "quota_resume", {"waited": int(time.time() - quota_until)},
                                      state="draft" if task["state"] == "paused" else task["state"],
                                      resume="", reason="", quota_until=0, auto_resume=0, auto_retry=0)
            self.debug_note(f"额度恢复，接着跑 {task['id']}")
        state, task_id = task["state"], task["id"]
        if state == "draft":
            return self.auto_dispatch(task, now)
        if state in {"planning", "reviewing"}:
            # 自动模式下“等待 ChatGPT 方案/审阅”就是要去读回复，不再要求先手动导入一次。
            if now >= self.auto_next.get(task_id, 0) and not self.auto_reading:
                self.auto_read_chatgpt(task)
            return task
        if state == "executing" and task.get("history_import"):
            if now >= self.auto_next.get(task_id, 0) and not self.reading_history:
                self.auto_next[task_id] = now + 10
                self.read_history(task)
            return task
        if state == "cli_unknown":
            # 已判“待核对”的不再反复打人工提示：只要日志里后来冒出新结果，poll 会自动补收。
            if not task.get("manual_attention"):
                return self.relay.attention(task, task.get("reason") or "这一步需要人工核对")
            return task
        if state == "pending":
            # 结果不明时自己去会话里核对：发出了就继续等回复，没发出就重发，
            # 不再把“你去网页看一眼”甩给用户。
            self.debug_note(f"pending tick {task_id} next={self.auto_next.get(task_id)} busy={task_id in self.auto_verifying} manual={task.get('step_manual')}")
            if task.get("step_manual"):
                return task
            if now >= self.auto_next.get(task_id, 0) and task_id not in self.auto_verifying:
                self.auto_verify_sent(task)
            return task
        if state == "paused":
            return self.auto_resume(task, now)
        return self.relay.expire(task)

    def resumable(self, task):
        """这条暂停是机器自己接着跑就行，还是必须人来定？"""
        reason = task.get("reason") or ""
        if task.get("step_manual") or not task.get("resume"):
            return False
        # ChatGPT 主动 PAUSE 是在等人回话（授权、口径），不是时钟问题：
        # 自动续跑只会把一份没人回应的等待翻来覆去烧时间，交给人。
        if "请求用户决策" in reason:
            return False
        return not any(word in reason for word in ("用户已暂停", "额度", "验证"))

    def dispatchable(self, task):
        """草稿已经写好了，只是被“人工关注”挂着：自动模式该把它发出去，别留一份稿子等人点。

        用户自己喊停、网页验证、重试次数用完，这几种仍然不碰。
        """
        if task.get("step_manual") or task["state"] != "draft":
            return False
        draft = task.get("draft") or {}
        if draft.get("target") not in {"planner", "executor"}:
            return False
        if not (draft.get("text") or "").strip() and not draft.get("files"):
            return False
        reason = task.get("reason") or ""
        if any(word in reason for word in ("用户已暂停", "验证")):
            return False
        return int(self.auto_fail.get(task["id"], 0) or 0) < AUTO_RETRY_LIMIT

    def auto_resume(self, task, now):
        """自动模式下，被“打扰”停下来的活自己接着跑，不用人再点一次继续。

        两条红线：用户自己喊停的不复活；额度/验证这类必须人处理的不硬冲。
        """
        if now < self.auto_next.get(task["id"], 0):
            return task
        if not self.resumable(task):
            return task
        reason = task.get("reason") or ""
        tries = int(task.get("auto_resume") or 0)
        if tries >= 2:
            return self.relay.attention(task, f"{reason}（自动续跑 {tries} 次仍没跑成，交给人看）")
        try:
            if "时限" in reason:
                # 单轮时限到了不算失败，只是这一步还没跑完：自己续命再接着跑。
                task = self.relay.extend(task, 30)
            resumed = self.relay.control(task, "resume")
            if resumed.get("manual_attention"):
                # 暂停时挂上的人工标记要一起摘掉，否则任务回到草稿又被挡在自动推进外面。
                resumed = self.relay.clear_attention(resumed, mode="auto", step_manual=False)
            resumed = self.relay._change(resumed, "auto_resumed", {"tries": tries + 1},
                                         auto_resume=tries + 1)
        except ValueError as error:
            return self.relay.attention(task, str(error))
        self.auto_next[task["id"]] = now + 15
        self.debug_note(f"自动续跑 {task['id']}：{reason[:40]}")
        return resumed

    def backoff(self, task_id):
        """自动推进失败后的等待时间，统一取 relay.BACKOFF，别在调用点各写一个数字。"""
        fails = int(self.auto_fail.get(task_id, 0) or 0)
        return BACKOFF[min(fails, len(BACKOFF) - 1)]

    def worth_retrying(self, task_id, text):
        """这个错是我自己能碰运气修好的，还是真的只能人来定？"""
        if "验证" in text:
            # 网页验证必须有人过一下；自动重试只会把保留窗口关掉重开，白烧三次。
            return False
        tries = int(self.auto_fail.get(task_id, 0) or 0)
        if any(word in text for word in ("正在", "另一条", "等待")):
            # 浏览器被占用也要有上限，否则锁一旦漏放就是无限“正在使用”。
            return tries < CONTENTION_LIMIT
        return tries < AUTO_RETRY_LIMIT

    def retry_later(self, task, text, now):
        """记下这次失败、排下次重试，并把原因留在任务上（日志里能看见第几次）。"""
        tries = int(self.auto_fail.get(task["id"], 0) or 0) + 1
        self.auto_fail[task["id"]] = tries
        self.auto_next[task["id"]] = now + self.backoff(task["id"])
        return self.relay.defer_web(task, f"{text}（第 {tries} 次自动重试）")

    def auto_dispatch(self, task, now):
        task_id, draft = task["id"], task.get("draft") or {}
        if now < self.auto_next.get(task_id, 0):
            return task
        target = draft.get("target")
        if target == "planner":
            if not (draft.get("text") or "").strip() and not draft.get("files"):
                return self.relay.attention(task, "草稿是空的，自动发送已暂停")
            if self.last_planner_digest(task) is None and task_id not in self.auto_baseline:
                if not self.auto_reading:
                    self.auto_baseline_read(task)
                self.auto_next[task_id] = now + self.backoff(task_id)
                return task
            if task_id in self.auto_sending:
                return task
            # 投递一次要等浏览器两分钟，绝不能在界面线程里干等：那会把整个网页卡住。
            self.auto_sending.add(task_id)
            self.auto_next[task_id] = now + CHATGPT_POLL_SECONDS
            box = queue.Queue(1)
            planner = self.planner_for(task["config"])

            def deliver():
                try:
                    box.put((planner.send(task, force=True), ""))
                except Exception as problem:
                    box.put((None, str(problem) or "投递失败"))

            def landed():
                try:
                    updated, problem = box.get_nowait()
                except queue.Empty:
                    self.root.after(200, landed)
                    return
                self.auto_sending.discard(task_id)
                try:
                    current = self.relay.expire(self.relay.get_task(task_id))
                    if updated is None:
                        if self.worth_retrying(task_id, problem):
                            self.retry_later(current, problem, time.monotonic())
                        else:
                            self.relay.attention(current, problem)
                    else:
                        self.auto_fail[task_id] = 0
                except Exception:
                    pass
                self.refresh()

            threading.Thread(target=deliver, name="relay-send", daemon=True).start()
            self.root.after(200, landed)
            return task
        if target != "executor":
            return self.relay.attention(task, "这条草稿不知道该发给谁，已转人工")
        if draft.get("kind") != "work":
            return self.relay.attention(task, "这条不是执行任务，自动投递已暂停")
        if not task["config"].get("cli"):
            label = runtime.executor_label(runtime.executor_kind(task["config"]))
            return self.relay.attention(task, f"工作流没有配置{label}，自动发送需要人工处理")
        if task.get("cli_disabled"):
            label = runtime.executor_label(runtime.executor_kind(task["config"]))
            return self.relay.attention(task, f"{label} 已被接管或停用，自动发送已暂停")
        try:
            updated = self.executor_for(task["config"]).dispatch(task)
        except (OSError, ValueError) as error:
            text = str(error)
            if self.worth_retrying(task_id, text):
                return self.retry_later(task, text, now)
            return self.relay.attention(task, text)
        self.auto_next[task_id] = now + 5
        return updated

    def auto_baseline_read(self, task):
        """首轮先记下会话里已有的最后一条回复，再发送，避免把旧回复当成本轮结果。"""
        task_id = task["id"]
        self.auto_reading.add(task_id)
        result = queue.Queue(1)
        planner = self.planner_for(task["config"])

        def read():
            try:
                payload, history = planner.read(task["config"], "assistant")
                result.put((payload, history))
            except Exception as error:
                result.put(("", {"error": str(error) or "读不到已有回复"}))
        def finish():
            try:
                payload, history = result.get_nowait()
            except queue.Empty:
                self.root.after(150, finish)
                return
            self.auto_reading.discard(task_id)
            reason = (history or {}).get("error", "")
            message_id = (history or {}).get("message_id") or ""
            self.auto_baseline[task_id] = {
                "id": message_id if payload else "",
                "digest": digest(payload) if payload else "",
            }
            if not payload:
                self.auto_fail[task_id] = self.auto_fail.get(task_id, 0) + 1
                if self.auto_fail[task_id] >= 3:
                    self.relay.attention(self.relay.get_task(task_id),
                                         f"首轮读取旧回复做基线失败：{reason}")
            self.auto_next[task_id] = time.monotonic() + self.backoff(task_id)

        threading.Thread(target=read, daemon=True).start()
        self.root.after(150, finish)

    def debug_note(self, text):
        try:
            with (self.relay.directory / "debug.log").open("a", encoding="utf-8") as handle:
                handle.write(f"{time.strftime('%H:%M:%S')} {text}\n")
        except OSError:
            pass

    def auto_verify_sent(self, task):
        """网页结果不明时自己回会话里找这条消息，判断到底发没发出去。"""
        task_id = task["id"]
        if task_id in self.auto_verifying or task.get("state") != "pending":
            return
        self.auto_verifying.add(task_id)
        self.auto_next[task_id] = time.monotonic() + 30
        result = queue.Queue(1)
        planner = self.planner_for(task["config"])
        text = (task.get("draft") or {}).get("text") or ""

        def probe():
            self.debug_note(f"probe start {task_id} needle={(text or '')[:20]!r}")
            try:
                found = planner.probe(task["config"], text)
                self.debug_note(f"probe done {task_id} found={found}")
                result.put((found, ""))
            except Exception as error:
                self.debug_note(f"probe error {task_id} {error}")
                result.put((None, str(error) or "核对发送结果失败"))

        def finish():
            try:
                found, reason = result.get_nowait()
            except queue.Empty:
                self.root.after(150, finish)
                return
            self.auto_verifying.discard(task_id)
            current = self.relay.expire(self.relay.get_task(task_id))
            if current["revision"] != task["revision"] or current["state"] != "pending":
                self.debug_note(f"finish skip {task_id} rev {task['revision']}->{current['revision']} state {current['state']}")
                return
            if found is None:
                fails = self.auto_fail.get(task_id, 0) + 1
                self.auto_fail[task_id] = fails
                # 被网页挡住（403/验证/限流）时别每 30 秒开一次窗口，越开越挡；
                # 按 1、2、5、10 分钟退避，自己等它松开。
                blocked = any(word in reason for word in ("403", "验证", "访问", "HTTP"))
                step = min(fails, 4) * (300 if blocked else CHATGPT_POLL_SECONDS)
                self.auto_next[task_id] = time.monotonic() + max(step, 60)
                if fails >= 3 and not blocked:
                    self.relay.attention(current, f"核对消息是否已发出失败：{reason}")
            elif found:
                self.auto_fail[task_id] = 0
                self.relay.resolve(current, True)
            else:
                self.auto_fail[task_id] = 0
                self.relay.resolve(current, False)
            if self.workflow and current["config"]["id"] == self.workflow["id"]:
                self.refresh()

        threading.Thread(target=probe, daemon=True).start()
        self.root.after(150, finish)

    def auto_read_chatgpt(self, task):
        task_id = task["id"]
        if task_id in self.auto_reading or task.get("state") not in {"planning", "reviewing"}:
            return
        self.auto_reading.add(task_id)
        self.auto_next[task_id] = time.monotonic() + CHATGPT_POLL_SECONDS
        result = queue.Queue(1)
        planner = self.planner_for(task["config"])

        def read():
            try:
                payload, history = planner.read(task["config"], "assistant")
                result.put((payload, history, ""))
            except Exception as error:
                result.put((None, {}, str(error) or f"读取 {planner_name(task['config'])} 最新回复失败"))

        def finish():
            try:
                payload, history, reason = result.get_nowait()
            except queue.Empty:
                self.root.after(150, finish)
                return
            self.auto_reading.discard(task_id)
            current = self.relay.expire(self.relay.get_task(task_id))
            if current["revision"] != task["revision"] or current["state"] not in {"planning", "reviewing"}:
                return
            if payload is None:
                fails = self.auto_fail.get(task_id, 0) + 1
                self.auto_fail[task_id] = fails
                self.auto_next[task_id] = time.monotonic() + CHATGPT_POLL_SECONDS
                if fails >= 20:
                    self.relay.attention(current, f"连续 {fails} 次没取到新的 {planner_name(current.get('config'))} 回复：{reason}")
            elif not self.mentions_task(task_id, payload) and not current.get("partial"):
                # 页面最新回复不属于本轮（多半还是上一轮的方案或设计稿），先当没取到，继续等。
                # 方案续写的回复本来就只有正文、不会带任务号，这时按 partial 放行。
                fails = self.auto_fail.get(task_id, 0) + 1
                self.auto_fail[task_id] = fails
                # 每失败一次就拉长间隔：否则同一张旧回复会让人看着它每 60 秒开一次浏览器。
                self.auto_next[task_id] = time.monotonic() + CHATGPT_POLL_SECONDS * min(fails, 5)
                if fails == 3 and not self.protocol_nudged(current):
                    # 新回复明明在、却不带本轮任务号：规划端没按协议回。
                    # 光重读同一条消息等一晚上也没用，按协议催它一次。
                    self.nudge_protocol(current)
                    return
                if fails >= 8:
                    self.relay.attention(
                        current, f"{planner_name(current.get('config'))} 最新回复不是本轮结果（没带本轮任务号），请核对会话后重试")
            else:
                self.auto_fail[task_id] = 0
                text_digest = digest(payload)
                message_id = (history or {}).get("message_id") or ""
                known_id = self.last_planner_message_id(current)
                known_digest = self.last_planner_digest(current)
                base = self.auto_baseline.get(task_id) or {}
                same = False
                if message_id and (known_id or base.get("id")):
                    same = message_id == (known_id or base.get("id"))
                else:
                    same = text_digest == (known_digest or base.get("digest"))
                if same:
                    self.auto_baseline[task_id] = {"id": message_id, "digest": text_digest}
                else:
                    self.relay.capture(current, payload, "planner", history=history)
                    self.auto_baseline.pop(task_id, None)
            if self.workflow and current["config"]["id"] == self.workflow["id"]:
                self.refresh()

        threading.Thread(target=read, daemon=True).start()
        self.root.after(150, finish)

    def mentions_task(self, task_id, payload):
        """回复里有没有本轮任务号：模型抄漏末位也认（前缀 8 位对上就算）。"""
        return task_id in payload or (task_id[:8] and task_id[:8] in payload)

    def protocol_nudged(self, task):
        return any(PROTOCOL_NUDGE in str(note.get("text") or "") for note in (task.get("notes") or []))

    def nudge_protocol(self, task):
        """规划端回了正文却没按协议带控制区：把协议摆到它面前再要一次。

        不这么做，流程只会一直重读同一条消息，看着像「等审阅」，其实一晚上没动静。
        """
        nudge = (f"{PROTOCOL_NUDGE}，流程读不到这一轮的决定。请只重发一次协议，正文另起：\n"
                 "[RELAY_CONTROL]\nACTION=（ACCEPT / REWORK / EXECUTE / STOP / PAUSE）\n"
                 f"WORKFLOW_ID={task['config']['id']}\nTASK_ID={task['id']}\n"
                 f"ROUND={task.get('round') or 1}\n[/RELAY_CONTROL]\n"
                 "正文只写下一轮要做什么，或只写验收结论；不要再复述上一轮的报告。")
        try:
            nudged = self.relay.intervene(task, nudge)
        except (OSError, ValueError, KeyError) as error:
            self.debug_note(f"按协议催规划端失败：{error}")
            return
        self.auto_fail[task["id"]] = 0
        if self.workflow and nudged["config"]["id"] == self.workflow["id"]:
            self.task = nudged
        self.debug_note(f"规划端回复没带控制区，已按协议催一次：{task['id'][:8]}")
        self.refresh()

    def last_planner_message_id(self, task):
        for event in reversed(self.relay.events(task["id"])):
            data = event["data"]
            if data.get("source") == "planner" and data.get("message_id"):
                return data["message_id"]
        return ""

    def last_planner_digest(self, task):
        for event in reversed(self.relay.events(task["id"])):
            data = event["data"]
            if data.get("source") == "planner" and data.get("raw"):
                return data.get("sha256") or digest(data["raw"])
        return None

    def toggle_more(self):
        self.more_open = not self.more_open
        if self.more_open:
            self.advanced.pack(fill="x", pady=(4, 0), before=self.notice)
            self.more_button.config(text="收起更多 ▴")
        else:
            self.advanced.pack_forget()
            self.more_button.config(text="更多操作 ▾")

    def layout_controls(self, task, config):
        mode = run_mode(config)
        state = (task or {}).get("state")
        attention = needs_human(task)
        step_manual = bool((task or {}).get("step_manual"))
        terminal = state in TERMINAL
        supplement_ok = False
        visible = []
        if attention:
            self.attention_label.config(
                text=(f"发送结果待核对：请在 {planner_name((task or {}).get('config'))} 里确认正文和附件是否已经发出"
                      if state == "pending"
                      else f"⚠ 需要人工：{(task or {}).get('reason') or '自动流程卡住了'}"))
            visible = ([self.sent_button, self.unsent_button, self.stop_button] if state == "pending"
                       else [self.retry_button, self.step_button, self.stop_button])
        else:
            self.attention_label.config(text="")
            if task and not terminal:
                owns_cli = bool(self.executor_for(task["config"]).owns(task))
                supplement_ok = state == "cli_running" and owns_cli
                if step_manual:
                    if state == "draft":
                        visible = [self.copy_button]
                    elif state == "cli_running" and owns_cli:
                        visible = [self.supplement_button]
                    elif state == "cli_running":
                        visible = [self.recover_button]
                    else:
                        visible = []
                    visible += [self.resumeauto_button, self.stop_button]
                elif mode == "auto":
                    if state == "paused":
                        visible = [self.resume_button, self.stop_button]
                    elif state == "pending":
                        visible = [self.sent_button, self.unsent_button, self.stop_button]
                    elif state == "cli_running":
                        visible = ([self.supplement_button] if owns_cli else [self.recover_button]) + [self.stop_button]
                    elif state in {"draft", "web_running", "cli_unknown"}:
                        visible = [self.stop_button]
                    else:
                        visible = [self.pause_button, self.stop_button]
                else:
                    if state == "pending":
                        visible = [self.sent_button, self.unsent_button, self.stop_button]
                    elif state == "paused":
                        visible = [self.resume_button, self.stop_button]
                    elif state in {"planning", "reviewing"}:
                        visible = [self.new_planner, self.stop_button]
                    elif state == "executing" and task.get("history_import"):
                        visible = [self.new_executor, self.stop_button]
                    elif state == "cli_unknown":
                        visible = [self.recover_button, self.resume_button, self.stop_button]
                    elif state == "cli_running":
                        visible = ([self.supplement_button] if owns_cli else [self.recover_button]) + [self.stop_button]
                    else:
                        visible = ([self.copy_button] if state == "draft" else []) + [self.stop_button]
            else:
                visible = [self.reopen_button, self.new_planner, self.new_executor]
        for control in self.primary_controls + [self.retry_button, self.step_button, self.resumeauto_button]:
            control.pack_forget()
        for control in visible:
            control.pack(in_=self.primary, fill="x", pady=1)
        self.pause_button.configure(state="normal" if task and state not in TERMINAL
                                    and state not in {"pending", "paused", "cli_running", "cli_unknown",
                                                      "web_running"} else "disabled")
        self.resume_button.configure(state="normal" if state == "paused" else "disabled")
        self.reopen_button.configure(state="normal" if terminal else "disabled")
        self.supplement_button.configure(state="normal" if supplement_ok else "disabled")
        self.mode_auto_button.config(text="● 自动" if mode == "auto" else "自动")
        self.mode_manual_button.config(text="● 手动" if mode == "manual" else "手动")

    def reload_current_workflow(self):
        self.workflows = self.relay.workflows()
        if self.workflow:
            self.workflow = next(item for item in self.workflows if item["id"] == self.workflow["id"])

    def show_parallel(self, others):
        self.parallel.config(text=("并行任务：\n" + "\n".join(
            f"{item['config']['name']} · {state_label(item['state'], item.get('config'))}"
            for item in others[:4]) if others else "并行任务：无"))
        self.parallel_signature = tuple((item["id"], item["state"], item["round"]) for item in others)

    def refresh(self, *, keep_draft=False):
        tasks = self.relay.get_tasks(self.workflow["id"]) if self.workflow else []
        self.task = self.relay.expire(tasks[0]) if tasks else None
        task = self.task or {}
        state = task.get("state")
        draft = task.get("draft") or {}
        config = task.get("config") if state and state not in TERMINAL else self.workflow
        executor_label = runtime.executor_short(runtime.executor_kind(config or {}))
        names = {"planner": planner_name(config), "executor": executor_label}
        for side, panel in self.latest_tabs.items():
            self.tabs.tab(panel, text=f"{names[side]} 原文")
        mode = task.get("mode") if state and state not in TERMINAL else (config or {}).get("mode")
        cli = (config or {}).get("cli") if state in TERMINAL or not task.get("cli_disabled") else None
        reading = task.get("id") in self.reading_history and state in {"executing", "planning", "reviewing"}
        retry_history = state == "executing" and task.get("history_import") and not reading
        retry_chatgpt = ((state == "planning" and task.get("chatgpt_import"))
                         or state == "reviewing") and not reading
        auto_web = draft.get("target") == "planner" and (config or {}).get("chatgpt_auto", True)
        auto_cli = cli and draft.get("kind") == "work"
        filling = state == "web_running" and draft.get("web_mode") == "fill"
        backend = f" · {executor_label}" if cli else ""
        mode_text = "自动" if run_mode(config) == "auto" else "手动"
        self.binding.config(text=(f"{config['name']}\n{names['executor']}会话 · {config.get('doubao') or '未命名'}\n{MODES[mode]} · {mode_text}{backend}"
                                  if config else "新建工作流以保存两端会话。"))
        reason = task.get("reason", "")
        if reading:
            reason = (f"正在读取 {names['planner']} 最新回复和图片…" if state == "planning"
                      else f"正在读取 {names['planner']} 审阅回复和图片…" if state == "reviewing"
                      else f"正在读取已绑定{names['executor']}会话的最新回复和图片…")
        state_text = state_label(state, config, filling=filling)
        self.status.config(text=(f"{state_text} · 第 {task['round']} 轮\n任务 {task['id']}\n{reason}".rstrip()
                                 if task else "暂无任务"))
        others = [item for item in self.relay.active_tasks() if not task or item["id"] != task["id"]]
        self.show_parallel(others)
        incoming = WAITING.get(state) if not reading else None
        self.incoming_label.config(text=f"{names[incoming]}完整回复" if incoming else "原始回复")
        self.incoming.configure(state="normal" if incoming else "disabled")
        if incoming == "executor" and task.get("cli_received") and not self.incoming.get("1.0", "end-1c").strip():
            self.set_text(self.incoming, task["cli_received"]["raw"], True)
        self.outgoing_label.config(text=f"发送草稿 · {names[draft['target']]}" if draft else "发送草稿")
        if not keep_draft:
            self.set_text(self.outgoing, draft.get("text", ""), state == "draft")
            self.files = list(draft.get("files", []))
        self.show_files()
        owns_process = bool(task and self.executor_for(task["config"]).owns(task))
        owns_web = bool(task and self.planner_for(task["config"]).owns(task))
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
            self.resume_button: state == "paused" or needs_takeover,
            self.recover_button: state == "cli_unknown" or (state == "cli_running" and not owns_process),
            self.supplement_button: state == "cli_running" and owns_process,
            self.reopen_button: bool(state and state in TERMINAL),
            self.manual_button: state == "paused" and mode == "guided",
            self.extend_button: state == "paused" and self.relay.timeout(task, include_paused=True),
            self.skip_button: state == "executing",
            self.accept_button: bool(state and state not in TERMINAL | {"pending", "cli_running", "cli_unknown", "web_running"}),
            self.stop_button: owns_process or bool(state and state not in TERMINAL | {"pending", "cli_running"}),
        }
        for control, active in enabled.items():
            control.configure(state="normal" if active else "disabled")
        self.new_planner.config(text=f"正在读取 {names['planner']} 最新回复…" if reading and state == "planning" else
                                f"重新读取 {names['planner']} 最新回复" if retry_chatgpt and state == "planning" else
                                f"正在读取 {names['planner']} 审阅回复…" if reading and state == "reviewing" else
                                f"读取 {names['planner']} 审阅回复" if retry_chatgpt else
                                "输入初始目标" if mode != "manual" else f"开始 {names['planner']} → {executor_label}")
        self.new_executor.config(text=f"重新读取{executor_label}最新回复" if retry_history
                                 else f"开始 {executor_label} → {names['planner']}")
        self.open_chatgpt_button.config(text=f"打开绑定的 {names['planner']} 会话")
        self.open_profile_button.config(text=f"登录专用 {names['planner']} 浏览器")
        self.open_doubao_button.config(text=f"打开{executor_label}")
        self.recover_button.config(text=f"从{executor_label}补收本轮结果")
        self.fill_button.config(text=f"复制文本和附件到 {names['planner']}")
        self.copy_button.config(text=f"确认并发送至 {names['planner']}" if auto_web else
                                f"确认并发送至{executor_label}" if auto_cli else "核对目标并复制草稿")
        self.sent_button.config(text="启用后续自动投递" if can_switch else "确认已发送")
        self.resume_button.config(text=f"核对后接管{executor_label}结果" if needs_takeover else "继续")
        self.stop_button.config(text=f"停止{executor_label}" if owns_process else
                                "中止填充并关闭窗口" if filling else
                               "中止网页投递" if owns_web else
                                "核对网页投递" if state == "web_running" else "停止本地任务")
        notice = "在目标会话中粘贴草稿、选择附件并发送，然后回到这里登记结果。"
        if state == "pending":
            notice = ("正文和附件已填入专用 Chrome，请核对后手动点发送，再回来点「确认已发送」；不要提前关闭窗口。"
                      if draft.get("web_mode") == "fill" else
                      "请检查已绑定会话中的正文和附件。结果不确定时保留此状态。")
        elif state in {"cli_running", "cli_unknown"}:
            notice = (f"等待{executor_label}返回终态。" if owns_process else f"请先在{executor_label}中核对任务状态。")
            if draft:
                notice += f"\n本地日志 {self.relay.cli_logs(task)}"
        elif state == "web_running":
            notice = ("正在把正文和附件填入专用 Chrome，不会自动发送。完成后请在网页确认并手动发送。"
                      if filling else
                      f"正在核对 {names['planner']} 会话、上传附件和确认发送。" if owns_web else "请核对上一轮网页投递是否送达。")
        elif state == "draft" and auto_web:
            notice = "确认后由专用 Chrome 投递所选正文与附件。首次使用请先登录专用浏览器。"
        elif state == "reviewing":
            notice = (f"正在从专用 Chrome 读取 {names['planner']} 审阅回复和图片，读回后自动生成下一轮草稿。"
                      if reading else
                      f"可点「读取 {names['planner']} 审阅回复」自动取回最新回复；读不到时复制回复并点「核对来源并导入回复」。")
        elif state in {"planning", "reviewing", "draft"} and cli and config.get("chatgpt_after_cli"):
            notice = f"确认发给{executor_label}后，执行回执和附件会自动发到 {names['planner']}。"
        self.notice.configure(text=notice)
        self.layout_controls(task, config)
        self.history_items = []
        self.history.delete(0, "end")
        self.set_text(self.details, "", False)
        for entry in tasks:
            for event in reversed(self.relay.events(entry["id"])):
                details = event["data"]
                moment = datetime.fromtimestamp(event["at"]).strftime("%m-%d %H:%M:%S")
                self.history_items.append(event)
                self.history.insert("end", f"{moment} · {entry['id'][:8]} · 第 {details.get('round', entry.get('round', '?'))} 轮 · {event_title(event)}")
        for side, widget in self.latest.items():
            latest = next((event for event in self.history_items
                           if event["data"].get("source") == side and "raw" in event["data"]), None)
            self.set_text(widget, self.history_text(latest) if latest else "", False)
        self.refresh_board()
        self.refresh_setups()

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
        # 看板卡片上的「开始」传的是卡片号，这里翻译成“按需求卡起一个规划任务”，
        # 不然它会当成来源校验直接报“无效的来源”。
        item_id = None
        if source not in {"planner", "executor"}:
            item_id, source = source, "planner"
            # 卡片本身就是需求：目标直接用卡上的标题和它的切片，别再弹框问用户，
            # 那个框会把整个桌面端卡住，网页那边的按钮就变成“没反应”。
            card = self.relay.get_item(item_id)
            if goal is None:
                goal = card.get("title") or "按需求卡推进"
                kids = [other["title"] for other in self.relay.items(self.workflow["id"])
                        if other.get("parent") == item_id and other.get("title")]
                if kids:
                    goal = goal + "：\n" + "\n".join(f"- {title}" for title in kids)
        reread = bool(source == "planner" and task.get("state") == "reviewing")
        if source == "planner" and not reread and self.workflow["mode"] == "guided" and goal is None:
            goal = simpledialog.askstring("初始目标", "输入 ChatGPT 需要规划和验收的目标", parent=self.root)
            if not goal:
                return
        retry = ((source == "executor" and task.get("history_import") and task["state"] == "executing")
                 or (source == "planner" and task.get("chatgpt_import") and task["state"] == "planning"))
        task = (self.actual_task() if retry or reread
                else self.relay.start(self.workflow, goal or "", source, item_id))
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
                result.put((None, str(error) or f"读取{executor_name(task['config'])}最新回复失败"))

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
        planner = self.planner_for(task["config"])

        def read():
            try:
                role = "assistant" if task["state"] == "reviewing" else None
                payload, history = planner.read(task["config"], role)
                result.put((payload, history, ""))
            except Exception as error:
                result.put((None, None, str(error) or f"读取 {planner_name(task['config'])} 最新回复失败"))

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
            raise ValueError(f"{executor_name((task or {}).get('config'))} 已停用，请用网页端「发送到执行端」自动恢复，或点「改用手动发送」走复制粘贴。")
        if not manual and prepared["target"] == "planner" and task["config"].get("chatgpt_auto", True):
            if self.ask(
                f"确认发送至 {planner_name(task['config'])}",
                f"{task['config']['chatgpt']}\n将自动发送当前草稿和 {len(self.files)} 件已选附件。",
            ):
                self.planner_for(task["config"]).send(self.save_draft(refresh=False))
                self.refresh()
            return
        target = self.identify(task, prepared["target"])
        risk = "\n本轮标记了人工授权。请确认有权执行草稿中列出的操作。" if prepared["approval"] else ""
        side = {"planner": planner_name(task["config"]), "executor": executor_name(task["config"])}
        if not self.ask(
            "核对中转草稿", f"目标为 {side[prepared['target']]}\n{target}\n"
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
                raise ValueError(f"只有目标为 {planner_name(task['config'])} 的草稿才能填入网页")
            messagebox.showinfo(f"填入 {planner_name(task['config'])}", f"只有目标为 {planner_name(task['config'])} 的草稿才能填入网页。", parent=self.root)
            return
        extra = ("\n当前任务处于「发送结果待核对」，填入不会清除该状态；"
                 "如果上一轮可能已经发过，请自己确认不要重复提交。" if task["state"] == "pending" else "")
        if not self.ask(
            f"填入 {planner_name(task['config'])}（不发送）",
            f"{task['config']['chatgpt']}\n将在专用 Chrome 中填入当前正文和 {len(self.files)} 个附件，"
            f"不会自动点发送。请在网页核对后自行发送，再回到这里点「确认已发送」。{extra}",
        ):
            return
        try:
            if task["state"] == "draft":
                task = self.save_draft(refresh=False)
            self.planner_for(task["config"]).fill(task)
        except ValueError as error:
            if self.web_trust:
                raise
            messagebox.showwarning(f"填入 {planner_name(task['config'])}", str(error), parent=self.root)
        self.refresh()

    def send_cli(self, task, cli):
        identity = cli["session"] or "新建会话，首次成功后绑定"
        label = runtime.executor_label(runtime.executor_kind(task["config"]))
        risk = "\n此任务标记为需要授权，请核对具体操作。" if task["draft"]["approval"] else ""
        followup = f"\n{label}完成后将自动把审阅草稿及交付附件发送到 ChatGPT。" if task["config"].get("chatgpt_after_cli") else ""
        if not self.ask(
            f"确认发送至{label}",
            f"会话 · {task['config'].get('doubao') or label}\n{identity}\n项目目录 · {cli['project']}\n"
            f"将发送当前草稿和 {len(self.files)} 件已选文件。{risk}{followup}",
        ):
            return
        self.executor_for(task["config"]).dispatch(self.save_draft(refresh=False))
        self.refresh()

    def recover_cli(self):
        task = self.actual_task()
        label = runtime.executor_label(runtime.executor_kind((task or {}).get("config") or {}))
        if (task or {}).get("state") not in {"cli_running", "cli_unknown"}:
            raise ValueError(f"当前没有等待{label}结果的轮次")
        executor = self.executor_for(task["config"])
        if executor.owns(task):
            raise ValueError("这条 CLI 仍在本程序里运行，等它结束或先补充信息")
        if not (task["config"].get("cli") or {}).get("session"):
            raise ValueError(f"此任务还没绑定{label}会话，无法补收，请到{label}核对后接管")
        task_id = task["id"]
        if task_id in self.reading_history:
            return
        self.reading_history.add(task_id)
        binding = task["config"]["cli"]
        result = queue.Queue(1)

        def read():
            try:
                result.put((executor.latest(binding), ""))
            except Exception as error:
                result.put((None, str(error) or f"读取{label}最新答复失败"))

        def finish():
            try:
                raw, reason = result.get_nowait()
            except queue.Empty:
                self.root.after(150, finish)
                return
            self.reading_history.discard(task_id)
            message = ""
            if raw is None:
                message = f"补收失败：{reason}"
            else:
                try:
                    executor.commit_recovery(self.relay.get_task(task_id), raw)
                    message = f"已从{label}会话补收本轮答复和交付，草稿已生成，请核对。"
                except Exception as error:
                    message = f"补收失败：{error}"
            self.refresh()
            self.notice.configure(text=message)
            if "失败" in message:
                try:
                    with (self.relay.directory / "recover.log").open("a", encoding="utf-8") as log:
                        log.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {task_id} {message}\n")
                except OSError:
                    pass

        threading.Thread(target=read, daemon=True).start()
        self.root.after(150, finish)

    def reopen_click(self):
        try:
            self.reopen_review("")
        except (ValueError, sqlite3.Error) as error:
            self.notice.configure(text=str(error))

    def reopen_review(self, text):
        """任务已结束但豆包后来交了活：用这段回复重开本轮审阅。"""
        task = self.actual_task()
        if (task or {}).get("state") not in TERMINAL:
            raise ValueError("任务还没结束，直接核对回复即可")
        body = (text or "").strip() or self.incoming.get("1.0", "end-1c").strip()
        if not body:
            raise ValueError(f"请先粘贴{executor_name(task['config'])}这一轮的完整回复")
        self.relay.reopen(task, body)
        self.set_text(self.incoming, "", True)
        self.refresh()
        self.notice.configure(text="已用这段回复重开审阅，草稿已生成，请核对附件后发送。")

    def submit_supplement(self, text):
        task = self.actual_task()
        if (task or {}).get("state") != "cli_running":
            raise ValueError(f"只有{executor_name(task['config'])}正在运行时才能补充信息")
        executor = self.executor_for(task["config"])
        if not executor.owns(task):
            raise ValueError(f"当前程序没有持有这条 CLI 进程，请先到{executor_name(task['config'])}核对")
        executor.supplement(task, text)
        self.refresh()
        self.notice.configure(text="补充信息已提交，CLI 已按同一会话续跑本轮。")

    def supplement_cli(self):
        task = self.actual_task()
        if (task or {}).get("state") not in {"cli_running", "cli_unknown"}:
            raise ValueError(f"只有{executor_name(task['config'])}正在运行或待核对的任务才能补充信息")
        executor = self.executor_for(task["config"])
        if task["state"] == "cli_running" and not executor.owns(task):
            raise ValueError(f"当前程序没有持有这条 CLI 进程，请先到{executor_name(task['config'])}核对")
        top = tk.Toplevel(self.root)
        top.title("补充信息并续跑")
        top.transient(self.root)
        top.grab_set()
        ttk.Label(top, wraplength=420, justify="left",
                  text=(f"补充信息会停掉这一轮的 CLI，然后在同一{executor_name(task['config'])}会话里带着补充续跑。\n"
                        "已经做完的部分可能重做，价值不高时先别用。"
                        if task["state"] == "cli_running" else
                        f"这一轮 CLI 已经失去跟踪，补充信息会直接在同一个{executor_name(task['config'])}会话里开一段续跑，"
                        f"原来的进度以{executor_name(task['config'])}里的记录为准。")).pack(padx=12, pady=8, anchor="w")
        text = tk.Text(top, width=56, height=12, wrap="word")
        text.pack(padx=12, pady=4, fill="both", expand=True)
        result = {"value": None}

        def submit():
            result["value"] = text.get("1.0", "end-1c").strip()
            top.destroy()

        actions = ttk.Frame(top)
        actions.pack(padx=12, pady=8, fill="x")
        ttk.Button(actions, text="补充并续跑", command=submit).pack(side="right")
        ttk.Button(actions, text="取消", command=top.destroy).pack(side="right", padx=6)
        text.focus_set()
        self.root.wait_window(top)
        if not result["value"]:
            return
        try:
            executor.supplement(task, result["value"])
        except (OSError, ValueError) as error:
            messagebox.showerror("补充信息没提交", str(error), parent=self.root)
            self.refresh()
            return
        self.refresh()
        self.notice.configure(text="补充信息已提交，CLI 已按同一会话续跑本轮。")

    def resolve(self, sent, enable_auto=None):
        task = self.actual_task()
        draft = task["draft"]
        target = self.identify(task, draft["target"])
        if sent and self.relay.can_enable_auto(task) and enable_auto is None:
            choice = ConfirmSentDialog(self.root, target, task["config"].get("cli"), task["config"]).result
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
        if messagebox.askyesno("启用后续自动投递", auto_delivery_detail(task["config"].get("cli"), task["config"]), parent=self.root):
            self.relay.enable_auto_delivery(task)
            self.reload_current_workflow()
            self.refresh(keep_draft=task["state"] == "draft")

    def control(self, action):
        # 前端传 stop、旧代码只认 stopped：这类别名差异会让按钮静默失效，这里统一归一。
        action = {"stop": "stopped", "cancel": "stopped", "pause": "pause"}.get(action, action)
        if self.task and self.task["state"] == "web_running" and action == "stopped":
            filling = (self.task.get("draft") or {}).get("web_mode") == "fill"
            if self.ask("中止或核对网页投递",
                        "确认关闭填充窗口并核对目标会话中的正文和附件？" if filling else
                        "确认结束本地投递并核对目标会话中的正文和附件？"):
                task = self.actual_task()
                self.planner_for(task["config"]).cancel(
                    task, "填充已中止，请核对网页里是否已有草稿" if filling else
                    "网页投递已中止或未恢复，请在目标会话核对是否送达")
                # 只把任务退成“待核对”等于没停：工作流还占着，看板上的卡也还绑着它。
                self.relay.control(self.relay.get_task(task["id"]), "stopped")
                self.refresh()
            return
        if self.task and self.task["state"] in {"cli_running", "cli_unknown"}:
            task = self.actual_task()
            executor = self.executor_for(task["config"])
            if action == "resume":
                if executor.owns(task):
                    raise ValueError("请先停止正在运行的本地 CLI")
                if self.ask("接管本地执行结果", "确认已在执行端核对该任务，不确定的发送记录将保留。继续？"):
                    executor.takeover(task)
                    self.refresh()
                return
            if action == "stopped" and executor.owns(task):
                if self.ask("停止本地 CLI", "中止当前本地 CLI 进程？如有远端执行，请到执行端核对。"):
                    executor.cancel(task, "用户已停止本地 CLI")
                    # 进程停了不等于任务结束：这里把任务真正收口，卡片才能回到“待执行”。
                    self.relay.control(self.relay.get_task(task["id"]), "stopped")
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
        task = self.actual_task()
        if minutes is None:
            minutes = simpledialog.askinteger("延长时限", "从现在起至少保留多少分钟？", minvalue=1,
                                              maxvalue=10080, parent=self.root)
        if minutes is not None:
            self.relay.extend(task, minutes)
            self.refresh()

    def extend_resume(self, minutes=30):
        """一条命令干完“延长 + 继续 + 清掉人工关注”，网页端只点一次。"""
        task = self.actual_task()
        if not task:
            raise ValueError("当前没有正在进行的任务")
        self.auto_fail.pop(task["id"], None)
        self.auto_next[task["id"]] = 0
        if task["state"] == "paused":
            resumed = self.relay.extend_and_resume(task, minutes)
        else:
            resumed = self.relay.extend(task, minutes)
        self.task = self.relay.clear_attention(resumed, mode="auto", step_manual=False)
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

    def open_output(self, task_id):
        """任务页和耗时表里的「目录」：直接开这一轮固定的 output 目录。"""
        task = self.relay.get_task(task_id)
        project = str((task.get("config") or {}).get("cli", {}).get("project") or "")
        if not project or not Path(project).is_dir():
            raise ValueError("这个任务没绑执行端项目目录，找不到输出目录")
        run = self.relay.run_id(task)
        if not run:
            raise ValueError("这个任务还没投递过，没有输出目录")
        target = Path(project) / ".ai-relay" / run / "output"
        target.mkdir(parents=True, exist_ok=True)
        os.startfile(str(target))
        return f"已打开输出目录：{target}"

    def web_cancel_workflow(self, workflow_id):
        """取消一个项目：先把在跑的收口，再把没做完的卡收起，队列里不再排它。"""
        if not workflow_id:
            raise ValueError("没给要取消的项目")
        workflow = self.relay.get_workflow(workflow_id)
        stopped = 0
        for task in self.relay.active_tasks():
            if task.get("workflow") != workflow_id:
                continue
            try:
                if task.get("state") == "web_running":
                    self.planner_for(task.get("config")).cancel(task, "项目已取消")
                elif task.get("state") in {"cli_running", "cli_unknown"}:
                    self.executor_for(task.get("config")).cancel(task, "项目已取消")
                self.relay.control(self.relay.get_task(task["id"]), "stopped")
                stopped += 1
            except (OSError, ValueError, KeyError) as error:
                self.debug_note(f"取消项目时收口任务失败 {task['id']}：{error}")
        result = self.relay.cancel_workflow(workflow_id)
        try:
            # 取消也是收口：把结项报告重出一份，把"已取消"写进遗留项。
            self.relay.write_report(workflow_id)
            self.report_cache = {}
        except (OSError, ValueError) as error:
            self.debug_note(f"取消项目后写报告失败：{error}")
        if self.workflow and self.workflow["id"] == workflow_id:
            self.task = None
        self.refresh()
        return {"notice": f"已取消「{workflow['name']}」：收起 {result['closed']} 张卡"
                          + (f"、停下 {stopped} 个任务" if stopped else ""),
                "closed": result["closed"]}

    def web_report_action(self, action, workflow_id=""):
        """结项报告：生成/重生成，或直接把文件打开。带 id 就对那个项目动手，不要求先切过去。"""
        target = workflow_id or (self.workflow or {}).get("id")
        if not target:
            raise ValueError("先选一个项目")
        name = self.relay.get_workflow(target)["name"]
        if action in {"make", "write", "regen"}:
            report = self.relay.write_report(target)
            self.report_cache = {}
            self.debug_note(f"已生成结项报告：{name} → {report['path']}")
            self.refresh()
            return {"notice": f"结项报告已写到 {report['path']}", "path": report["path"]}
        saved = self.relay.saved_report(target)
        if not saved:
            raise ValueError("这个项目还没有结项报告，先点「生成结项报告」")
        os.startfile(saved["path"])
        return {"notice": f"已打开结项报告：{saved['path']}", "path": saved["path"]}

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
        side = data.get("source") or data.get("target") or ""
        if side in {"planner", "executor"}:
            config = (self.task or {}).get("config") or self.workflow or {}
            side = planner_name(config) if side == "planner" else executor_name(config)
        else:
            side = ""
        label = event_title(record)
        detail = f"{moment}  {label}  {side}\n任务 {record['task']}"
        raw = data.get("raw") or data.get("text") or data.get("goal") or ""
        files = "\n".join(
            f"{item['name']}  {item['sha256']}" if isinstance(item, dict) else str(item)
            for item in (data.get("files") or []))
        warnings = "\n".join(data.get("warnings", []))
        return "\n\n".join(part for part in [detail, data.get("reason", ""), raw, files, warnings] if part)

    def open_chatgpt(self):
        config = self.task["config"] if self.task and self.task["state"] not in TERMINAL else self.workflow
        if not config:
            raise ValueError(f"请先保存 {planner_name(config)} 私有会话地址")
        if not webbrowser.open(config["chatgpt"]):
            raise OSError("无法启动默认浏览器，请手动打开会话")

    def open_web_profile(self):
        config = self.task["config"] if self.task and self.task["state"] not in TERMINAL else self.workflow
        self.planner_for(config).open(config["chatgpt"] if config else "")
        messagebox.showinfo(f"专用 {planner_name(config)} 浏览器", f"请在打开的 Chrome 窗口中登录 {planner_name(config)}，完成后关闭该窗口。",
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
        web_busy = self.planners.busy()
        if self.executors.busy() or web_busy:
            if not messagebox.askyesno("退出中转工具",
                                       "退出会关闭专用浏览器窗口，已填入但未发送的内容会丢失。继续？" if web_busy else
                                       "退出会中止尚在运行的本地投递。继续？", parent=self.root):
                return
            for task in self.relay.active_tasks():
                try:
                    executor = self.executor_for(task["config"])
                    planner = self.planner_for(task["config"])
                except ValueError:
                    continue
                if executor.owns(task):
                    executor.cancel(task, "中转工具退出")
                if planner.owns(task):
                    planner.cancel(task, "退出应用中止了网页投递，请核对是否已送达")
            for planner in self.planners.all():
                if not getattr(planner, "task_id", None):
                    planner.shutdown()
                planner.close_setup()
        if self.server:
            self.server.close()
        self.root.destroy()


def ui_browser():
    """装界面的浏览器：优先 Chrome，其次 Edge，都没有就交给系统默认打开。"""
    for location in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        base = os.environ.get(location)
        if not base:
            continue
        candidate = Path(base) / "Google/Chrome/Application/chrome.exe"
        if candidate.is_file():
            return candidate
        edge = Path(base) / "Microsoft/Edge/Application/msedge.exe"
        if edge.is_file():
            return edge
    return None


def open_window(profile, url):
    chrome = ui_browser()
    if chrome is None:
        webbrowser.open(url)
        return
    Path(profile).mkdir(parents=True, exist_ok=True)
    subprocess.Popen([str(chrome), f"--user-data-dir={profile}", "--app=" + url,
                      "--window-size=1500,980", "--no-first-run", "--no-default-browser-check"],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def reopen_running(directory, port):
    """已经有一个在跑：把它的窗口叫回来就好，别拿一个“已经在运行”的框把人挡在外面。"""
    import urllib.request

    if not port:
        return False
    try:
        token = (Path(directory) / "web-token.txt").read_text(encoding="utf-8").strip()
    except OSError:
        return False
    if not token:
        return False
    url = f"http://127.0.0.1:{port}/?k={token}"
    try:
        with urllib.request.urlopen(url, timeout=4):
            pass
    except OSError:
        return False
    open_window(Path(directory) / "ui-chrome", url)
    return True


def single_instance(directory):
    """同一个数据目录只允许一个实例，避免两个窗口共用一个库互相打架。"""
    import msvcrt

    path = Path(directory) / "app.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a+b")
    try:
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        handle.close()
        return None
    return handle


def main():
    parser = argparse.ArgumentParser(description="AI 协同中转")
    default_dir = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "AIRelay"
    parser.add_argument("--data-dir", type=Path, default=default_dir)
    parser.add_argument("--web-port", type=int, default=8799, help="网页端端口，0 表示随机")
    parser.add_argument("--web-host", default="0.0.0.0", help="网页端监听地址，只给自己用可填 127.0.0.1")
    parser.add_argument("--no-web", action="store_true", help="不启动网页端")
    parser.add_argument("--ui", choices=["web", "tk"], default="web",
                        help="web：桌面只留一个网页窗口（与手机同一套界面，默认）；tk：旧窗口")
    options = parser.parse_args()
    # 后台一挂就没人知道为什么：把硬崩溃（C 扩展/内存越界）和未捕获异常都写进 crash.log。
    crash = options.data_dir / "crash.log"
    crash.parent.mkdir(parents=True, exist_ok=True)
    try:
        import faulthandler
        faulthandler.enable(file=crash.open("a", encoding="utf-8"), all_threads=True)
    except (OSError, ValueError):
        pass

    def record(kind, exc, tb):
        import traceback as _trace
        try:
            with crash.open("a", encoding="utf-8") as handle:
                handle.write(f"\n{time.strftime('%Y-%m-%d %H:%M:%S')} {kind}\n")
                handle.write("".join(_trace.format_exception(exc, exc, tb)))
        except OSError:
            pass

    sys.excepthook = lambda kind, exc, tb: record("未捕获异常", exc, tb)
    if hasattr(threading, "excepthook"):
        threading.excepthook = lambda args: record(
            "线程异常", args.exc_value, args.exc_traceback or args.exc_value.__traceback__)
    lock = single_instance(options.data_dir)
    if lock is None:
        # 再点一次图标 = 想看到界面，不是想听一句“已经在运行”。
        if reopen_running(options.data_dir, options.web_port):
            return
        root = tk.Tk()
        root.withdraw()
        messagebox.showwarning("已经在运行", "同一个数据目录只允许开一个「AI 协同中转」。\n"
                                 "但没能连上它，请在任务管理器里结束 pythonw.exe 后重开。", parent=root)
        root.destroy()
        return
    root = tk.Tk()
    relay = Relay(options.data_dir)
    try:
        use_web_ui = options.ui == "web" and not options.no_web
        app = App(root, relay, options.web_host, None if options.no_web else options.web_port,
                  headless=use_web_ui)
        if use_web_ui:
            # 界面只有一套：桌面把网页装进 Chrome 应用窗口，手机打开同一个地址。
            root.withdraw()
            root.after(600, app.open_app_window)
        root.mainloop()
    finally:
        relay.db.close()
        lock.close()


if __name__ == "__main__":
    main()


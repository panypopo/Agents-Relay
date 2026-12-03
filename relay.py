import hashlib
import json
import re
import sqlite3
import tempfile
import threading
import time
import uuid
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

import antigravity_cli
import doubao_cli
import opencode_cli
from doubao_cli import file_sha256, valid_session
import relay_protocol as protocol
import setup_prompts


WAITING = {"planning": "planner", "executing": "executor", "reviewing": "planner"}
TERMINAL = {"accepted", "stopped"}
AFTER_SEND = {"goal": "planning", "work": "executing", "review": "reviewing",
              "intervene": "reviewing", "repair": "reviewing"}
STEP_KINDS = {"sent", "captured", "cli_started", "web_started", "run_mode", "cli_result", "opened"}
CONTINUE_LIMIT = 3
# STOP 之后自动把裁决权交回 planner 的次数上限；用完就交人。
STOP_REOPEN_LIMIT = 2
BOARD_COLUMNS = (
    ("backlog", "需求池"),
    ("design", "方案设计"),
    ("ready", "待执行"),
    ("running", "执行中"),
    ("review", "待验收"),
    ("done", "已完成"),
)
BOARD_ORDER = {key: index for index, (key, _) in enumerate(BOARD_COLUMNS)}
ITEM_FORWARD = {
    "backlog": {"design"},
    "design": {"ready"},
    "ready": {"running"},
    "running": {"review"},
    "review": {"done"},
    "done": set(),
}
ITEM_BACK = {
    "design": {"backlog"},
    "ready": {"design"},
    "running": {"ready"},
    "review": {"running", "ready"},
    # 自动验收也是可能判错的：人工可以把「已完成」的卡退回「待验收」重开，不是单向死路。
    "done": {"review"},
}
MOVE_APPROVAL = {
    ("backlog", "design"): "notify",
    ("design", "ready"): "approve",
    ("ready", "running"): "auto",
    ("running", "review"): "auto",
    ("review", "done"): "signoff",
    ("review", "running"): "auto",
}
MAX_FILE = 50 * 1024 * 1024
MAX_FILES = 12
MAX_CLI_FILES = 4

# 任务状态迁移白名单：所有状态变化都从 _change 走，非法迁移当场报错而不是悄悄跑偏。
TASK_TRANSITIONS = {
    "pending": {"planning", "draft", "paused", "stopped", "failed", "executing", "reviewing",
                "web_running"},
    "draft": {"planning", "executing", "reviewing", "draft", "paused", "stopped", "accepted",
              "pending", "web_running", "cli_running"},
    "planning": {"planning", "draft", "paused", "stopped", "failed", "reviewing"},
    "web_running": {"web_running", "draft", "planning", "executing", "reviewing", "paused",
                    "stopped", "failed", "pending"},
    "executing": {"executing", "draft", "planning", "reviewing", "paused", "stopped", "failed"},
    "cli_running": {"cli_running", "executing", "draft", "reviewing", "paused", "stopped", "failed",
                    "cli_unknown"},
    "cli_unknown": {"cli_unknown", "executing", "draft", "reviewing", "paused", "stopped", "failed"},
    "reviewing": {"reviewing", "draft", "planning", "paused", "stopped", "failed", "accepted"},
    "paused": {"paused", "draft", "planning", "executing", "cli_running", "web_running",
               "cli_unknown", "stopped", "accepted", "failed", "reviewing", "pending"},
    "failed": {"failed", "draft", "planning", "paused", "stopped"},
    "accepted": {"accepted"},
    "stopped": {"stopped"},
}

# task 上允许出现的字段。写错名字等于静默失效，所以落到这里登记，_change 里核对。
TASK_FIELDS = {
    "id", "config", "mode", "started", "round_at", "round", "state", "goal", "draft", "reason",
    "resume", "last_failure", "item_id", "partial", "partial_turns", "round_extension",
    "total_extension", "cli_received", "revision", "manual_attention", "step_manual",
    "history_import", "chatgpt_import", "cli_disabled", "workflow", "notes", "auto_retry",
    "auto_resume", "stop_reopens", "quota_until",
}

# 自动推进失败后的退避秒数：一轮比一轮长，避免刷屏式重试。
BACKOFF = (2, 5, 10, 16, 20, 60)


def after_send(kind):
    """草稿发出去之后该落到哪个状态：没登记的类型当场报清楚，别让人看见 KeyError 弹窗。"""
    if kind not in AFTER_SEND:
        raise ValueError(f"草稿类型 {kind} 没有登记发送后的状态")
    return AFTER_SEND[kind]


# 这些失败都发生在“点发送”之前，原样重发不会变成两条消息。
PRESEND_HINTS = ("文件选择器", "输入框", "网页未能打开", "网页未打开", "正在使用",
                 "未就绪", "未识别到", "无法确认正文")


def presend_failure(reason):
    """这次网页失败发生在发送之前吗？是的话可以放心重发。"""
    return any(word in (reason or "") for word in PRESEND_HINTS)


def transition_ok(before, after):
    allowed = TASK_TRANSITIONS.get(before)
    return after == before or allowed is None or after in allowed


# 这些字样出现在执行端回复里，说明这轮根本没干成活，是额度/服务/登录把人拦住了。
ABORT_MARKS = (
    "额度已用完", "额度不足", "额度已用尽", "本月额度", "畅享更多额度", "升级到加强套餐",
    "服务繁忙", "请稍后再试", "登录已过期", "登录状态已失效", "网络异常", "请求超时",
)


def aborted_reason(raw):
    """执行端这句回复像不像“被拦下来”而不是“干完了”？返回一句人话，没命中就返回空。"""
    text = (raw or "").strip()
    if not text:
        return "回复是空的"
    head = text[:600]
    for mark in ABORT_MARKS:
        if mark in head:
            return f"执行端返回的是限制提示（{mark}）"
    return ""


def dur_text(seconds):
    """秒数转人话，报告和界面的“多久”用同一套写法。"""
    total = max(0, int(seconds or 0))
    if total < 60:
        return f"{total}s"
    minutes, seconds = divmod(total, 60)
    if minutes < 60:
        return f"{minutes}m{seconds:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02d}m"


def needs_human(task):
    """“这步必须人处理”只有一个判断，界面与自动循环都别再各写一套。"""
    if not task:
        return False
    return bool(task.get("manual_attention") or task.get("step_manual")
                or task.get("state") in {"paused", "cli_unknown", "failed"})


QUOTA_MARKS = ("RESOURCE_EXHAUSTED", "quota reached", "Individual quota", "额度已用完", "额度用尽")
RESET_PATTERN = re.compile(r"resets?\s+in\s+(?:(\d+)\s*h)?\s*(?:(\d+)\s*m)?\s*(?:(\d+)\s*s)?", re.I)


def quota_delay(reason):
    """执行端这句话是不是“额度没了”？是就返回还要等多少秒，不是返回 None。

    额度耗尽是等一会儿就好的事，不能当“进程丢了”反复重跑：每重跑一次都在烧配额，
    而且每次都必然撞同一堵墙。
    """
    text = reason or ""
    if not any(mark.lower() in text.lower() for mark in QUOTA_MARKS):
        return None
    found = RESET_PATTERN.search(text)
    if not found:
        return 600
    hours, minutes, seconds = (int(part or 0) for part in found.groups())
    total = hours * 3600 + minutes * 60 + seconds
    return total or 600

VIDEO_SUFFIXES = {".mp4", ".mov", ".webm", ".avi", ".mkv", ".m4v"}
# 规划端能直接吃短视频，但太大就传不上去；超过这个体积先退回让执行端压。
VIDEO_MAX = 20 * 1024 * 1024
MAX_TEXT = 1_000_000
FILE_TYPES = set((
    ".png .jpg .jpeg .webp .gif .bmp .tif .tiff .pdf .txt .log .md .csv .tsv .json "
    ".yaml .yml .xml .html .css .js .jsx .ts .tsx .py .cs .cpp .h .c .java .rs .go "
    ".swift .kt .lua .sql .ps1 .sh .toml .ini .diff .patch .docx .xlsx .pptx "
    ".mp4 .webm .mov"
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


def send_fingerprint(save):
    """一条消息的唯一身份：发去哪、正文、附件内容。正文一字不差、附件哈希全同，就是同一条。"""
    return digest(encode([save.get("target"), normalize_newlines(save.get("text") or ""),
                          sorted(item["sha256"] for item in (save.get("files") or []))]))


class AttachmentOutsideRoots(ValueError):
    def __init__(self, path):
        super().__init__("文件不在此任务的授权目录中")
        self.path = path


def bare_id(item_id, workflow_id):
    """去掉跨工作流时加的编号前缀，恢复成故事/切片原本的 US-01 / SL-03。"""
    prefix = f"{workflow_id[:8]}-"
    return item_id[len(prefix):] if item_id.startswith(prefix) else item_id


EXECUTOR_NAMES = {"doubao": "豆包", "opencode": "OpenCode", "antigravity": "agy",
                  "codex": "Codex", "claude-code": "Claude Code"}
PLANNER_NAMES = {"chatgpt": "ChatGPT", "claude": "Claude", "gemini": "Gemini", "deepseek": "DeepSeek"}


def planner_of(workflow):
    """这条工作流的规划端是谁：prompt 和报错里都要说真实的那一个。"""
    config = workflow or {}
    holder = config.get("planner")
    if isinstance(holder, dict) and holder.get("type"):
        return str(holder["type"]).strip()
    return str(config.get("planner_type") or "chatgpt").strip()


def planner_name(workflow):
    kind = planner_of(workflow)
    return PLANNER_NAMES.get(kind, kind)


def executor_name(workflow):
    kind = executor_of(workflow)
    return EXECUTOR_NAMES.get(kind, kind)



def executor_of(workflow):
    """卡片上要显示的执行端：以工作流绑定为准，缺字段的老工作流按豆包算。"""
    config = workflow or {}
    for holder in (config.get("executor"), config.get("cli")):
        if isinstance(holder, dict) and holder.get("type"):
            return str(holder["type"]).strip()
    if config.get("executor_type"):
        return str(config["executor_type"]).strip()
    return "doubao"


def model_rule(executor_type):
    """按执行端给出模型校验函数与报错口径：各家模型写法不一样，别用一套正则硬套。"""
    kind = str(executor_type or "doubao").strip()
    if kind == "opencode":
        return opencode_cli.valid_model, "执行端模型要写成 provider/model，例如 opencode/gemini-3-flash"
    if kind == "antigravity":
        return antigravity_cli.valid_model, "Antigravity 模型要填模型 ID，例如 gemini-4-hydrogen-high"
    return (lambda value: False), f"{EXECUTOR_NAMES.get(kind, kind)} 不需要填写执行端模型"


class Relay:
    def __init__(self, directory):
        self.directory = Path(directory).resolve()
        self.directory.mkdir(parents=True, exist_ok=True)
        # 自动投递放到后台线程里跑（不然界面会被浏览器等待卡死），
        # 同一个连接要允许跨线程使用；sqlite3 自己的串行化会保证调用安全。
        self.db = sqlite3.connect(self.directory / "relay.sqlite3", check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.guard = threading.RLock()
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
            CREATE UNIQUE INDEX IF NOT EXISTS one_web_run ON tasks((1))
                WHERE json_extract(data, '$.state') = 'web_running';
            CREATE TABLE IF NOT EXISTS events (
                seq INTEGER PRIMARY KEY, task TEXT NOT NULL REFERENCES tasks(id),
                at REAL NOT NULL, kind TEXT NOT NULL, data TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS events_task ON events(task, seq);
            CREATE TABLE IF NOT EXISTS items (
                id TEXT PRIMARY KEY, workflow TEXT NOT NULL REFERENCES workflows(id),
                data TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS items_workflow ON items(workflow);
            CREATE TABLE IF NOT EXISTS item_events (
                seq INTEGER PRIMARY KEY, item TEXT NOT NULL REFERENCES items(id),
                at REAL NOT NULL, kind TEXT NOT NULL, data TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS item_events_item ON item_events(item, seq);
            CREATE TABLE IF NOT EXISTS setups (
                id TEXT PRIMARY KEY, name TEXT UNIQUE NOT NULL, state TEXT NOT NULL,
                revision INTEGER NOT NULL, data TEXT NOT NULL
            );
        """)
        # 豆包 CLI 支持多工作流并行，旧的全局单例索引在这里退役。
        self.db.execute("DROP INDEX IF EXISTS one_cli_run")
        # 两档运行模式：旧工作流按原本的自动投递设置迁移。
        for row in self.db.execute("SELECT id,data FROM workflows"):
            data = json.loads(row["data"])
            changed = False
            if "run_mode" not in data:
                data["run_mode"] = "auto" if data.get("chatgpt_auto", True) else "manual"
                changed = True
            if "planner_type" not in data:
                data["planner_type"] = "chatgpt"
                changed = True
            if "executor_type" not in data:
                data["executor_type"] = ((data.get("cli") or {}).get("type") or "doubao")
                changed = True
            if not isinstance(data.get("planner"), dict):
                data["planner"] = {"type": data["planner_type"], "url": data.get("chatgpt", "")}
                changed = True
            if not isinstance(data.get("executor"), dict):
                data["executor"] = {"type": data["executor_type"]}
                changed = True
            if changed:
                self.db.execute("UPDATE workflows SET data=? WHERE id=?",
                                (json.dumps(data, ensure_ascii=False), row["id"]))
        self.db.commit()

    def workflows(self):
        rows = self.db.execute("SELECT * FROM workflows ORDER BY name")
        return [dict(json.loads(row["data"]), id=row["id"], name=row["name"]) for row in rows]

    def items(self, workflow=None):
        if workflow:
            rows = self.db.execute("SELECT * FROM items WHERE workflow=? ORDER BY rowid", (workflow,))
        else:
            rows = self.db.execute("SELECT * FROM items ORDER BY rowid")
        return [dict(json.loads(row["data"]), id=row["id"]) for row in rows]

    def setups(self):
        rows = self.db.execute("SELECT * FROM setups ORDER BY rowid")
        return [dict(json.loads(row["data"]), id=row["id"], name=row["name"],
                     state=row["state"], revision=row["revision"]) for row in rows]

    # ---------- 结项报告 ----------
    #
    # 项目收口后要能直接交出去一页东西：干了什么、花了多久、货在哪、还剩什么。
    # 报告只写库里的事实（卡片、轮次、事件、时间、目录），不替执行端下内容结论。

    def get_workflow(self, workflow_id):
        row = self.db.execute("SELECT * FROM workflows WHERE id=?", (workflow_id,)).fetchone()
        if row is None:
            raise ValueError("没有这个工作流")
        return dict(json.loads(row["data"]), id=row["id"], name=row["name"])

    def report_file(self, workflow):
        name = "".join(ch for ch in str(workflow.get("name") or "workflow")
                       if ch not in '\\/:*?"<>|').strip() or "workflow"
        folder = self.directory / "reports"
        folder.mkdir(parents=True, exist_ok=True)
        return folder / f"{name}-{workflow['id'][:8]}.md"

    def workflow_finished(self, workflow_id):
        """所有切片都验收通过才算这个项目做完了；一张切片都没有不算。"""
        items = [item for item in self.items(workflow_id) if not item.get("archived")]
        slices = [item for item in items if item.get("type") == "slice"]
        if not slices:
            return False
        latest = self._task_by_item(workflow_id)
        return all(self._slice_done(item, latest.get(bare_id(str(item["id"]), workflow_id)))
                   for item in slices)

    def _task_by_item(self, workflow_id):
        """切片上不存 task_id，任务那侧才有 item_id：按卡片取最后一轮任务。"""
        latest = {}
        for task in self.get_tasks(workflow_id):
            key = bare_id(str(task.get("item_id") or ""), workflow_id)
            if not key:
                continue
            seen = latest.get(key)
            if seen is None or (task.get("started") or 0) >= (seen.get("started") or 0):
                latest[key] = task
        return latest

    def _slice_done(self, item, task):
        if (item.get("status") or "") == "done":
            return True
        return bool(task) and task.get("state") == "accepted"

    def finish_report(self, workflow_id, now=None):
        """按库里的事实生成一份结项报告（Markdown），不判断内容好坏。"""
        now = time.time() if now is None else now
        workflow = self.get_workflow(workflow_id)
        # 归档不等于没干过：结项报告要把归档的卡也算进来，否则交付表只剩没干的那几条。
        items = self.items(workflow_id)
        archived = [item for item in items if item.get("archived")]
        tasks = {task["id"]: task for task in self.get_tasks(workflow_id)}
        latest = self._task_by_item(workflow_id)
        slices = [item for item in items if item.get("type") == "slice"]
        # 归档切片有两类：并入父故事的旧细分（不算交付），和取消项目时收起的没做的活。
        # 已经做完再归档的仍然算交付，否则取消过的项目会显示"一条切片都没有"。
        scope = [item for item in slices
                 if not item.get("archived")
                 or self._slice_done(item, latest.get(bare_id(str(item["id"]), workflow_id)))]
        folded = [item for item in slices if item not in scope]
        stories = sorted((item for item in items if item.get("type") == "story"),
                         key=lambda item: item.get("position") or 0)
        timing = self.timings(workflow_id, now)
        started = min((task.get("started") or now) for task in tasks.values()) if tasks else None
        last = max((task.get("finished") or task.get("round_at") or task.get("started") or 0)
                   for task in tasks.values()) if tasks else None
        done = sum(1 for item in scope
                   if self._slice_done(item, latest.get(bare_id(str(item["id"]), workflow_id))))
        stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(now))
        span = dur_text(timing.get("span")) if timing.get("span") else "—"
        count = (f"{len(stories)} 条故事、{len(scope)} 条切片，验收通过 {done}/{len(scope)}；"
                 if scope else f"{len(stories)} 条故事，还没有切片；")
        if folded:
            count += f"另有 {len(folded)} 条切片已并入父故事归档，不计入。"
        if workflow.get("cancelled"):
            count += ("项目已于 "
                      + time.strftime("%Y-%m-%d %H:%M", time.localtime(float(workflow["cancelled"])))
                      + " 取消，没做完的卡已收起。")
        lines = [f"# 结项报告 · {workflow['name']}", "",
                 f"生成时间：{stamp}　项目号：{workflow_id[:8]}", "",
                 "## 一句话结论", "",
                 f"{count}"
                 f"共 {len(tasks)} 个任务，日历跨度 {span}，"
                 f"执行耗时 {dur_text(timing.get('executor', 0))}，"
                 f"审阅耗时 {dur_text(timing.get('review', 0))}。", ""]
        bare_stories = [story for story in stories
                        if not any(item.get("type") == "slice" and
                                   bare_id(str(item.get("parent") or ""), workflow_id)
                                   == bare_id(str(story["id"]), workflow_id) for item in scope)]
        if bare_stories:
            lines += [f"其中 {len(bare_stories)} 条故事还没拆切片（留在需求池）："
                      + "、".join(bare_id(str(story["id"]), workflow_id) for story in bare_stories), ""]
        if started:
            lines += [f"起始：{time.strftime('%Y-%m-%d %H:%M', time.localtime(started))}　"
                      f"收口：{time.strftime('%Y-%m-%d %H:%M', time.localtime(last or now))}", ""]
        lines += ["## 范围与交付", "",
                  "| 故事 | 切片 | 轮次 | 状态 | 最后动作 |", "| --- | --- | --- | --- | --- |"]
        for story in stories:
            bare = bare_id(str(story["id"]), workflow_id)
            kids = sorted((item for item in slices
                           if bare_id(str(item.get("parent") or ""), workflow_id) == bare),
                          key=lambda item: item.get("position") or 0)
            if not kids:
                state = "取消" if story.get("cancelled") else story.get("status", "")
                lines.append(f"| {bare} {story.get('title', '')} | 未拆切片 | 0 | {state} | — |")
                continue
            for kid in kids:
                task = latest.get(bare_id(str(kid["id"]), workflow_id))
                done = self._slice_done(kid, task)
                if kid.get("archived") and not done:
                    # 没做完又归档的只有两种：取消项目时收起的活，或并进父故事的旧细分。
                    lines.append(f"| {bare} {story.get('title', '')} | "
                                 f"{bare_id(str(kid['id']), workflow_id)} {kid.get('title', '')} | "
                                 f"— | {'取消' if kid.get('cancelled') else '归档'} | — |")
                    continue
                status = "done" if done else self._item_status(kid, task)
                label = dict(BOARD_COLUMNS).get(status, "")
                state = label + ("（归档）" if kid.get("archived") else "")
                round_no = (task or {}).get("round") or "—"
                when = (task or {}).get("finished") or (task or {}).get("round_at") or (task or {}).get("started")
                if task:
                    # 验收任务不一定写 finished，退回该任务最后一个事件的时间更接近"最后动作"。
                    tail = self.db.execute("SELECT MAX(at) FROM events WHERE task=?", (task.get("id"),)).fetchone()[0]
                    when = max(filter(None, [when, tail]), default=None)
                moment = time.strftime("%m-%d %H:%M", time.localtime(when)) if when else "—"
                lines.append(f"| {bare} {story.get('title', '')} | "
                             f"{bare_id(str(kid['id']), workflow_id)} {kid.get('title', '')} | "
                             f"{round_no} | {state} | {moment} |")
        lines += ["", "## 过程账", ""]
        counted = self._event_counts([task["id"] for task in tasks.values()])
        lines.append(f"- 任务 {len(tasks)} 个；返工 {counted.get('rework', 0)} 次，"
                     f"暂停 {counted.get('paused', 0)} 次，人工停止 {counted.get('stopped', 0)} 次，"
                     f"额度等待 {counted.get('quota_wait', 0)} 次")
        if archived:
            lines.append(f"- 归档卡片 {len(archived)} 条："
                         + "、".join(f"{bare_id(str(item['id']), workflow_id)}" for item in archived))
        blocked = [item for item in items if item.get("blocked")]
        if blocked:
            lines.append("- 仍有阻塞：" + "；".join(
                f"{bare_id(str(item['id']), workflow_id)} {item.get('blocked_reason', '')}" for item in blocked))
        lines += ["", "## 产物位置", ""]
        roots = (workflow.get("roots") or [])
        if roots:
            lines.append(f"- 项目根：`{roots[0]}`")
        runs = []
        for task in sorted(tasks.values(), key=lambda t: t.get("started") or 0):
            try:
                runs.append((task.get("item_id"), self.run_id(task)))
            except (KeyError, ValueError):
                continue
        seen_runs = set()
        for item_id, run in runs:
            if run in seen_runs:
                continue
            seen_runs.add(run)
            lines.append(f"- {bare_id(str(item_id or ''), workflow_id) or '未挂卡'}："
                         f"`.ai-relay\\{run}\\output`")
        # 提醒只对没做完的卡有意义；做完的卡上留着的旧 warning 会让结项报告自打脸。
        opens = [item for item in items if item.get("warning")
                 and not item.get("archived")
                 and not self._slice_done(item, latest.get(bare_id(str(item["id"]), workflow_id)))]
        lines += ["", "## 遗留与提醒", ""]
        if workflow.get("cancelled"):
            lines.append("- 项目已取消："
                         + str(workflow.get("cancel_reason") or "用户取消本项目")
                         + f"（{time.strftime('%Y-%m-%d %H:%M', time.localtime(float(workflow['cancelled'])))}）"
                         + "，未完成的卡已全部收起，不再排队")
        if opens:
            for item in opens:
                lines.append(f"- {bare_id(str(item['id']), workflow_id)}：{item.get('warning')}")
        if not opens and not blocked:
            lines.append("- 无未了事项。")
        text = "\n".join(lines).strip() + "\n"
        return {"workflow": workflow_id, "name": workflow["name"], "at": now, "text": text}

    def _event_counts(self, task_ids):
        """按任务把事件归成几类过程账，没任务就返回空。"""
        if not task_ids:
            return {}
        marks = ",".join("?" for _ in task_ids)
        rows = self.db.execute(
            f"SELECT kind, COUNT(*) FROM events WHERE task IN ({marks}) GROUP BY kind", task_ids)
        seen = {row[0]: row[1] for row in rows}
        return {"rework": seen.get("rework", 0) + seen.get("rejected", 0),
                "paused": seen.get("paused", 0),
                "stopped": seen.get("stopped", 0),
                "quota_wait": seen.get("quota_wait", 0)}

    def write_report(self, workflow_id, now=None):
        """生成并落盘，同时把路径记在工作流上，界面和命令行都能拿到。"""
        report = self.finish_report(workflow_id, now)
        path = self.report_file(self.get_workflow(workflow_id))
        path.write_text(report["text"], encoding="utf-8")
        data = self.get_workflow(workflow_id)
        data.pop("id", None)
        data.pop("name", None)
        data["report"] = {"path": str(path), "at": report["at"],
                          "sha256": digest(report["text"])}
        with self.db:
            self.db.execute("UPDATE workflows SET data=? WHERE id=?",
                            (json.dumps(data, ensure_ascii=False), workflow_id))
        return dict(report, path=str(path))

    def saved_report(self, workflow_id):
        data = self.get_workflow(workflow_id)
        info = data.get("report") or {}
        path = Path(info.get("path") or "")
        if not info or not path.is_file():
            return None
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            return None
        return {"workflow": workflow_id, "name": data.get("name"), "at": info.get("at"),
                "path": str(path), "text": text}

    def get_setup(self, setup_id):
        row = self.db.execute("SELECT * FROM setups WHERE id=?", (setup_id,)).fetchone()
        if not row:
            raise ValueError("没有这个立项记录")
        return dict(json.loads(row["data"]), id=row["id"], name=row["name"],
                    state=row["state"], revision=row["revision"])

    def setup_dir(self, setup_id):
        folder = self.directory / "setups" / setup_id
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    def save_setup(self, setup_id, name, state, data):
        if not str(name or "").strip():
            raise ValueError("立项名称不能为空")
        if not str(state or "").strip():
            raise ValueError("立项状态不能为空")
        existing = self.db.execute("SELECT data, revision FROM setups WHERE id=?", (setup_id,)).fetchone()
        revision = (existing["revision"] if existing else -1) + 1
        prepared = dict(data, id=setup_id, name=str(name).strip(), state=state, updated=time.time())
        if state in {"scanning", "story_running", "design_running", "story_answer",
                     "story_ready", "design_ready", "ready"}:
            # 重新开跑或已出结果时清掉上一轮的报错；等待态（如浏览器被占）保留原因。
            prepared["error"] = ""
        prepared.setdefault("created", time.time())
        with self.db:
            self.db.execute(
                "INSERT INTO setups VALUES (?, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET "
                "name=excluded.name, state=excluded.state, revision=excluded.revision, data=excluded.data",
                (setup_id, prepared["name"], state, revision, encode(prepared)),
            )
        return dict(prepared, revision=revision)

    def update_setup(self, setup_id, state=None, **changes):
        current = self.get_setup(setup_id)
        prepared = dict(current, **changes)
        prepared.pop("revision", None)
        if state:
            prepared["state"] = state
        return self.save_setup(setup_id, prepared["name"], prepared["state"], prepared)

    def attach_story_items(self, workflow_id, story_md, design_md, brief=None):
        parsed = setup_prompts.parse_story(story_md)
        slices = setup_prompts.parse_design(design_md, parsed["stories"])
        existing = {bare_id(item["id"], workflow_id): item for item in self.items(workflow_id)}
        counts = {"stories": 0, "slices": 0, "updated": 0}
        for position, story in enumerate(parsed["stories"], 1):
            previous = existing.get(story["id"]) or {}
            # 故事是需求基线，进需求池当只读参照；可执行的是设计产出的切片。
            status = previous.get("status") or "backlog"
            prepared = dict(previous, id=story["id"], type="story", title=story["title"],
                            priority=story["priority"], status=status, position=position,
                            body=story["body"], acceptance=story.get("ac"), blocked=story["blocking"],
                            blocked_reason="故事含 [BLOCKING] 问题" if story["blocking"] else "",
                            story_ref=(brief or {}).get("story", {}))
            self.save_item(workflow_id, prepared, event="story_imported")
            counts["stories"] += 1
            counts["updated"] += int(bool(previous))
        for number, item in enumerate(slices, 1):
            previous = existing.get(item["id"]) or {}
            # 切片落在“方案设计”，必须人工批准入队才进待执行。
            status = previous.get("status") or "design"
            title = item["title"]
            if not title.startswith("实现"):
                title = f"实现 · {title}"
            prepared = dict(previous, id=item["id"], type="slice", title=title,
                            parent=item.get("parent", ""), priority=item["priority"], status=status,
                            position=100 + number, body=item["body"], files=item.get("files", []),
                            tests=item.get("tests", False), warning=item.get("warning", ""),
                            design_ref=(brief or {}).get("design", {}))
            self.save_item(workflow_id, prepared, event="slice_imported")
            counts["slices"] += 1
            counts["updated"] += int(bool(previous))
        return counts


    def get_item(self, item_id):
        row = self.db.execute("SELECT data FROM items WHERE id=?", (item_id,)).fetchone()
        if not row:
            raise ValueError("没有这个看板卡片")
        return dict(json.loads(row["data"]), id=item_id)

    def save_item(self, workflow, item, *, event="item_saved"):
        workflow_id = workflow["id"] if isinstance(workflow, dict) else str(workflow)
        if not self.db.execute("SELECT 1 FROM workflows WHERE id=?", (workflow_id,)).fetchone():
            raise ValueError("卡片所属工作流不存在")
        now = time.time()
        prepared = dict(item)
        prepared["id"] = prepared.get("id") or uid()
        prepared["title"] = str(prepared.get("title") or "").strip()
        prepared["type"] = prepared.get("type") or "story"
        prepared["status"] = prepared.get("status") or "backlog"
        if prepared["type"] not in {"story", "slice", "workflow"}:
            raise ValueError("卡片类型只能是 story、slice 或 workflow")
        if prepared["status"] not in BOARD_ORDER:
            raise ValueError("卡片状态不在看板列中")
        if not prepared["title"]:
            raise ValueError("卡片标题不能为空")
        prepared["workflow"] = workflow_id
        prepared["priority"] = prepared.get("priority") or "P1"
        prepared["blocked"] = bool(prepared.get("blocked"))
        prepared["created"] = prepared.get("created") or now
        prepared["updated"] = now
        prepared.setdefault("position", 9999)
        with self.db:
            # 卡号（US-01 / SL-03）只在工作流内唯一，跨项目会重名；重名时按工作流加前缀，不许互相覆盖。
            owner = self.db.execute("SELECT workflow FROM items WHERE id=?", (prepared["id"],)).fetchone()
            if owner is not None and owner["workflow"] != workflow_id:
                prepared["id"] = f"{workflow_id[:8]}-{prepared['id']}"
            self.db.execute(
                "INSERT INTO items VALUES (?, ?, ?) ON CONFLICT(id) DO UPDATE SET data=excluded.data",
                (prepared["id"], workflow_id, encode(prepared)),
            )
            self.db.execute(
                "INSERT INTO item_events(item, at, kind, data) VALUES (?, ?, ?, ?)",
                (prepared["id"], now, event, encode({"status": prepared["status"]})),
            )
        return prepared

    def ensure_workflow_card(self, workflow):
        workflow_id = workflow["id"] if isinstance(workflow, dict) else str(workflow)
        if self.items(workflow_id):
            return None
        match = next((item for item in self.workflows() if item["id"] == workflow_id), None)
        if not match:
            raise ValueError("工作流不存在")
        card = {
            "id": f"wf-{workflow_id}", "type": "workflow", "title": match["name"],
            "status": self._workflow_card_status(workflow_id), "priority": "P0",
            "position": 0, "blocked": False, "blocked_reason": "",
        }
        return self.save_item(workflow_id, card, event="workflow_card")

    def _workflow_card_status(self, workflow_id):
        tasks = self.get_tasks(workflow_id)
        if not tasks:
            return "backlog"
        task = tasks[0]
        state = task.get("state")
        draft = task.get("draft") or {}
        if state in {"accepted"}:
            return "done"
        if state == "stopped":
            # 停下不等于做完：STOP/人工叫停的活停在「待验收」，等人或 planner 定返工还是重定标。
            return "review"
        if state in {"web_running", "cli_running", "executing", "cli_unknown"}:
            # 待核对的 CLI 任务仍在执行端，不能提前挂到“待验收”等人点通过。
            return "running"
        if state in {"reviewing", "pending", "paused", "attention"}:
            return "review"
        if state == "draft":
            return "ready" if draft.get("target") == "executor" else "design"
        return "design"

    def _item_status(self, item, task=None):
        status = item.get("status") or "backlog"
        if item.get("type") == "workflow":
            return self._workflow_card_status(item["workflow"])
        if item.get("task_id") and task and item["task_id"] == task.get("id"):
            state = task.get("state")
            if task.get("item_id") == item.get("id") and state in {"planning", "draft"}:
                return "running"
            if state == "accepted":
                # 任务已经验收通过，卡片就该在「已完成」；不再靠库里的旧 status 决定。
                return "done"
            if state in {"paused", "failed"}:
                # 暂停/失败不等于做完了：卡片退回待执行，别让人以为它在等签收。
                return "ready"
            if state in {"reviewing", "pending"}:
                return "review"
            if state in {"web_running", "cli_running", "executing", "cli_unknown"}:
                return "running"
            if state in TERMINAL:
                # 收尾（停止/验收）不等于做完：停在「待验收」等人决定返工还是重定标，
                # 别默默退回待执行被自动链再抓起来跑一遍。
                return "review"
            if state == "draft":
                return "ready" if (task.get("draft") or {}).get("target") == "executor" else "design"
        return status

    def _rollup_status(self, kids):
        """父卡状态由子切片汇总：全完成才算完成，否则取正在推进的最远一列。"""
        states = [kid["status"] for kid in kids]
        if all(state == "done" for state in states):
            return "done"
        for key in ("running", "review", "ready", "design"):
            if key in states:
                return key
        return "backlog"

    def board(self, workflow=None):
        if workflow is None:
            workflows = self.workflows()
        else:
            selected = workflow if isinstance(workflow, dict) else next(
                (item for item in self.workflows() if item["id"] == workflow), None)
            workflows = [selected] if selected else []
        if not workflows:
            raise ValueError("还没有工作流")
        task_map = {}
        for entry in workflows:
            self.ensure_workflow_card(entry)
            tasks = self.get_tasks(entry["id"])
            task_map[entry["id"]] = tasks[0] if tasks else None
        cards = []
        flows = []
        for entry in workflows:
            task = task_map[entry["id"]]
            # 工作流是“自动流程”，不是看板工作项：它只进顶部流程条，不占六列。
            # 每个项目都出一条，哪怕它没有看板卡。
            flows.append({
                "id": f"wf-{entry['id']}", "type": "workflow", "title": entry["name"],
                "workflow": entry["id"], "workflow_name": entry["name"],
                "executor": executor_of(entry),
                "executor_label": EXECUTOR_NAMES.get(executor_of(entry), executor_of(entry)),
                "status": self._workflow_card_status(entry["id"]),
                "state": (task or {}).get("state"),
                "round": (task or {}).get("round"),
                "task_id": (task or {}).get("id"),
                # 泳道「等了多久」要有个真时间戳：停下来的项目靠它排在待办最前面。
                "since": (task or {}).get("round_at") or (task or {}).get("started") or 0,
                "attention": bool(needs_human(task)) if task else False,
                "blocked": bool(task and (task.get("manual_attention") or
                                          task.get("state") in {"paused", "cli_unknown"})),
                "blocked_reason": (task or {}).get("reason") or "",
                "cancelled": entry.get("cancelled"),
                "cancel_reason": entry.get("cancel_reason") or "",
            })
            stored = self.items(entry["id"])
            visible = [item for item in stored if item.get("type") != "workflow"] or stored
            for item in visible:
                if item.get("type") == "workflow":
                    continue
                card = dict(item)
                card["status"] = self._item_status(card, task)
                card["status_label"] = dict(BOARD_COLUMNS)[card["status"]]
                card["workflow_name"] = entry["name"]
                card["executor"] = executor_of(entry)
                card["executor_label"] = EXECUTOR_NAMES.get(card["executor"], card["executor"])
                card["blocked"] = bool(card.get("blocked"))
                # 卡片挂着的任务停在暂停/失败/待核对：卡面上要看得见，否则点了“开始”才知道被占着。
                if card.get("task_id") and task and card["task_id"] == task.get("id") \
                        and task.get("state") in {"paused", "failed", "cli_unknown"}:
                    card["task_paused"] = task.get("state")
                cards.append(card)
        key_of = lambda card: (card["workflow"], bare_id(str(card["id"]), card["workflow"]))
        by_key = {key_of(card): card for card in cards}
        # 父子关系按“工作流 + 去前缀卡号”对，免得两个项目都有 US-01 时互相串。
        groups, loose = {}, []
        for card in cards:
            if card["type"] != "slice" or card.get("archived"):
                continue
            parent = str(card.get("parent") or "")
            owner = by_key.get((card["workflow"], bare_id(parent, card["workflow"]))) if parent else None
            if owner is not None and owner["type"] == "story":
                groups.setdefault(key_of(owner), []).append(card)
            else:
                card["parent"] = bare_id(parent, card["workflow"]) if parent else ""
                card["parent_title"] = ""
                loose.append(card)
        board_cards = []
        for card in cards:
            if card["type"] != "story":
                continue
            kids = groups.get(key_of(card), [])
            kids.sort(key=lambda kid: (BOARD_ORDER.get(kid["status"], 99), str(kid.get("id"))))
            card["children"] = len(kids)
            card["children_done"] = sum(1 for kid in kids if kid["status"] == "done")
            if kids:
                # 故事是卡，切片是卡里的子任务：故事停在哪一列由切片汇总决定。
                card["status"] = self._rollup_status(kids)
                card["status_label"] = dict(BOARD_COLUMNS)[card["status"]]
                card["blocked"] = card["blocked"] or any(kid["blocked"] for kid in kids)
            card["archivable"] = bool(kids) and all(kid["status"] == "done" for kid in kids) \
                and not card.get("archived")
            card["slices"] = [{
                "id": kid["id"], "title": kid.get("title", ""), "status": kid["status"],
                "status_label": kid["status_label"], "priority": kid.get("priority", ""),
                "blocked": kid["blocked"], "blocked_reason": kid.get("blocked_reason", ""),
                "task_paused": kid.get("task_paused", ""),
                "executor": kid.get("executor", ""),
                "executor_label": kid.get("executor_label", ""),
            } for kid in kids]
            board_cards.append(card)
        board_cards.extend(loose)
        cards = board_cards
        # 轮到的故事却没切片：流程到这里就断了（next_auto_item 会直接跳过它）。
        # 与其让卡安静地挂着“待拆成切片”，不如当场标成阻塞，说明断在哪。
        stories = sorted((card for card in cards
                          if card["type"] == "story" and not card.get("archived")),
                         key=lambda card: card.get("position") or 0)
        pending = [card for card in stories if card["status"] != "done"]
        if pending and not pending[0].get("children"):
            head = pending[0]
            head["blocked"] = True
            head["blocked_reason"] = head.get("blocked_reason") or (
                "这条故事还没有切片，自动推进到这里会停：补上切片（设计里写 SL 行）才能继续")
        archived = [card for card in cards if card.get("archived")]
        cards = [card for card in cards if not card.get("archived")]
        cards.sort(key=lambda item: (
            BOARD_ORDER.get(item["status"], 99),
            item.get("position", 9999),
            str(item.get("title", "")),
        ))
        columns = []
        for key, label in BOARD_COLUMNS:
            in_column = [item for item in cards if item["status"] == key]
            columns.append({
                "key": key, "label": label, "count": len(in_column), "cards": in_column,
                "wip": "1" if key == "running" else "",
            })
        headline = ({"id": None, "name": "全部工作流", "mode": "", "run_mode": ""}
                    if len(workflows) > 1 else
                    {key: workflows[0].get(key) for key in ("id", "name", "mode", "run_mode")})
        return {
            "workflow": headline, "workflow_count": len(workflows),
            "task": {}, "columns": columns, "count": len(cards),
            "blocked": sum(1 for item in cards if item.get("blocked")),
            "slices": sum(len(card.get("slices") or []) for card in cards),
            "flows": flows,
            "archived": len(archived),
            "archivable": sum(1 for card in cards if card.get("archivable")),
            "archived_cards": archived,
        }

    def archive_item(self, item_id, archived=True):
        item = self.get_item(item_id)
        if item.get("type") == "workflow":
            raise ValueError("工作流卡不能归档")
        return self.save_item(item["workflow"], dict(item, archived=bool(archived)),
                              event="archived" if archived else "unarchived")

    def archive_done(self, workflow=None):
        """一键归档：故事下所有切片都完成的故事卡，从需求池收起来。"""
        data = self.board(workflow)
        done = [card for column in data["columns"] for card in column["cards"]
                if card.get("archivable")]
        for card in done:
            self.archive_item(card["id"], True)
        return len(done)

    def close_item(self, item_id, *, note="人工验收通过", evidence=None):
        """验收通过时按列序推到「已完成」，不跳列；每一步都留在卡片历史里。"""
        item = self.get_item(item_id)
        if item.get("status") == "done":
            return item
        if item.get("blocked"):
            # 卡是被“请求人工决策”这类临时阻塞挂住的，验收通过就该一起清掉。
            item = self.unblock_item(item["id"], actor="human")
        steps = [key for key, _ in BOARD_COLUMNS][BOARD_ORDER[self._item_status(item)] + 1:]
        for status in steps:
            if item.get("status") == "done":
                break
            item = self.move_item(item["id"], status, actor="human", approved=True,
                                  note=note, evidence=evidence)
        return item

    def fill_queue(self, workflow_id):
        """队列轮到一条没有切片的故事时，按一条切片补上，别让自动推进停在"待拆"。

        设计阶段没给这条故事写 SL 行，流程就一直静默卡着——这里补一条整体切片，
        并把它记成"自动拆"，免得日后看历史以为是设计产出。
        """
        items = [item for item in self.items(workflow_id) if not item.get("archived")]
        latest = self._task_by_item(workflow_id)
        stories = sorted((item for item in items if item.get("type") == "story"),
                         key=lambda item: item.get("position") or 0)
        slices = [item for item in items if item.get("type") == "slice"]
        for story in stories:
            bare = bare_id(str(story["id"]), workflow_id)
            kids = [item for item in slices
                    if bare_id(str(item.get("parent") or ""), workflow_id) == bare]
            if kids:
                if all(self._slice_done(item, latest.get(bare_id(str(item["id"]), workflow_id)))
                       for item in kids):
                    continue
                # 轮到这条了，它自己有片子，交给 next_auto_item 去挑。
                return None
            if self._slice_done(story, latest.get(bare)):
                continue
            return self.auto_slice(story)
        return None

    def auto_slice(self, story):
        """给一条没切片的、轮到执行的故事补一条"整体交付"切片。"""
        workflow_id = story["workflow"]
        used = {bare_id(str(item["id"]), workflow_id)
                for item in self.items(workflow_id) if item.get("type") == "slice"}
        number = 1
        while f"SL-{number:02d}" in used:
            number += 1
        title = str(story.get("title") or "未命名故事").split("（")[0].strip()
        # 有些故事标题被写成「· P1 · 区域气候不同」，直接拼进切片标题会变成「实现 · · P1 · …」。
        title = re.sub(r"^[·•\s]*(P[0-2]\s*[·:：-]\s*)?", "", title).strip(" ·•")
        body = (story.get("body") or "").strip()
        note = "> 这条切片由看板自动拆出：设计没为它提供 SL 行，先按一条整体交付推进。"
        item = {
            "id": f"SL-{number:02d}", "type": "slice", "title": f"实现 · {title}",
            "parent": bare_id(str(story["id"]), workflow_id),
            "priority": story.get("priority") or "P1", "status": "ready",
            "position": 100 + number, "body": (body + "\n\n" + note).strip(),
            "files": [], "tests": False, "warning": "自动拆切片：设计未提供 SL 行",
        }
        saved = self.save_item(workflow_id, item, event="slice_auto")
        if story.get("blocked"):
            self.unblock_item(story["id"], actor="system")
        return saved

    def _story_done(self, story):
        """故事做完没有：看它名下切片；一条切片都没有就看卡片自己的状态。"""
        workflow_id = story["workflow"]
        bare = bare_id(str(story["id"]), workflow_id)
        kids = [item for item in self.items(workflow_id)
                if item.get("type") == "slice" and not item.get("archived")
                and bare_id(str(item.get("parent") or ""), workflow_id) == bare]
        if not kids:
            return (story.get("status") or "") == "done"
        latest = self._task_by_item(workflow_id)
        return all(self._slice_done(item, latest.get(bare_id(str(item["id"]), workflow_id)))
                   for item in kids)

    def cancel_workflow(self, workflow_id, reason="用户取消本项目"):
        """取消整个项目：没做完的卡全部归档，剩下的故事不再排队，项目进收口。"""
        workflow = self.get_workflow(workflow_id)
        items = self.items(workflow_id)
        latest = self._task_by_item(workflow_id)
        closed = 0
        for item in items:
            if item.get("archived") or item.get("type") not in {"story", "slice"}:
                continue
            done = (self._story_done(item) if item.get("type") == "story"
                    else self._slice_done(item, latest.get(bare_id(str(item["id"]), workflow_id))))
            extra = {} if done else {"cancelled": True}
            self.save_item(workflow_id, dict(item, archived=True, warning="", **extra),
                           event="archived" if done else "cancelled")
            closed += 0 if done else 1
        data = dict(workflow)
        data.pop("id", None)
        data.pop("name", None)
        data["cancelled"] = time.time()
        data["cancel_reason"] = str(reason).strip() or "用户取消本项目"
        with self.db:
            self.db.execute("UPDATE workflows SET data=? WHERE id=?",
                            (json.dumps(data, ensure_ascii=False), workflow_id))
        return {"workflow": workflow_id, "closed": closed, "reason": data["cancel_reason"]}

    def next_auto_item(self, workflow_id):
        """自动推进：按故事顺序找下一张该干的切片卡。

        返回 None 表示这一步该停（有卡在跑/在审、有阻塞、或者本工作流全做完了）。
        只认切片卡——故事卡停在哪个阶段由切片汇总，不能直接起任务。
        """
        items = [item for item in self.items(workflow_id) if not item.get("archived")]
        tasks = {entry["id"]: entry for entry in self.get_tasks(workflow_id)}
        stories = sorted((item for item in items if item.get("type") == "story"),
                         key=lambda item: item.get("position") or 0)
        for story in stories:
            bare = bare_id(str(story["id"]), workflow_id)
            slices = sorted((item for item in items if item.get("type") == "slice"
                             and bare_id(str(item.get("parent") or ""), workflow_id) == bare),
                            key=lambda item: item.get("position") or 0)
            if not slices:
                continue
            if all(self._item_status(card, tasks.get(card.get("task_id"))) == "done" for card in slices):
                continue
            for card in slices:
                status = self._item_status(card, tasks.get(card.get("task_id")))
                if status == "done":
                    continue
                if card.get("blocked"):
                    return None
                if status in {"running", "review"}:
                    return None
                bound = tasks.get(card.get("task_id")) if card.get("task_id") else None
                if bound and bound.get("state") in {"stopped", "failed"}:
                    # 人工停过的卡不自己复活，等人拍板。
                    return None
                if bound and bound.get("state") not in TERMINAL:
                    return None
                return card
        return None

    def promote_ready(self, item_id, *, note="自动推进：按看板顺序顶到待执行"):
        """把还没过审批的卡顶到「待执行」。自动模式下别再让人为每一步点一次批准。"""
        item = self.get_item(item_id)
        current = BOARD_ORDER[self._item_status(item)]
        target = BOARD_ORDER["ready"]
        if current >= target:
            return item
        for status in [key for key, _ in BOARD_COLUMNS][current + 1:target + 1]:
            item = self.move_item(item_id, status, actor="system", approved=True, note=note)
        return item

    def move_item(self, item_id, status, *, actor, approved=False, evidence=None, note=""):
        item = self.get_item(item_id)
        if item.get("type") == "workflow":
            raise ValueError("工作流卡由任务状态自动推进，不能手动移动")
        if item.get("archived"):
            raise ValueError("这张卡已归档，先恢复再移动")
        if item.get("type") == "story":
            bare = bare_id(str(item["id"]), item["workflow"])
            kids = [other for other in self.items(item["workflow"])
                    if other.get("type") == "slice"
                    and bare_id(str(other.get("parent") or ""), item["workflow"]) == bare]
            if kids:
                raise ValueError("故事卡停在哪个阶段由切片汇总，请直接推进切片")
        if status not in BOARD_ORDER:
            raise ValueError("目标列不存在")
        # 卡片显示的状态可能来自它挂着的任务（暂停时显示待执行/待验收），
        # 判定“从哪一列挪过来”必须用同一个口径，否则界面显示 A 列、后端认为 B 列。
        bound = None
        if item.get("task_id"):
            try:
                bound = self.get_task(item["task_id"])
            except ValueError:
                bound = None
        current = self._item_status(item, bound)
        if status == current:
            return item
        forward = status in ITEM_FORWARD.get(current, set())
        backward = status in ITEM_BACK.get(current, set())
        if not forward and not backward:
            raise ValueError(f"不允许从 {current} 直接移动到 {status}，不能跳列或跳回更早阶段")
        if item.get("blocked"):
            raise ValueError("卡片仍有阻塞，先解除阻塞再推进")
        actor = (actor or "").strip().lower()
        if actor not in {"human", "chatgpt", "doubao", "system"}:
            raise ValueError("推进来源不合法")
        if actor in {"chatgpt", "doubao"} and not evidence:
            raise ValueError("模型推进必须附证据，不能只说“完成了”")
        policy = MOVE_APPROVAL.get((current, status), "auto")
        if policy in {"approve", "signoff"} and not approved and actor != "human":
            raise ValueError("这一步需要人工审核")
        if status == "done" and actor != "human":
            raise ValueError("进入已完成必须人工签收")
        if status == "running":
            # WIP 也按“卡片实际停在哪一列”算，不能拿库里那份可能过期的 status 当依据。
            tasks = {entry["id"]: entry for entry in self.get_tasks(item["workflow"])}
            active = [other for other in self.items(item["workflow"])
                      if other["id"] != item_id
                      and self._item_status(other, tasks.get(other.get("task_id"))) == "running"]
            if active:
                raise ValueError("执行中列已满，先完成当前卡片")
        # 人手动把卡往回挪 = 明确表态：这条卡上挂着的死任务要停掉，不能让僵尸任务继续钉住卡片。
        # 只处理“已经停住”的任务；正在执行/审阅的任务由它自己的流程推进，别在这儿误杀。
        if bound is not None and bound.get("state") in TERMINAL:
            item = dict(item, task_id="")
        elif backward and bound is not None and bound.get("state") in {"paused", "failed"}:
            self._change(bound, "stopped", {"note": "看板人工退回卡片"},
                         state="stopped", reason="看板人工退回卡片")
            item = dict(item, task_id="")
        history = list(item.get("history") or [])
        history.append({"at": time.time(), "from": current, "to": status,
                        "actor": actor, "approved": bool(approved), "note": note})
        item.update(status=status, blocked=False, blocked_reason="", history=history[-20:])
        prepared = self.save_item(item["workflow"], item, event="item_moved")
        with self.db:
            self.db.execute(
                "INSERT INTO item_events(item, at, kind, data) VALUES (?, ?, ?, ?)",
                (item_id, time.time(), "move",
                 encode({"from": current, "to": status, "actor": actor,
                         "approved": bool(approved), "evidence": evidence or {}, "note": note})),
            )
        return prepared

    def block_item(self, item_id, reason, *, actor="human"):
        item = self.get_item(item_id)
        if item.get("type") == "workflow":
            raise ValueError("工作流卡的阻塞由任务状态决定")
        if not str(reason or "").strip():
            raise ValueError("必须写阻塞原因")
        item.update(blocked=True, blocked_reason=str(reason).strip())
        return self.save_item(item["workflow"], item, event="item_blocked")

    def unblock_item(self, item_id, *, actor="human"):
        item = self.get_item(item_id)
        if item.get("type") == "workflow":
            raise ValueError("工作流卡的阻塞由任务状态决定")
        if not item.get("blocked"):
            return item
        item.update(blocked=False, blocked_reason="")
        return self.save_item(item["workflow"], item, event="item_unblocked")

    def complete_item(self, item_id, *, evidence=None, note=""):
        """验收通过就直接落进「已完成」。

        以前 review→done 只认 actor="human"，于是 ChatGPT 明明判了 ACCEPT、
        任务页显示“验收通过”，看板卡还钉在「待验收」等人再点一次——那正是
        用户不满的“多余的人工”。模型验收同样带证据（raw sha256、附件清单），
        要反悔可以人工把卡退回「待验收」。
        """
        item = self.get_item(item_id)
        if item.get("type") == "workflow" or item.get("status") == "done":
            return item
        history = list(item.get("history") or [])
        history.append({"at": time.time(), "from": item.get("status"), "to": "done",
                        "actor": "chatgpt", "approved": True, "note": note})
        item.update(status="done", blocked=False, blocked_reason="", history=history[-20:])
        prepared = self.save_item(item["workflow"], item, event="item_done")
        with self.db:
            self.db.execute(
                "INSERT INTO item_events(item, at, kind, data) VALUES (?, ?, ?, ?)",
                (item_id, time.time(), "done", encode({"note": note, "evidence": evidence or {}})),
            )
        return prepared

    def rebind_item(self, task):
        """任务被停掉时卡片会退回「待执行」并清空 task_id，续跑后要重新挂回「执行中」。"""
        try:
            item = self.item_for_task(task["id"], task.get("item_id"))
            if item and item["status"] == "ready" and not item.get("blocked"):
                self.move_item(item["id"], "running", actor="human", note="任务继续执行")
        except (ValueError, KeyError):
            return

    def item_for_task(self, task_id, item_id=None):
        """卡片可能被人工从「执行中」退回「待执行」，task_id 会被清空，所以再按 item_id 兜一次。"""
        found = next((item for item in self.items() if item.get("task_id") == task_id), None)
        if found or not item_id:
            return found
        return next((item for item in self.items() if item.get("id") == item_id), None)

    def _mirror_item_action(self, task, action, source, content, meta):
        """把 RELAY_RESULT / RELAY_CONTROL 映射成卡片推进；失败只记录，不打断任务。"""
        try:
            item = self.item_for_task(task["id"], task.get("item_id"))
            if not item:
                return
            evidence = {
                "action": action, "source": source, "round": task.get("round"),
                "raw_sha256": meta.get("sha256"), "files": [f["name"] for f in meta.get("files") or []],
                "note": str(content or "")[:200],
            }
            if source == "executor" and action == "DONE":
                if item["status"] == "running":
                    self.move_item(item["id"], "review", actor="doubao", evidence=evidence,
                                   note=f"{executor_name(task.get('config'))} 执行报告已提交")
            elif source == "planner" and action == "REWORK":
                if item["status"] == "review":
                    self.move_item(item["id"], "running", actor="chatgpt", evidence=evidence,
                                   note="审阅判定返工")
            elif source == "executor" and action in {"BLOCKED", "FAILED"}:
                self.block_item(item["id"], f"执行端 {action}：{str(content or '')[:160]}")
            elif source == "planner" and action == "ACCEPT":
                # ChatGPT 判了验收通过，卡片就别再挂在「待验收」等人工重复签一次。
                if item["status"] != "done":
                    self.complete_item(item["id"], evidence=evidence,
                                   note=f"{planner_name(task.get('config'))} 判定验收通过")
            elif source == "planner" and action == "PAUSE":
                self.block_item(item["id"], f"{planner_name(task.get('config'))} 请求人工决策：{str(content or '')[:160]}")
            elif source == "planner" and action == "STOP":
                # STOP 是内容结论，流程只负责把它记下来并挂起这张卡：
                # 返工还是重定标由 planner 或人来定，流程不代判、不摘要、也不悄悄放回待执行。
                self.block_item(item["id"], f"{planner_name(task.get('config'))} 判 STOP（未通过）：等规划端或人定返工 / 重定标，"
                                            "流程不代判，结论见本轮审阅记录")
        except (ValueError, KeyError):
            return


    def save_workflow(self, workflow_id, name, chatgpt, doubao, roots, mode, rounds, round_minutes, total_minutes,
                      cli=None, chatgpt_auto=True, chatgpt_after_cli=False,
                      planner_type=None, executor_type=None, brief=None):
        if not name.strip() or not valid_link(chatgpt):
            raise ValueError("请填写工作流名称和规划端私有会话链接")
        if mode not in {"manual", "guided"} or not (1 <= rounds <= 99 and 1 <= round_minutes <= total_minutes <= 10080):
            raise ValueError("轮数应为 1–99，分钟数应为 1–10080，且总时限至少等于单轮时限")
        if any(not Path(root).is_dir() or Path(root).resolve() == Path(Path(root).anchor) for root in roots):
            raise ValueError("授权目录必须存在，且不能授权整个磁盘")
        workflow_id = workflow_id or uid()
        previous = self.db.execute("SELECT data FROM workflows WHERE id=?", (workflow_id,)).fetchone()
        old = json.loads(previous["data"]) if previous else {}
        planner_type = (planner_type or old.get("planner_type") or "chatgpt").strip()
        executor_type = (executor_type or old.get("executor_type") or
                         (cli or {}).get("type") or "doubao").strip()
        if not planner_type or not executor_type:
            raise ValueError("对话端和执行端类型不能为空")
        if executor_type == "doubao" and not doubao.strip():
            raise ValueError("请填写执行端会话名称")
        configuration = dict(chatgpt=chatgpt, doubao=doubao.strip(), roots=roots, mode=mode,
                             rounds=rounds, round_minutes=round_minutes, total_minutes=total_minutes,
                             chatgpt_auto=bool(chatgpt_auto), chatgpt_after_cli=bool(chatgpt_auto and chatgpt_after_cli),
                             planner_type=planner_type, executor_type=executor_type,
                             planner={"type": planner_type, "url": chatgpt},
                             executor={"type": executor_type})
        if previous:
            configuration["run_mode"] = old.get("run_mode") or (
                "auto" if old.get("chatgpt_auto", True) else "manual")
            if old.get("brief"):
                configuration["brief"] = old["brief"]
        else:
            configuration["run_mode"] = "auto" if chatgpt_auto else "manual"
        if brief:
            configuration["brief"] = dict(brief)
        if cli is not None:
            path = Path(cli["project"]).resolve(strict=True)
            if not path.is_dir() or path == Path(path.anchor):
                raise ValueError("请选择具体的 CLI 项目目录")
            session = str(cli.get("session") or "")
            if session and not valid_session(session):
                raise ValueError("请输入有效的 CLI 会话 ID")
            binding = {"project": str(path), "session": session, "type": executor_type}
            model = str(cli.get("model") or "").strip()
            if model:
                ok, hint = model_rule(executor_type)
                if not ok(model):
                    raise ValueError(hint)
                binding["model"] = model
            if "auto" in cli:
                binding["auto"] = bool(cli["auto"])
            elif isinstance(old.get("cli"), dict) and "auto" in old["cli"]:
                # 界面不提供这个开关时，别把已经收窄的执行端权限又放回去。
                binding["auto"] = bool(old["cli"]["auto"])
            configuration["cli"] = binding
        with self.db:
            self.db.execute(
                "INSERT INTO workflows VALUES (?, ?, ?) ON CONFLICT(id) DO UPDATE SET name=excluded.name, data=excluded.data",
                (workflow_id, name.strip(), encode(configuration)),
            )
        return workflow_id

    def bind_executor(self, workflow_id, executor_type, project, session="", model="", auto=None):
        """网页端改执行端：只动执行端相关字段，轮次、投递和看板配置保持原样。"""
        row = self.db.execute("SELECT data FROM workflows WHERE id=?", (workflow_id,)).fetchone()
        if row is None:
            raise ValueError("没有这个工作流")
        path = Path(project).resolve(strict=True)
        if not path.is_dir() or path == Path(path.anchor):
            raise ValueError("请选择具体的 CLI 项目目录")
        session = str(session or "").strip()
        if session and not valid_session(session):
            raise ValueError("请输入有效的 CLI 会话 ID")
        binding = {"project": str(path), "session": session, "type": executor_type}
        model = str(model or "").strip()
        if model:
            ok, hint = model_rule(executor_type)
            if not ok(model):
                raise ValueError(hint)
            binding["model"] = model
        if auto is not None:
            binding["auto"] = bool(auto)
        data = json.loads(row["data"])
        data["executor_type"] = executor_type
        data["executor"] = dict(data.get("executor") or {}, type=executor_type)
        data["cli"] = binding
        with self.db:
            self.db.execute("UPDATE workflows SET data=? WHERE id=?",
                            (json.dumps(data, ensure_ascii=False), workflow_id))
        return dict(data, id=workflow_id)

    def get_tasks(self, workflow):
        rows = self.db.execute("SELECT * FROM tasks WHERE workflow=? ORDER BY seq DESC", (workflow,))
        return [dict(json.loads(row["data"]), revision=row["revision"]) for row in rows]

    def get_task(self, task_id):
        row = self.db.execute("SELECT data, revision FROM tasks WHERE id=?", (task_id,)).fetchone()
        if row is None:
            raise ValueError("没有这个任务")
        return dict(json.loads(row["data"]), revision=row["revision"])

    def timings(self, workflow, now=None):
        """按任务/故事/项目三个粒度算耗时，全从事件时间轴推，不另存计时器。

        任务耗时 = 首个事件到终态事件（未结束算到此刻）；
        执行耗时 = 各轮 cli_started → 收到结果；审阅耗时 = 各轮送审 → 收到审阅回复。
        三个数都是墙钟时间，含排队和等人。
        """
        now = time.time() if now is None else now
        items = {}
        for row in self.db.execute("SELECT id, data FROM items WHERE workflow=?", (workflow,)):
            data = json.loads(row["data"])
            items[row["id"]] = data

        def story_of(item_id):
            """切片挂故事：耗时先按任务算，再滚到切片所在的 US，最后滚项目。"""
            item = items.get(item_id) or {}
            parent = item.get("parent")
            if item.get("type") == "slice" and parent:
                if parent in items:
                    return parent
                # 卡片上的 parent 只写短号（US-01），真实 id 是 <工作流>-US-01。
                for key in items:
                    if key == parent or key.endswith("-" + parent):
                        return key
            return item_id

        def title_of(item_id):
            return (items.get(item_id) or {}).get("title") or (items.get(item_id) or {}).get("name") or ""
        rows = self.db.execute(
            "SELECT t.id, t.data, e.at, e.kind, e.data AS edata FROM tasks t LEFT JOIN events e ON e.task = t.id "
            "WHERE t.workflow=? ORDER BY t.seq DESC, e.seq", (workflow,)).fetchall()
        tasks, order = {}, []
        for row in rows:
            task_id = row["id"]
            if task_id not in tasks:
                tasks[task_id] = dict(json.loads(row["data"]), events=[])
                order.append(task_id)
            if row["at"] is not None:
                tasks[task_id]["events"].append((row["at"], row["kind"], row["edata"]))
        report = []
        for task_id in order:
            task = tasks[task_id]
            events = task["events"]
            times = [item[0] for item in events]
            start = min(times) if times else (task.get("started") or now)
            ended = task["state"] in TERMINAL
            finish = (max(times) if times else start) if ended else max(max(times) if times else start, now)
            executor = review = 0.0
            cli_open = web_open = None
            for at, kind, data in events:
                if kind == "cli_started":
                    cli_open = at
                elif kind in {"captured", "cli_problem", "cli_takeover"} and cli_open is not None:
                    executor += max(0.0, at - cli_open)
                    cli_open = None
                if kind == "web_started":
                    try:
                        target = json.loads(data or "{}").get("target")
                    except ValueError:
                        target = ""
                    web_open = at if target == "planner" else None
                elif kind in {"captured", "web_problem"} and web_open is not None:
                    review += max(0.0, at - web_open)
                    web_open = None
            if cli_open is not None and not ended:
                executor += max(0.0, finish - cli_open)
            if web_open is not None and not ended:
                review += max(0.0, finish - web_open)
            item = task.get("item_id") or ""
            story = story_of(item) if item else ""
            report.append({
                "id": task_id,
                "item": story,
                "slice": item,
                "title": title_of(item) or (task.get("goal") or "")[:60],
                "state": task["state"],
                "round": task.get("round"),
                "started": start,
                "seconds": max(0.0, finish - start),
                "executor": executor,
                "review": review,
                "running": task["state"] not in TERMINAL,
            })
        grouped = {}
        for row in report:
            key = row["item"] or "未挂故事"
            slot = grouped.setdefault(key, {"id": key, "title": title_of(row["item"]) or "未挂故事",
                                            "seconds": 0.0, "executor": 0.0, "review": 0.0,
                                            "tasks": 0, "done": 0})
            slot["seconds"] += row["seconds"]
            slot["executor"] += row["executor"]
            slot["review"] += row["review"]
            slot["tasks"] += 1
            slot["done"] += 0 if row["running"] else 1
        total = sum(row["seconds"] for row in report)
        span = 0.0
        if report:
            span = max(row["started"] + row["seconds"] for row in report) - min(row["started"] for row in report)
        return {
            "id": workflow,
            "seconds": total,
            "span": max(0.0, span),
            "tasks": len(report),
            "running": sum(1 for row in report if row["running"]),
            "executor": sum(row["executor"] for row in report),
            "review": sum(row["review"] for row in report),
            "items": sorted(grouped.values(), key=lambda slot: slot["seconds"], reverse=True),
            "rows": report,
        }

    def settlement(self, workflow_id, now=None):
        """结算界面用的一页账：范围、交付、耗时、过程账，全按库里的事实算。

        和结项报告同源，只是换成图能直接用的结构：总时长拆成执行/审阅/等待，
        故事级也各拆一份，前端拿去做环形图和横条。
        """
        now = time.time() if now is None else now
        workflow = self.get_workflow(workflow_id)
        timing = self.timings(workflow_id, now)
        items = self.items(workflow_id)
        latest = self._task_by_item(workflow_id)
        slices = [item for item in items if item.get("type") == "slice"]
        # 口径跟结项报告一致：没归档的 + 归档前已做完的算交付范围，取消时收起的算遗留。
        scope = [item for item in slices
                 if not item.get("archived")
                 or self._slice_done(item, latest.get(bare_id(str(item["id"]), workflow_id)))]
        dropped = [item for item in slices if item not in scope]
        stories = sorted((item for item in items if item.get("type") == "story"),
                         key=lambda item: item.get("position") or 0)
        by_story = {slot["id"]: slot for slot in timing.get("items") or []}

        rows = []
        for story in stories:
            bare = bare_id(str(story["id"]), workflow_id)
            kids = [item for item in slices
                    if bare_id(str(item.get("parent") or ""), workflow_id) == bare]
            live = [item for item in kids if item in scope]
            done = sum(1 for item in live
                       if self._slice_done(item, latest.get(bare_id(str(item["id"]), workflow_id))))
            slot = by_story.get(str(story["id"])) or {}
            seconds = slot.get("seconds", 0.0)
            executor = slot.get("executor", 0.0)
            review = slot.get("review", 0.0)
            rows.append({
                "id": bare,
                "title": story.get("title") or story.get("name") or bare,
                "seconds": seconds,
                "executor": executor,
                "review": review,
                "wait": max(0.0, seconds - executor - review),
                "tasks": slot.get("tasks", 0),
                "slices": len(live),
                "done": done,
                "cancelled": bool(story.get("cancelled")),
                "state": "done" if live and done == len(live) else (
                    "cancelled" if story.get("cancelled") else ("queue" if not live else "open")),
            })
        rows.sort(key=lambda row: row["seconds"], reverse=True)
        total = timing.get("seconds", 0.0)
        executor = timing.get("executor", 0.0)
        review = timing.get("review", 0.0)
        tasks = self.get_tasks(workflow_id)
        counts = self._event_counts([task["id"] for task in tasks])
        states = {}
        for task in tasks:
            states[task.get("state") or ""] = states.get(task.get("state") or "", 0) + 1
        done_slices = sum(1 for item in scope
                          if self._slice_done(item, latest.get(bare_id(str(item["id"]), workflow_id))))
        rows_all = timing.get("rows") or []
        started = min((row["started"] for row in rows_all), default=None)
        finished = max((row["started"] + row["seconds"] for row in rows_all), default=None)
        cli = dict(workflow.get("cli") or {})
        kind = workflow.get("executor_type") or cli.get("type") or "doubao"
        launched = self.db.execute(
            "SELECT COUNT(*), MAX(e.at) FROM events e JOIN tasks t ON e.task=t.id "
            "WHERE t.workflow=? AND e.kind='cli_started'", (workflow_id,)).fetchone()
        runs = int(launched[0] or 0)
        live_slices = [item for item in slices if not item.get("archived")]
        closed = bool(workflow.get("cancelled")) or self.workflow_finished(workflow_id)
        if not closed and not live_slices and not timing.get("running") and timing.get("tasks"):
            # 老项目可能只有故事没有切片：任务跑完、卡片也收起了，就算收口，别一直挂"进行中"。
            closed = True
        return {
            "id": workflow_id,
            "name": workflow["name"],
            "cancelled": workflow.get("cancelled"),
            "archived": bool(items) and all(item.get("archived") for item in items),
            "finished": closed,
            "cancel_reason": workflow.get("cancel_reason") or "",
            "report": workflow.get("report") or {},
            "started": started,
            "ended": finished,
            "seconds": total,
            "span": timing.get("span", 0.0),
            "executor": executor,
            "review": review,
            "wait": max(0.0, total - executor - review),
            "tasks": timing.get("tasks", 0),
            "running": timing.get("running", 0),
            "rounds": sum(int(task.get("round") or 1) for task in tasks),
            "executor_info": {
                "kind": kind,
                "project": cli.get("project") or ((workflow.get("roots") or [""])[0]),
                "session": cli.get("session") or "",
                "model": cli.get("model") or "",
                "runs": runs,
                "last": launched[1],
                "average": (executor / runs) if runs else 0.0,
            },
            "stories": rows,
            "stories_done": sum(1 for row in rows if row["state"] == "done"),
            "stories_total": len(rows),
            "slices": len(scope),
            "slices_done": done_slices,
            "slices_dropped": len(dropped),
            "states": states,
            "marks": counts,
            "at": now,
        }

    def settlements(self, now=None):
        """库里所有项目的结算摘要，给「历史总结」用；明细再按项目单独取。"""
        now = time.time() if now is None else now
        projects = []
        for workflow in self.workflows():
            timing = self.timings(workflow["id"], now)
            items = self.items(workflow["id"])
            archived = bool(items) and all(item.get("archived") for item in items)
            live_slices = [item for item in items
                           if item.get("type") == "slice" and not item.get("archived")]
            done = bool((workflow.get("report") or {}).get("at")) or bool(workflow.get("cancelled")) or archived
            if not done and not live_slices and not timing.get("running") and timing.get("tasks"):
                done = True
            if not done and timing.get("tasks"):
                try:
                    done = self.workflow_finished(workflow["id"])
                except (ValueError, KeyError):
                    done = False
            projects.append({
                "id": workflow["id"],
                "name": workflow["name"],
                "cancelled": workflow.get("cancelled"),
                "executor_kind": (workflow.get("executor_type")
                                  or (workflow.get("cli") or {}).get("type") or "doubao"),
                "seconds": timing.get("seconds", 0.0),
                "span": timing.get("span", 0.0),
                "executor": timing.get("executor", 0.0),
                "review": timing.get("review", 0.0),
                "tasks": timing.get("tasks", 0),
                "running": timing.get("running", 0),
                "finished": done,
                "archived": archived,
                "report": bool((workflow.get("report") or {}).get("path")),
            })
        projects.sort(key=lambda row: row["seconds"], reverse=True)
        by_exec = {}
        for row in projects:
            slot = by_exec.setdefault(row["executor_kind"], {
                "kind": row["executor_kind"], "projects": 0, "seconds": 0.0,
                "exec_time": 0.0, "review": 0.0, "tasks": 0})
            slot["projects"] += 1
            slot["seconds"] += row["seconds"]
            slot["exec_time"] += row["executor"]
            slot["review"] += row["review"]
            slot["tasks"] += row["tasks"]
        return {
            "projects": projects,
            "executors": sorted(by_exec.values(), key=lambda slot: slot["seconds"], reverse=True),
            "count": len(projects),
            "closed": sum(1 for row in projects if row["finished"]),
            "seconds": sum(row["seconds"] for row in projects),
            "span": sum(row["span"] for row in projects),
            "executor": sum(row["executor"] for row in projects),
            "review": sum(row["review"] for row in projects),
            "tasks": sum(row["tasks"] for row in projects),
            "at": now,
        }

    def active_tasks(self):
        rows = self.db.execute("SELECT data, revision FROM tasks WHERE active=1")
        return [dict(json.loads(row["data"]), revision=row["revision"]) for row in rows]

    def stop_pending(self):
        """判了 STOP、还没把裁决权交回 planner 的任务：流程要去问方向，不是等着人来看板点。"""
        rows = self.db.execute("SELECT data, revision FROM tasks")
        found = []
        for row in rows:
            task = dict(json.loads(row["data"]), revision=row["revision"])
            if task.get("state") != "stopped":
                continue
            if not "判 STOP" in str(task.get("reason") or ""):
                continue
            if task.get("manual_attention"):
                # 已经交给人看了（比如这轮根本没报告可回放）：别再每分钟撞一次。
                continue
            found.append(task)
        return found

    def events(self, task):
        rows = self.db.execute("SELECT * FROM events WHERE task=? ORDER BY seq", (task,))
        return [dict(row, data=json.loads(row["data"])) for row in rows]

    def log_lines(self, since=0, limit=200, connection=None):
        """「实时日志」页的数据源：全工作流的事件流，按 seq 增量取，前端只管往后追加。

        connection 允许调用方用自己的连接（网页端读日志走独立连接，不跟投递线程抢同一只句柄）。
        """
        try:
            since = max(int(since or 0), 0)
        except (TypeError, ValueError):
            since = 0
        try:
            limit = min(max(int(limit or 200), 1), 500)
        except (TypeError, ValueError):
            limit = 200
        db = connection or self.db
        rows = db.execute(
            "SELECT e.seq, e.task, e.at, e.kind, e.data, t.workflow FROM events e "
            "LEFT JOIN tasks t ON t.id = e.task WHERE e.seq > ? ORDER BY e.seq DESC LIMIT ?",
            (since, limit),
        ).fetchall()
        names = {row["id"]: row["name"] for row in db.execute("SELECT id, name FROM workflows")}
        lines = []
        for row in reversed(rows):
            data = json.loads(row["data"])
            text = next((str(data[key]) for key in ("reason", "note", "goal", "text")
                         if data.get(key)), "")
            lines.append({
                "seq": row["seq"], "at": row["at"], "task": row["task"],
                "workflow": row["workflow"] or "",
                "workflow_name": names.get(row["workflow"] or "", ""),
                "round": data.get("round"), "kind": row["kind"],
                "text": " ".join(text.split())[:200],
            })
        return {"lines": lines, "cursor": lines[-1]["seq"] if lines else since}

    def _event(self, task, kind, details):
        self.db.execute(
            "INSERT INTO events(task, at, kind, data) VALUES (?, ?, ?, ?)",
            (task["id"], time.time(), kind, encode(dict(
                details, round=task["round"], state=task["state"],
            ))),
        )

    def start(self, workflow, goal="", source="planner", item_id=None):
        if source not in WAITING.values():
            raise ValueError("无效的来源")
        if item_id:
            item = self.get_item(item_id)
            if item.get("workflow") != workflow["id"]:
                raise ValueError("卡片不属于这个工作流")
            if item.get("status") != "ready":
                raise ValueError("只有待执行的卡片才能启动任务")
            if item.get("blocked"):
                # 人点“开始”本身就是表态：这条卡可以继续。旧阻塞留痕后清掉，
                # 不然卡上明明有“开始”，点了只会被一句“仍有阻塞”顶回来。
                item = self.unblock_item(item_id)
            tasks = {entry["id"]: entry for entry in self.get_tasks(workflow["id"])}
            busy = [other for other in self.items(workflow["id"])
                    if other["id"] != item_id
                    and self._item_status(other, tasks.get(other.get("task_id"))) == "running"]
            if busy:
                raise ValueError("执行中列已满，先完成当前卡片")
        task_id = uid()
        now = time.time()
        mode = "manual" if source == "executor" else workflow["mode"]
        task = dict(id=task_id, config=workflow, mode=mode, started=now,
                    round_at=now, round=1, state="planning" if source == "planner" else "executing",
                    goal=checked_text(goal), draft=None, reason="", resume="", last_failure=False)
        if item_id:
            task["item_id"] = item_id

        if source == "executor" and (workflow.get("cli") or {}).get("session"):
            task["history_import"] = True
        if source == "planner" and mode == "manual":
            task["chatgpt_import"] = True
        if mode == "guided":
            if not goal.strip():
                raise ValueError("请输入初始目标")
            task["state"] = "draft"
            task["draft"] = draft("planner", "goal", protocol.planner_prompt(
                workflow["id"], task_id, goal, executor_name(workflow)))
        try:
            with self.db:
                self.db.execute(
                    "INSERT INTO tasks VALUES (?, ?, (SELECT COALESCE(MAX(seq), 0)+1 FROM tasks), 0, 1, ?)",
                    (task_id, workflow["id"], encode(task)),
                )
                self._event(task, "start", {"goal": goal, "source": source})
        except sqlite3.IntegrityError as error:
            busy = [entry for entry in self.active_tasks()
                    if entry.get("workflow") == workflow["id"]
                    or (entry.get("config") or {}).get("id") == workflow["id"]]
            if busy:
                head = busy[0]
                raise ValueError(
                    f"「{workflow['name']}」还有没结束的任务（{head['id'][:8]}，"
                    f"第 {head.get('round') or 1} 轮 · {head.get('state')}），"
                    "先去任务页继续或停止它，再开始这条卡"
                ) from error
            raise ValueError("此工作流仍有任务，请先完成或停止该任务") from error
        if item_id:
            self.save_item(workflow, dict(item, task_id=task_id, status="running"),
                           event="item_started")
        return dict(task, revision=0)

    def _change(self, task, kind, details, *, bind_session=False, enable_auto=False, **changes):
        if enable_auto:
            config = task["config"]
            changes.update(config=dict(config, chatgpt_auto=True, chatgpt_after_cli=bool(config.get("cli"))),
                           cli_disabled=False)
        if kind in STEP_KINDS and "round_at" not in changes:
            # 单轮时限只该约束“当前这一步”，不能把上一步的等待时间算进来。
            changes["round_at"] = time.time()
        unknown = set(changes) - TASK_FIELDS
        if unknown:
            raise ValueError(f"任务字段没登记：{'、'.join(sorted(unknown))}")
        if "state" in changes and not transition_ok(task["state"], changes["state"]):
            raise ValueError(f"状态不能从 {task['state']} 直接到 {changes['state']}")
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

    @staticmethod
    def merge_partial(partial, raw):
        """把续写回复拼回上一条被截断的正文。"""
        joined = (partial or "").strip()
        body = (raw or "").strip()
        if not joined:
            return body
        head = body.find("[/RELAY_CONTROL]")
        if head >= 0:
            body = body[head + len("[/RELAY_CONTROL]"):].strip()
        if body.startswith("[RELAY_PROMPT]"):
            body = body[len("[RELAY_PROMPT]"):].lstrip()
        return f"{joined}\n{body}"

    def normalize_reply(self, task, raw):
        """回复只有一个入口：先把续写拼回半截正文，再统一去空白。后面所有判断都用这个返回值。"""
        text = (raw or "").strip()
        if task.get("partial"):
            text = self.merge_partial(task["partial"], text)
        return text

    def repairs(self, task):
        """把“以前只能开后台脚本收拾”的动作列成按钮，界面自己就能修。

        只列当前真能做的：按钮点下去一定有事发生，不做装饰。
        """
        out = []
        if not task:
            return out
        state, draft = task["state"], task.get("draft") or {}
        try:
            item = self.item_for_task(task["id"], task.get("item_id"))
        except (ValueError, KeyError):
            item = None
        if item and item.get("blocked"):
            out.append({"key": "unblock", "label": "解除卡片阻塞",
                        "hint": (item.get("blocked_reason") or "卡片挂着阻塞标记")[:80]})
        if item and state == "accepted" and self._item_status(item, task) != "done":
            out.append({"key": "sync_card", "label": "把卡片推成已完成",
                        "hint": "任务已经验收，卡片还停在前面的列"})
        if state == "stopped" and "判 STOP" in str(task.get("reason") or ""):
            # STOP 之后流程不代判：把这一轮的证据原样送回去，让 planner 自己给方向。
            out.append({"key": "ask_planner", "label": f"把裁决交回 {planner_name(task.get('config'))}",
                        "hint": "返工 / 降标 / 拆卡 由它说，流程只负责送"})
        work = self.last_work(task)
        # CLI 卡在“待核对”正是最需要这个按钮的时候：产物已经在 output 里，先按交付结账。
        if work and state not in TERMINAL | {"web_running"}:
            files, _, _ = self.round_delivery(task, work.get("id"))
            if files and draft.get("target") != "planner":
                out.append({"key": "to_review", "label": "用本轮产物转审阅",
                            "hint": f"本轮 output 里有 {len(files)} 个交付件，可以直接发给 {planner_name(task.get('config'))} 验收"})
            if state in {"paused", "failed", "draft"} and not (draft.get("text") or "").strip():
                out.append({"key": "restore_work", "label": "把原工单放回草稿",
                            "hint": "草稿是空的，重发不用重新写一遍"})
        return out

    def apply_repair(self, task, key):
        if not task:
            raise ValueError("当前没有正在进行的任务")
        if key == "unblock":
            item = self.item_for_task(task["id"], task.get("item_id"))
            if not item:
                raise ValueError("这个任务没有挂卡片")
            self.unblock_item(item["id"])
            return self.get_task(task["id"])
        if key == "ask_planner":
            return self.reopen_after_stop(self.get_task(task["id"]))
        if key == "sync_card":
            item = self.item_for_task(task["id"], task.get("item_id"))
            if not item:
                raise ValueError("这个任务没有挂卡片")
            self.close_item(item["id"], note="人工验收通过（看板补推）")
            return self.get_task(task["id"])
        if key == "to_review":
            work = self.last_work(task)
            files, warnings, body = self.round_delivery(task, (work or {}).get("id"))
            if not files:
                raise ValueError("本轮 output 里没有交付件，没东西可审")
            review = draft("planner", "review",
                           body or f"本轮执行端交付了 {len(files)} 个文件（见附件），请按验收标准判断。")
            review["files"] = files
            if warnings:
                review["warnings"] = warnings
            return self._change(task, "repair_review", {"key": key, "files": [f["name"] for f in files]},
                                state="draft", draft=review,
                                reason=f"人工把本轮产物转成审阅（{len(files)} 件）")
        if key == "restore_work":
            work = self.last_work(task)
            if not work:
                raise ValueError("找不到上一份工单，没法恢复")
            return self._change(task, "repair_restore", {"key": key}, state="draft",
                                draft=draft("executor", "work", work["text"], bool(work.get("approval"))),
                                resume="", reason="人工把原工单放回草稿")
        raise ValueError(f"没有这个兜底操作：{key}")

    def last_work(self, task):
        """本轮发给执行端的那份工单原文：重发要靠它，别再让模型重写一遍。

        执行端被半路掐掉时，工单只有 cli_started（永远走不到 sent），
        只认 sent 会让“重跑本轮”在最需要它的场景里变成空按钮。
        """
        for event in reversed(self.events(task["id"])):
            data = event.get("data") or {}
            if (event.get("kind") in {"sent", "cli_started", "handoff"}
                    and data.get("target") == "executor" and (data.get("text") or "").strip()):
                return data
        return None

    def last_report(self, task):
        """执行端最后一轮交回的原文：STOP 之后要原样交回 planner，不能再让谁替它重写一份。"""
        for event in reversed(self.events(task["id"])):
            data = event.get("data") or {}
            if (event.get("kind") == "captured" and data.get("source") == "executor"
                    and (data.get("raw") or "").strip()):
                return data["raw"]
        return ""

    def round_delivery(self, task, draft_id=None):
        """这一轮（按草稿 id）到底有没有落地产物，顺便把正文报告读出来。"""
        try:
            project = Path(task["config"]["cli"]["project"])
        except (KeyError, TypeError):
            return [], [], ""
        name = draft_id or (task.get("draft") or {}).get("id")
        if not name:
            return [], [], ""
        output = project / ".ai-relay" / name / "output"
        if not output.is_dir():
            return [], [], ""
        files, warnings = self.cli_files(output)
        report = next((f for f in files if f["name"].lower().endswith(".md")), None)
        body = ""
        if report:
            try:
                body = Path(project / ".ai-relay" / name / "output" / report["name"]).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                body = ""
        return files, warnings, body.strip()

    def executor_aborted(self, task, reason, meta=None):
        """执行端被打断（额度用尽、进程被杀、回了句看不懂的东西）。

        这一轮没有交付，所以既不推进轮次，也不生成审阅草稿：把原班工单放回草稿，
        落到“暂停·可重发”，等人处理完额度再一键发出去。
        """
        work = self.last_work(task)
        files, warnings, body = self.round_delivery(task, (work or {}).get("id"))
        stale = ""
        if files:
            # 活儿其实干完了，只是最后那句话被额度提示顶掉：别让人重跑一遍，
            # 把本轮产物直接转成审阅——报告正文当正文，产物当附件。
            report = next((f["name"] for f in files if f["name"].lower().endswith(".md")), "")
            text = body or f"本轮执行端已交付 {len(files)} 个文件（见附件），但最后一条消息是中断提示：{reason}"
            review = draft("planner", "review", text)
            review["files"] = files
            if warnings:
                review["warnings"] = warnings
            # 交付目录里的东西可能是上一轮留下的：报告一字不差、附件哈希全同，
            # 那就是“这轮什么都没产出”。当成新交付发出去只会撞重复守卫，把整条链停死。
            fingerprint = send_fingerprint(review)
            if not self.sent_before(task, fingerprint):
                return self._change(task, "executor_delivery", dict(meta or {}, reason=reason, report=report),
                                    state="draft", draft=review,
                                    reason=f"执行端最后一句是中断提示（{reason}），但本轮已产出 {len(files)} 个交付件，按交付转审阅")
            stale = (f"这一轮的交付件与上一轮完全相同（同一份报告、同一批附件），"
                     f"共 {len(files)} 件，不算新产出。")
        previous = self.last_work(task)
        note = f"{reason}。{stale}本轮不算完成，也没有发给 {planner_name(task.get('config'))} 验收" \
            if stale else f"{reason}。本轮不算完成，也没有发给 {planner_name(task.get('config'))} 验收"
        changes = {"reason": note, "resume": "draft"}
        if previous:
            changes["draft"] = draft("executor", "work", previous["text"], bool(previous.get("approval")))
            changes["draft"]["files"] = list(previous.get("files") or [])
        return self._change(task, "executor_aborted", dict(meta or {}, reason=reason), state="paused", **changes)

    def sent_before(self, task, fingerprint):
        """这条内容之前是不是已经确认发出去过。"""
        return any(event["data"].get("fingerprint") == fingerprint
                   for event in self.events(task["id"]) if event["kind"] == "sent")

    def rerun_round(self, task):
        """把本轮工单原样再发给执行端。

        执行端空转、被杀、或交回的产物跟上一轮一模一样时，唯一能往前走的动作就是重跑：
        换一个新草稿 id，交付目录跟着换新，上一轮留下的旧文件不会再被当成本轮产物。
        """
        if task["state"] in TERMINAL:
            raise ValueError("任务已经结束，要改就重新开始一个任务")
        if task["state"] in {"cli_running", "web_running", "pending", "cli_unknown"}:
            raise ValueError("这一步正在跑，先停下再重跑")
        if not task["config"].get("cli"):
            raise ValueError(f"此工作流没有配置{executor_name(task.get('config'))}")
        work = self.last_work(task)
        if not work:
            raise ValueError("找不到这一轮发给执行端的工单，无法重跑")
        fresh = draft("executor", "work", work["text"], bool(work.get("approval")))
        fresh["files"] = list(work.get("files") or [])
        return self._change(task, "rerun", {"message_id": work.get("id")}, state="draft",
                            draft=fresh, reason="", resume="", manual_attention=False,
                            auto_resume=0, step_manual=False, cli_disabled=False,
                            round_at=time.time(), round_extension=0)

    def capture(self, task, raw, source, *, history=None):
        if task["state"] not in WAITING or source != WAITING[task["state"]] or not raw.strip():
            raise ValueError("请核对来源会话，并粘贴该会话的完整回复")
        checked_text(raw)
        raw = self.normalize_reply(task, raw)
        meta = dict(raw=raw, sha256=digest(raw), source=source)
        received = history if history is not None else (
            task.get("cli_received") if source == "executor" else None)
        if source == "executor":
            received = self.round_files(task, received)
        if received:
            meta.update(files=received["files"], warnings=received["warnings"])
            if received.get("message_id"):
                meta["message_id"] = received["message_id"]
        config, number = task["config"], task["round"]
        if source == "planner" and task["state"] == "planning":
            if "[RELAY_PROMPT]" in raw and "[/RELAY_PROMPT]" not in raw:
                turns = task.get("partial_turns", 0) + 1
                if turns <= CONTINUE_LIMIT:
                    note = (
                        f"你上一条回复在 {len(raw)} 字处被截断，末尾的 [/RELAY_PROMPT] 还没出现。"
                        "请从断点接着写剩余正文，只输出剩下的部分，不要再写控制块，也不要重复已经写过的内容，"
                        "最后单独一行写 [/RELAY_PROMPT]。"
                    )
                    return self._change(task, "plan_truncated", dict(meta, chars=len(raw), turn=turns),
                                        state="draft", draft=draft("planner", "goal", note),
                                        partial=raw, partial_turns=turns, reason="")
                return self._hold(task, f"方案连续被截断，请让 {planner_name(task.get('config'))} 重给一份更短的方案", **meta)
            if task.get("partial"):
                task = dict(task, partial="", partial_turns=0)
        if source == "executor":
            # 额度用尽、进程被杀这类“停下来”不是交付：绝不能当成本轮完成去请 ChatGPT 验收。
            problem = aborted_reason(raw)
            if problem:
                return self.executor_aborted(task, f"{executor_name(task.get('config'))} 这轮没交结果：{problem}", meta)
        if task["mode"] == "guided":
            try:
                action, content, approval = protocol.parse(raw, source, config["id"], task["id"], number, task["state"])
            except protocol.ProtocolError as error:
                if source == "executor":
                    # 执行端没按协议交付，是它自己的事；回问 ChatGPT 只会让它替豆包编一份结果。
                    return self.executor_aborted(task, f"{executor_name(task.get('config'))} 的回复不是可验收的结果（{error}）", meta)
                # 回复不合格式不是用户的活：让规划方照模板重发一次，次数用完才叫人。
                if self.retry_budget(task):
                    attempt = int(task.get("auto_retry") or 0) + 1
                    note = protocol.repair_prompt(config["id"], task["id"], number, str(error),
                                                  task["state"], attempt)
                    repair = draft("planner", "repair", note)
                    repair["stage"] = (task["state"] if task["state"] in {"planning", "reviewing"}
                                       else "reviewing")
                    return self._change(self.spend_retry(task, "回复不合协议，自动回问"),
                                        "repair", {"reason": str(error), "raw": raw[:4000]}, state="draft",
                                        draft=repair, reason="")
                return self._hold(task, str(error), **meta)
        else:
            action, content, approval = ("REWORK" if task["state"] == "reviewing" else "EXECUTE"), raw, False
            # 手动模式也要认协议块：ChatGPT 明确写了 ACTION=ACCEPT 却被当成返工指令，
            # 就是把“已经验收”又派回去重做一遍。只有完全没带标签时才按自由文本处理。
            if "[RELAY_CONTROL]" in raw or "[RELAY_RESULT]" in raw:
                try:
                    action, content, approval = protocol.parse(raw, source, config["id"], task["id"],
                                                               number, task["state"])
                except protocol.ProtocolError:
                    pass
        self._mirror_item_action(task, action, source, content, meta)

        if source == "executor":
            if action == "FAILED" and task["last_failure"]:
                return self._hold(task, "连续两轮执行失败", **meta)
            # 执行方说“受阻 / 要授权”时，先交给规划方自己消化：收窄范围、换实现路径、拆小步都行；
            # 只有确实必须用户改验收标准或放行文件/批准危险操作，才由它 PAUSE 叫人。
            blocked = task["mode"] == "guided" and (action == "BLOCKED" or approval)
            outgoing = (protocol.review_prompt(config["id"], task["id"], number, raw, config["rounds"],
                                               blocked=blocked) if task["mode"] == "guided" else raw)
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
            return self._hold(task, f"{planner_name(task.get('config'))} 请求用户决策", **meta)
        if action in {"ACCEPT", "STOP"}:
            if action == "STOP":
                return self._change(task, "stop", meta, state="stopped",
                                    reason=f"{planner_name(task.get('config'))} 判 STOP（未通过）")
            return self._change(task, "accepted", meta, state="accepted")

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
            raise ValueError("此草稿无法交给本地 CLI")
        if web and (save["target"] != "planner" or not (force or task["config"].get("chatgpt_auto", True))):
            raise ValueError(f"此草稿无法交给 {planner_name(task.get('config'))} 自动发送")
        for item in save["files"]:
            self.check_file(item)
        fingerprint = send_fingerprint(save)
        # 只有发到会话里的消息才需要防重（同一份报告刷两条）。给执行端重发同一张工单是正常重跑，
        # 拦住它等于把“重跑本轮”这条路堵死。
        if not force and save.get("target") == "planner" and self.sent_before(task, fingerprint):
            return self._hold(
                task,
                "这条内容和附件之前已经发过，不会再发第二遍（否则会话里就是两条一模一样的消息）。"
                "如果这一轮执行端没有产出新东西，点「重跑本轮」让它重做一遍",
                duplicate=True)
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
                raise ValueError(f"另有 {planner_name(task.get('config'))} 网页发送任务正在执行或待核对") from error
            raise ValueError(f"有另一条{executor_name(task.get('config'))}任务正在执行或待核对") from error

    def fill_ready(self, task):
        if task["state"] not in {"draft", "pending"}:
            raise ValueError(f"暂无可填入 {planner_name(task.get('config'))} 的草稿")
        save = task["draft"]
        if save["target"] != "planner":
            raise ValueError(f"此草稿的目标不是 {planner_name(task.get('config'))}")
        if not (save["text"].strip() or save["files"]):
            raise ValueError("草稿还没有正文或附件")
        for item in save["files"]:
            self.check_file(item)
        prepared = dict(save, web_mode="fill", web_from=task["state"], web_attempt=uid())
        try:
            return self._change(task, "web_fill_started", prepared, state="web_running",
                                draft=prepared, reason="")
        except sqlite3.IntegrityError as error:
            raise ValueError(f"另有 {planner_name(task.get('config'))} 网页任务正在执行或待核对") from error

    def web_logs(self, task):
        return self.directory / "web-runs" / task["draft"]["web_attempt"]

    def defer_web(self, task, reason):
        return self._change(task, "web_problem", {"reason": reason}, reason=reason)

    def web_result(self, task, status, reason=""):
        if task["state"] != "web_running":
            raise ValueError(f"当前没有正在处理的 {planner_name(task.get('config'))} 网页草稿")
        sent = task["draft"]
        if status == "sent":
            # 修补草稿要回到“原本在等谁”的阶段（首次规划 or 审阅），别一律当审阅。
            target = sent.get("stage") or after_send(sent["kind"])
            return self._change(task, "sent", dict(sent, channel="web"),
                                state=target, draft=None, reason="")
        if status == "filled" and sent.get("web_mode") == "fill":
            return self._change(task, "web_filled", {"message_id": sent["id"]}, state="pending",
                                reason=f"正文和附件已填入 {planner_name(task.get('config'))} 网页，请在网页确认发送")
        if status not in {"clean", "uncertain"}:
            raise ValueError("未知的网页发送结果")
        if sent.get("web_mode") == "fill":
            return self._change(task, "web_problem", {"message_id": sent["id"], "reason": reason},
                                state=sent.get("web_from") or "draft", reason=reason)
        # 结果不明有两种：还没点发送就失败了（找选择器、等输入框、窗口没开），这类重发是安全的，
        # 退回 draft 让自动流程重试；真发出去但回执没拿到，才留 pending 等人核对，别盲目重发成两条。
        retryable = status == "clean" or presend_failure(reason)
        return self._change(task, "web_problem", {"message_id": sent["id"], "reason": reason},
                            state="draft" if retryable else "pending", reason=reason)

    def cli_logs(self, task):
        return self.directory / "cli-runs" / task["draft"]["id"]

    def run_id(self, task):
        """任务这一轮的执行号（= 执行端草稿号），补收后 draft 会清空，只能从事件里翻。

        只认执行端的投递：审阅草稿也有 id，拿错了会打开规划端的目录。
        """
        rows = self.db.execute(
            "SELECT kind, data FROM events WHERE task=? AND kind IN ('cli_started', 'sent', 'web_started') "
            "ORDER BY seq DESC", (task["id"],)).fetchall()
        for row in rows:
            try:
                data = json.loads(row["data"] or "{}")
            except ValueError:
                continue
            if row["kind"] == "web_started" and data.get("target") != "executor":
                continue
            if row["kind"] == "sent" and data.get("target") != "executor":
                continue
            if data.get("id"):
                return str(data["id"])
        return str((task.get("draft") or {}).get("id") or "")

    def read_doubao_history(self, config):
        binding = config["cli"]
        project = Path(binding["project"])
        # 方法名沿用历史：执行端换 OpenCode 后仍走这里读回会话最后一条答复。
        vendor = str(binding.get("type") or "doubao").strip()
        reader = {"doubao": doubao_cli, "opencode": opencode_cli,
                  "antigravity": antigravity_cli}.get(vendor)
        if reader is None:
            raise ValueError(f"执行端 {vendor} 还没有接入补收")
        raw = checked_text(reader.read_latest(str(project), binding["session"]))
        roots = [project, *(Path(root).resolve() for root in config["roots"])]
        files, warnings = [], []
        known = set()
        deadline = time.monotonic() + 45
        references = [*doubao_cli.windows_image_paths(raw)]
        if vendor == "doubao":
            references = [*doubao_cli.image_references(raw), *references]
        with tempfile.TemporaryDirectory(dir=self.directory) as scratch:
            folder = Path(scratch)
            for number, source in enumerate(dict.fromkeys(references), 1):
                if len(files) == MAX_CLI_FILES or number > 2 * MAX_CLI_FILES or time.monotonic() >= deadline:
                    warnings.append(f"执行端回复图片超过 {MAX_CLI_FILES} 个，剩余图片需手动补加。")
                    break
                name = f"图片 {number}"
                try:
                    if re.match(r"https?://", source, re.I):
                        path = doubao_cli.download_image(source, folder, number)
                        item = self.cache_file(path, [folder])
                        item["original"] = f"{executor_name(config)}回复中的图片"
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
                    warnings.append(f"{name} · 无法读取原图，请在{executor_name(config)}中另存后补加。")
                except ValueError as error:
                    warnings.append(f"{name} · {error}")
        return raw, {"files": files, "warnings": warnings}

    def defer_history(self, task, reason):
        return self._change(task, "history_problem", {"reason": reason}, reason=reason)

    def planner_history_problem(self, task, reason):
        return self._change(task, "planner_history_problem", {"reason": reason},
                            reason=f"读取 {planner_name(task.get('config'))} 最新回复失败：{reason}")

    def cli_bind(self, task, session):
        """启动即绑定：进程一起来就记下本轮会话 ID，别等结尾回执。

        回执是可以丢的（JSON 模式整轮不吐字，进程崩了就没），会话 ID 不绑，
        这个任务就永远补收不了，只会被人再点一次、再开一个新会话。
        """
        if not valid_session(session):
            raise ValueError("会话 ID 无效")
        binding = task["config"]["cli"]
        if binding.get("session"):
            if binding["session"] == session:
                return task
            raise ValueError("任务里已经绑了另一个会话，请先核对")
        config = dict(task["config"], cli=dict(binding, session=session))
        return self._change(task, "cli_bound", {"session": session}, bind_session=True, config=config)

    def cli_result(self, task, session, raw, files, warnings):
        if task["state"] not in {"cli_running", "cli_unknown"}:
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
        delay = quota_delay(reason)
        if delay is not None:
            # 额度打完了：这不是“进程丢了”，重跑一百次也只会在同一面墙上撞。
            # 挂成暂停，记下恢复时刻，到点自己接着跑。
            minutes = max(1, round(delay / 60))
            note = f"{executor_name(task.get('config'))} 额度已用尽，约 {minutes} 分钟后自动继续：{reason}"
            return self._change(task, "quota_wait",
                                {"reason": reason, "message_id": task["draft"]["id"], "delay": delay},
                                state="paused", resume="draft", reason=note,
                                quota_until=time.time() + delay)
        return self._change(task, "cli_problem", {"reason": reason, "message_id": task["draft"]["id"]},
                            state="cli_unknown", reason=reason)

    def retry_now(self, task):
        """人点了“重试自动/只这一步”：待核对和等额度的都算可重跑，别只回一句“不需要人工”。

        复用本轮工单内容，但换一个新草稿 id，交付目录也跟着换新，旧产物不会被当成本轮结果。
        """
        state = task["state"]
        if state in TERMINAL:
            raise ValueError("任务已经结束，要改就重新开始一个任务")
        if state in {"cli_running", "web_running", "pending"}:
            raise ValueError("这一步正在跑，先停下再重跑")
        if not task["config"].get("cli"):
            raise ValueError(f"此工作流没有配置{executor_name(task.get('config'))}")
        work = self.last_work(task)
        if not work:
            raise ValueError("找不到这一轮发给执行端的工单，无法重跑")
        fresh = draft("executor", "work", work["text"], bool(work.get("approval")))
        fresh["files"] = list(work.get("files") or [])
        return self._change(task, "rerun", {"message_id": work.get("id"), "state": state},
                            state="draft", draft=fresh, reason="", resume="",
                            manual_attention=False, auto_resume=0, auto_retry=0, step_manual=False,
                            cli_disabled=False, round_at=time.time(), round_extension=0,
                            quota_until=0)

    def cli_resume(self, task, note=""):
        """补充信息后，把待核对/运行中的任务拉回 cli_running，等新进程的回执。"""
        if task["state"] not in {"cli_running", "cli_unknown"}:
            raise ValueError(f"当前没有可续跑的{executor_name(task.get('config'))}轮次")
        return self._change(task, "cli_resumed", {"note": note}, state="cli_running",
                            reason="", manual_attention=False)

    def cli_takeover(self, task):
        if task["state"] not in {"cli_running", "cli_unknown"}:
            raise ValueError("此任务无需接管")
        return self._change(task, "cli_takeover", {"message_id": task["draft"]["id"]}, draft=None,
                            state="executing", reason="", cli_disabled=True)

    def enable_cli(self, task):
        if task["state"] != "draft" or task["draft"]["target"] != "executor":
            raise ValueError(f"只有发给{executor_name(task.get('config'))}的待确认草稿才能恢复自动发送")
        if not task["config"].get("cli"):
            raise ValueError(f"此工作流没有配置{executor_name(task.get('config'))}")
        return self._change(task, "cli_enabled", {}, cli_disabled=False)

    def set_run_mode(self, task, workflow, mode):
        if mode not in {"auto", "manual"}:
            raise ValueError("运行模式只能是自动或手动")
        config = {key: value for key, value in workflow.items() if key not in {"id", "name"}}
        config.update(run_mode=mode, chatgpt_auto=(mode == "auto"))
        with self.db:
            self.db.execute("UPDATE workflows SET data=? WHERE id=?",
                            (json.dumps(config, ensure_ascii=False), workflow["id"]))
        if task and task.get("active", True):
            return self._change(task, "run_mode", {"mode": mode},
                                config=dict(task["config"], run_mode=mode,
                                            chatgpt_auto=(mode == "auto")),
                                reason="")
        return config

    def attention(self, task, reason):
        if task.get("manual_attention"):
            return task
        return self._change(task, "attention", {"reason": reason},
                            reason=reason, manual_attention=True)

    def clear_attention(self, task, *, mode=None, step_manual=None):
        changes = dict(reason="", manual_attention=False)
        if mode is not None:
            changes["config"] = dict(task["config"], run_mode=mode,
                                     chatgpt_auto=(mode == "auto"))
        if step_manual is not None:
            changes["step_manual"] = step_manual
        return self._change(task, "attention_clear", {}, **changes)

    def retry_budget(self, task, limit=2):
        """自动救场的次数：机器自己能修的先修，修几次还不行才叫人，且绝不无限重试。"""
        return int(task.get("auto_retry") or 0) < limit

    def spend_retry(self, task, reason):
        used = int(task.get("auto_retry") or 0) + 1
        return self._change(task, "auto_retry", {"reason": reason, "used": used}, auto_retry=used)

    def latest_output(self, config, since=None):
        """项目里最近写过文件的交付目录：CLI 换过 draft id 也能找回本轮产物。"""
        project = ((config or {}).get("cli") or {}).get("project")
        if not project:
            return None
        root = Path(project) / ".ai-relay"
        if not root.is_dir():
            return None
        newest, folder = 0.0, None
        for candidate in root.glob("*/output"):
            if not candidate.is_dir():
                continue
            try:
                stamp = max((path.stat().st_mtime for path in candidate.rglob("*") if path.is_file()),
                            default=0.0)
            except OSError:
                continue
            if since and stamp < float(since):
                continue
            if stamp > newest:
                newest, folder = stamp, candidate
        return folder

    def round_files(self, task, received):
        """审阅草稿必须带实物附件：写在正文里的本地路径 ChatGPT 读不到。"""
        received = dict(received or {"files": [], "warnings": []})
        files = list(received.get("files") or [])
        warnings = list(received.get("warnings") or [])
        known = {item["sha256"] for item in files}
        folder = None
        if not files:
            draft_id = (task.get("draft") or {}).get("id") or ""
            project = ((task.get("config") or {}).get("cli") or {}).get("project")
            if draft_id and project:
                own = Path(project) / ".ai-relay" / draft_id / "output"
                if own.is_dir():
                    folder = own
            if folder is None:
                folder = self.latest_output(task.get("config"), task.get("round_at"))
            if folder is None:
                folder = self.latest_output(task.get("config"))
                if folder is not None:
                    warnings.append("附件取自最近一次交付目录，发送前请核对是否本轮产物。")
        if folder is not None:
            extra, notes = self.cli_files(folder)
            for item in extra:
                if item["sha256"] not in known:
                    files.append(item)
                    known.add(item["sha256"])
            warnings.extend(note for note in notes if note not in warnings)
        received["files"] = files
        received["warnings"] = warnings
        return received

    def cli_files(self, output):
        root = Path(output)
        if root.resolve() != root or not root.is_dir():
            return [], ["执行端交付目录不可用，请核对项目中的产物。"]
        files, warnings = [], []
        known = set()
        for path in sorted(root.rglob("*")):
            if not path.is_file():
                continue
            if len(files) == MAX_CLI_FILES:
                warnings.append(f"执行端交付超过 {MAX_CLI_FILES} 件附件，剩余文件未自动带入；请让执行端合并后再交付。")
                break
            try:
                if path.suffix.lower() in VIDEO_SUFFIXES:
                    # 规划端读不了 GIF（只出一帧），但短视频能直接播；只按体积设闸。
                    if path.stat().st_size > VIDEO_MAX:
                        warnings.append(f"{path.name} · 视频超过 20 MB，规划端传不上去；请压到 10 MB 以内或改交关键帧拼图")
                        continue
                    item = self.cache_file(path, [root])
                    if item["sha256"] not in known:
                        known.add(item["sha256"])
                        files.append(item)
                    warnings.append(f"{path.name} · 短视频随附件一起发；超过 10 MB 容易传失败")
                    continue
                item = self.cache_file(path, [root])
                if item["sha256"] not in known:
                    known.add(item["sha256"])
                    files.append(item)
                    if path.suffix.lower() == ".gif":
                        extra = None
                        try:
                            extra = self.gif_timeline(path)
                        except (OSError, ValueError) as error:
                            warnings.append(f"{path.name} · 时序图没生成出来：{error}")
                        if extra is not None and len(files) < MAX_CLI_FILES:
                            files.append(extra)
                            warnings.append(f"{path.name} · 规划端只读得到 GIF 的第一帧，已自动补一张 6 格时序图一起发")
                        elif extra is None:
                            warnings.append(f"{path.name} · 规划端只读得到 GIF 的第一帧，建议让执行端再交付一张 6 格时序图")
            except (OSError, ValueError) as error:
                warnings.append(f"{path.name} · {error}")
        images = [item for item in files if Path(item["name"]).suffix.lower() in doubao_cli.IMAGE_SUFFIXES]
        if len(images) > 1:
            warnings.append(f"本轮交付了 {len(images)} 张图片，未拼接；请让执行端合并成一张拼图后再交付。")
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
            result = self._change(task, "unsent", {"message_id": current["id"]}, state="draft", reason="",
                                  manual_attention=False, step_manual=False)
            self.rebind_item(result)
            return result
        if any(event["data"].get("id") == current["id"] for event in self.events(task["id"]) if event["kind"] == "sent"):
            raise ValueError("已登记该消息的发送结果")
        if enable_auto:
            current = dict(current, auto_enabled=True)
        return self._change(task, "sent", current, state=current.get("stage") or after_send(current["kind"]),
                            draft=None, reason="", manual_attention=False, step_manual=False,
                            enable_auto=enable_auto)

    def record_partial(self, task):
        if task["state"] != "pending":
            raise ValueError("当前没有待核对的发送记录")
        return self._change(task, "partial", task["draft"], state="stopped",
                            manual_attention=False, step_manual=False)

    def reopen(self, task, raw):
        """任务已结束后，把拿到手的这一轮执行报告重新交回审阅。"""
        if task["state"] not in TERMINAL:
            raise ValueError("任务还没结束，直接核对回复即可")
        if not raw.strip():
            raise ValueError(f"请先粘贴{executor_name(task.get('config'))}这一轮的完整回复")
        base = dict(task, state="executing", draft=draft("executor", "work", "", False),
                    cli_received=None)
        try:
            opened = self._change(base, "reopened", {"from": task["state"]}, state="executing",
                                  draft=base["draft"], cli_received=None, reason="", resume="",
                                  manual_attention=False, step_manual=False, cli_disabled=False)
        except sqlite3.IntegrityError as error:
            raise ValueError("此工作流还有未结束的任务，请先处理它") from error
        return self.capture(opened, raw, "executor")

    def reopen_after_stop(self, task):
        """STOP 是内容结论，流程不代判：把这一轮证据原样交回 planner，让它自己给下一步方向。

        只做三件机械的事：多给一轮预算（否则它想 REWORK 也被轮次上限挡死）、
        把执行端报告原封不动再送一遍、在草稿头写清“该你定”。判什么由它判。
        """
        if task["state"] != "stopped":
            raise ValueError("只有已判 STOP 的任务需要把裁决权交回 planner")
        opened = int(task.get("stop_reopens") or 0)
        if opened >= STOP_REOPEN_LIMIT:
            raise ValueError(f"已经自动请 planner 裁决过 {opened} 次，交给人工")
        report = self.last_report(task)
        if not report.strip():
            raise ValueError("这一轮没有可交回的执行报告")
        config = dict(task["config"])
        config["rounds"] = max(int(config["rounds"]), int(task["round"]) + 1)
        reopened = self.reopen(dict(task, config=config, stop_reopens=opened + 1), report)
        note = ("上一轮你判了 STOP。方向与裁决都在你这边，流程只负责执行：\n"
                "- 还愿意按现行口径再试：ACTION=REWORK，并在正文写清这一轮改哪些、验收怎么算；\n"
                "- 只认已经达成的部分：ACTION=ACCEPT；\n"
                "- 认为目标本身要拆小或降标：ACTION=EXECUTE，给一张更小的、能独立验收的卡。\n"
                "不要等人来替你决定，也不要重复上一轮的验收口径。\n\n---\n\n")
        current = reopened.get("draft") or {}
        if current.get("target") == "planner":
            reopened = self.save_draft(reopened, note + (current.get("text") or ""),
                                       list(current.get("files") or []))
        return reopened

    def control(self, task, action):
        state = task["state"]
        if state in TERMINAL:
            raise ValueError("此任务已结束")
        if action == "stopped":
            # 停止是兜底动作：排队中、跑 CLI、等网页回复的任务都允许直接收口并放开卡片，
            # 否则一条停不掉的任务会把整个工作流占死，后面的卡永远等不到“开始”。
            result = self._change(task, "stopped", {}, state="stopped", reason="")
            item = self.item_for_task(task["id"])
            if item:
                try:
                    self.save_item(item["workflow"],
                                   dict(item, task_id="", status="ready"),
                                   event="item_released")
                except ValueError:
                    pass
            return result
        if state == "pending":
            raise ValueError("请先核对远端消息是否已经发出")
        if state == "cli_running":
            raise ValueError("请先结束或接管正在运行的 CLI 任务")
        if state == "web_running":
            raise ValueError(f"请先结束或核对当前的 {planner_name(task.get('config'))} 网页发送")
        if state == "cli_unknown":
            raise ValueError(f"请核对{executor_name(task.get('config'))}的实际状态后再接管")
        if action == "accepted":
            result = self._change(task, "accepted", {}, state="accepted")
            try:
                item = self.item_for_task(task["id"], task.get("item_id"))
                # 只关这条任务自己跑过的那张卡：卡被人工退回待执行后 task_id 会清空，
                # 拿 item_id 兜底时可能正好落在下一张还没跑过的卡上，一验收就把人家关成 done。
                owns = item and (item.get("task_id") == task["id"]
                                 or (item.get("task_id") is None
                                     and item.get("status") in {"running", "review"}))
                if owns and item["status"] != "done":
                    self.close_item(item["id"], note="人工验收通过")
            except ValueError:
                pass
            return result
        if action == "pause" and state != "paused":
            return self._hold(task, "用户已暂停")
        if action == "rerun":
            return self.rerun_round(task)
        if action in {"resume", "manual"} and state == "paused":
            if self.timeout(task, include_paused=True):
                # “继续”不该被一句“请先延长时限”挡在门外：这一轮没跑完不是失败，
                # 流程先自己续 30 分钟再接着跑，人只点一次。
                task = self.renew(task, 30)
            mode = "manual" if action == "manual" else task["mode"]
            result = self._change(task, "resumed", {"mode": mode}, state=task["resume"],
                                  reason="", resume="", mode=mode, last_failure=False)
            try:
                item = self.item_for_task(task["id"], task.get("item_id"))
                if item and item.get("blocked"):
                    self.unblock_item(item["id"], actor="human")
            except ValueError:
                pass
            return result
        if action == "skip" and state == "executing":
            config = task["config"]
            body = f"第 {task['round']} 轮由用户跳过，请据此决定是否安排下一轮。"
            outgoing = protocol.review_prompt(config["id"], task["id"], task["round"], body, config["rounds"])
            return self._change(task, "skipped", {}, state="draft", draft=draft("planner", "review", outgoing))
        raise ValueError("当前状态不支持此操作")

    def intervene(self, task, note):
        """用户随时插一句话：写成给规划方的介入指令，回到草稿，由他决定返工还是停。"""
        note = str(note or "").strip()
        if not note:
            raise ValueError("先说一句你想怎么改")
        if len(note) > MAX_TEXT:
            raise ValueError("介入说明太长，分几次说")
        if task["state"] in TERMINAL:
            raise ValueError("任务已经结束，要改就重新开始一个任务")
        if task["state"] in {"cli_running", "web_running"}:
            raise ValueError("这一步正在跑，等它结束或先停下再介入")
        history = list(task.get("notes") or [])
        history.append({"at": time.time(), "round": task.get("round") or 1, "text": note})
        outgoing = protocol.intervention_prompt(task["config"]["id"], task["id"],
                                                task.get("round") or 1, note)
        return self._change(task, "intervened", {"note": note[:160]}, state="draft",
                            draft=draft("planner", "intervene", outgoing),
                            notes=history[-20:], manual_attention=False, step_manual=False,
                            reason="", resume="", auto_resume=0,
                            # 这是一份新草稿，时钟必须从此刻重新开始：
                            # 沿用上一轮的时间戳会让它刚生成就被判“时限已过”，白白卡一轮。
                            round_at=time.time())

    def timeout(self, task, include_paused=False):
        """时限只回答一个问题：现在超时了没有。续命统一走 renew()。"""
        ignored = TERMINAL | {"pending", "cli_unknown"}
        if not include_paused:
            ignored.add("paused")
        if task["state"] in ignored:
            return ""
        total = task.get("total_extension") or 0
        single = task.get("round_extension") or 0
        if time.time() >= max(task["started"] + 60 * task["config"]["total_minutes"], total):
            return "达到任务总时限"
        if time.time() >= max(task["round_at"] + 60 * task["config"]["round_minutes"], single):
            return "达到单轮时限"
        return ""

    def web_overdue(self, task, limit=300):
        """这一次网页投递是不是卡太久了：按进入 web_running 的时间算，不看整轮时限。"""
        row = self.db.execute(
            "SELECT at FROM events WHERE task=? AND kind='web_started' ORDER BY seq DESC LIMIT 1",
            (task["id"],),
        ).fetchone()
        return bool(row) and time.time() - float(row["at"]) > limit

    def expire(self, task):
        if task["state"] in {"cli_running", "web_running"}:
            return task
        reason = self.timeout(task)
        return self._hold(task, reason) if reason else task

    def extend(self, task, minutes):
        """随时能加时间：正在跑的也能先加点余量，别逼人等它撞墙再来点。"""
        if task["state"] in TERMINAL:
            raise ValueError("任务已经结束，不用再延长时间")
        return self.renew(task, minutes)

    def extend_and_resume(self, task, minutes=30):
        """一键「延长并继续」：界面上只该有一次点击，不是“先延长、再继续”两步。"""
        if task["state"] != "paused":
            raise ValueError("只有暂停的任务需要“延长并继续”")
        return self.control(self.renew(task, minutes), "resume")

    def deadline(self, task):
        """界面上要看得见的两个数字：这一轮还剩几分钟、整件事还剩几分钟。"""
        if not task or task["state"] in TERMINAL:
            return {}
        now = time.time()
        total = max(task["started"] + 60 * task["config"]["total_minutes"],
                    task.get("total_extension") or 0)
        single = max(task["round_at"] + 60 * task["config"]["round_minutes"],
                     task.get("round_extension") or 0)
        return {"round_left": int((single - now) // 60), "total_left": int((total - now) // 60),
                "round_minutes": task["config"]["round_minutes"],
                "over": self.timeout(task, include_paused=True)}

    def renew(self, task, minutes=30):
        """给正在跑的那一步续命：人不用暂停—延长—恢复。总时限与单轮时限同时顺延。"""
        if not 1 <= int(minutes) <= 10080:
            raise ValueError("延长时间请填 1 到 10080 分钟")
        deadline = time.time() + 60 * int(minutes)
        return self._change(task, "renewed", {"minutes": int(minutes)},
                            round_extension=max(deadline, task.get("round_extension") or 0),
                            total_extension=max(deadline, task.get("total_extension") or 0))

    def file_path(self, item):
        return self.directory / "files" / item["sha256"] / item["name"]

    def check_file(self, item):
        path = self.file_path(item)
        if not path.is_file() or path.stat().st_size != item["size"]:
            raise ValueError(f"缓存附件缺失或已变化，请重新选择原始文件：{item['name']}")
        if file_sha256(path) != item["sha256"]:
            raise ValueError(f"缓存附件已变化，请重新选择原始文件：{item['name']}")

    def gif_timeline(self, source, count=6):
        """GIF 在 ChatGPT 那边只活一帧，所以顺手补一张按时间均匀取帧的竖排时序图。"""
        import sys
        sys.path.insert(0, str(Path(__file__).with_name("_libs")))
        from PIL import Image, ImageDraw
        with Image.open(source) as picture:
            frames = int(getattr(picture, "n_frames", 1) or 1)
            if frames < 2:
                return None
            picks = sorted({round(index * (frames - 1) / (count - 1)) for index in range(count)})
            shots = []
            for index in picks:
                picture.seek(index)
                frame = picture.convert("RGB")
                frame.thumbnail((420, 420))
                shots.append((index, frames, frame.copy()))
        width = max(shot.width for _, _, shot in shots)
        height = max(shot.height for _, _, shot in shots)
        caption = 20
        cols = 2 if len(shots) > 3 else len(shots)
        rows = (len(shots) + cols - 1) // cols
        derived = self.directory / "derived"
        derived.mkdir(exist_ok=True)
        canvas = Image.new("RGB", (width * cols, (height + caption) * rows), "white")
        drawer = ImageDraw.Draw(canvas)
        for position, (index, total, shot) in enumerate(shots):
            column, row = position % cols, position // cols
            left, top = column * width, row * (height + caption)
            canvas.paste(shot, (left + (width - shot.width) // 2, top + (height - shot.height) // 2))
            drawer.text((left + 6, top + height + 4),
                        f"frame {index + 1}/{total} · {index * 100 // max(total - 1, 1)}%",
                        fill=(90, 90, 90))
        target = derived / (Path(source).stem[:40] + "_时序.png")
        canvas.save(target, "PNG", optimize=True)
        return self.cache_file(target, [derived])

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

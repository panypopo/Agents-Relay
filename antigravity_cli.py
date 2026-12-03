"""Antigravity CLI（agy）的本地驱动。

和 doubao_cli / opencode_cli 同一套约定：暂存目录、日志锁、句柄外置、
终态只看 `stdout.jsonl` 里的 JSON 回执。厂商差异收在这个文件里。

agy 的契约（本机 v1.5.16 实测）：
    agy -p "<正文>" --output-format json --print-timeout 0s
        [--conversation <uuid>] [--model <id>] [--dangerously-skip-permissions]
stdout 只输出一行 JSON：{"conversation_id","status","response","duration_seconds",
"num_turns","usage"}；诊断信息走 stderr。会话可续；但 CLI 没有“列会话/导出会话”
子命令，只能读它自己的 SQLite 索引与单会话库补收。
"""

import json
import os
import re
import shutil
import sqlite3
import subprocess
import time
import urllib.parse
from pathlib import Path

from doubao_cli import file_sha256, valid_session

# 提示词是作为 -p 的参数走命令行的，Windows 整条命令行上限是 32767 个 UTF-16 字符，
# 这里留出程序路径、其它开关和参数的余量。早先按 12000 卡，实测立项底稿 17k 就被误杀。
MAX_INPUT_CHARS = 24_000
MAX_INPUT_BYTES = 64 * 1024
MAX_EVENT_BYTES = 32 * 1024 * 1024
MAX_BLOB_BYTES = 8 * 1024 * 1024
DELIVERY_FILES = 4
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}")


def store():
    """agy 的本地状态目录；可用 ANTIGRAVITY_CLI_HOME 覆盖，便于测试和换账户。"""
    override = os.environ.get("ANTIGRAVITY_CLI_HOME")
    if override:
        return Path(override)
    return Path.home() / ".gemini" / "antigravity-cli"


def command():
    """环境覆盖 → PATH → 官方安装器的默认位置。"""
    override = os.environ.get("ANTIGRAVITY_CLI")
    if override and Path(override).is_file():
        return [override]
    found = shutil.which("agy")
    if found and Path(found).suffix.lower() in {".exe", ".com"}:
        return [found]
    local = os.environ.get("LOCALAPPDATA")
    if local:
        candidate = Path(local) / "agy/bin/agy.exe"
        if candidate.is_file():
            return [str(candidate)]
    home = Path.home() / ".local/bin/agy"
    if home.is_file():
        return [str(home)]
    raise OSError("找不到 Antigravity CLI（agy）。请运行官方安装脚本，或用 ANTIGRAVITY_CLI 指定可执行文件路径")


def valid_model(value):
    """agy 的模型是裸 ID（如 gemini-4-hydrogen-high），不带 provider 前缀。"""
    return isinstance(value, str) and MODEL.fullmatch(value.strip()) is not None


def stage(project, run_id, items, get_path, text):
    root = Path(project).resolve(strict=True)
    if root != Path(project):
        raise ValueError("CLI 项目目录已变化，请重新选择项目")
    base = root / ".ai-relay"
    base.mkdir(exist_ok=True)
    if base.resolve() != base:
        raise ValueError("项目的 .ai-relay 目录必须位于项目内部")
    workspace = base / run_id
    # 重试会复用同一个草稿号：上一轮的暂存目录还在就先清掉，
    # 否则 mkdir 撞已存在（WinError 183），整轮连启动都到不了。
    if workspace.exists():
        shutil.rmtree(workspace, ignore_errors=True)
    workspace.mkdir()
    output = workspace / "output"
    output.mkdir()
    files = []
    for number, item in enumerate(items, 1):
        incoming = workspace / "input" / str(number)
        incoming.mkdir(parents=True)
        path = incoming / item["name"]
        shutil.copyfile(get_path(item), path)
        if file_sha256(path) != item["sha256"]:
            raise ValueError(f"暂存附件已变化：{item['name']}")
        files.append(str(path.resolve()))
    output_name = str(output.resolve())
    handoff = [
        text,
        "本轮工作目录由中转工具指定。只处理用户授权范围内的本地文件，保留工具审批。",
        f"把要随报告交给 ChatGPT 的产物保存到 `{output_name}/`，不要批量复制项目源文件。"
        f"交付附件最多 {DELIVERY_FILES} 个，超过视为不合格。"
        "多张截图、对比图或过程图必须先拼接成一张拼图/长图，只保留信息量最高的机位；"
        "禁止把同一组的多张图片分开交付。"
        "不要交付 GIF（规划端只读得到第一帧）：动态证据用 3–6 帧关键帧拼成一张图，确需连续画面时给 10 MB 以内的 mp4。"
        "多个文本、数据、日志合并成一份 Markdown 报告；不要单独交付原始日志、CSV、JSON、缩略图和重复截图，"
        "除非用户明确要求逐个文件交付。"
        "请保留原扩展名。交付文件写完后再结束任务。",
    ]
    if files:
        handoff.append("本轮随任务附带的原始文件，可通过本地文件工具读取（以下为绝对路径）：\n" +
                       "\n".join(f"- `{path}`" for path in files))
    prompt = "\n\n".join(handoff)
    payload = prompt.encode("utf-8")
    if len(prompt) > MAX_INPUT_CHARS or len(payload) > MAX_INPUT_BYTES:
        raise ValueError(f"草稿超过 Antigravity CLI 的输入上限（{MAX_INPUT_CHARS} 字），请缩短正文并将材料作为附件")
    return root, output, payload


def arguments(binding, prompt):
    args = ["-p", prompt, "--output-format", "json", "--print-timeout", "0s"]
    session = (binding or {}).get("session") or ""
    if session:
        if not valid_session(session):
            raise ValueError("Antigravity 会话 ID 无效")
        args += ["--conversation", session]
    model = ((binding or {}).get("model") or "").strip()
    if model:
        if not valid_model(model):
            raise ValueError("Antigravity 模型要填模型 ID，例如 gemini-4-hydrogen-high（不带 provider 前缀）")
        args += ["--model", model]
    # 无人值守要放行工具调用，对应豆包的 ask_risky / OpenCode 的 --auto；
    # 要更保守就把 binding["auto"] 设为 False，代价是写文件时会停下来等授权。
    if (binding or {}).get("auto", True):
        args += ["--dangerously-skip-permissions"]
    return args


def start(argv, project, binding, payload, logs):
    prompt = payload.decode("utf-8")
    if len(prompt) > MAX_INPUT_CHARS:
        raise ValueError(f"草稿超过 Antigravity CLI 的命令行上限（{MAX_INPUT_CHARS} 字），请缩短正文")
    args = argv + arguments(binding, prompt)
    args += ["--log-file", str(logs / "agy.log")]
    with (logs / "stdout.jsonl").open("xb") as stdout, (logs / "stderr.log").open("xb") as stderr:
        return subprocess.Popen(args, cwd=project, stdin=subprocess.DEVNULL,
                                stdout=stdout, stderr=stderr, creationflags=NO_WINDOW)


CREATED = re.compile(r"Created conversation ([0-9a-fA-F-]{36})")


def started_session(since, log=None, timeout=2.5):
    """启动即绑定：会话一建出来就认下，不必等结尾那行 JSON。

    json 模式整轮不吐字，进程半路消失就再也拿不到 conversation_id。会话本身在
    开跑几秒内就建好：自己的日志里有一行 `Created conversation <uuid>`，会话库
    也会落一个 <uuid>.db。两处任取其一，后面的补收、续跑都不用再靠回执。
    """
    deadline = time.monotonic() + timeout
    while True:
        found = _session_from(log, since)
        if found:
            return found
        if time.monotonic() >= deadline:
            return ""
        time.sleep(0.15)


def _session_from(log, since):
    if log is not None:
        # 有本轮自己的日志就只认它：绝不回头去全局会话目录里猜，
        # 否则别的任务、甚至用户手工开的会话都会被认成本轮。
        try:
            text = Path(log).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""
        match = CREATED.search(text)
        return match.group(1).lower() if match and valid_session(match.group(1)) else ""
    newest = ("", 0.0)
    try:
        for path in (store() / "conversations").glob("*.db"):
            stamp = path.stat().st_mtime
            if stamp >= since - 2 and stamp > newest[1] and valid_session(path.stem):
                newest = (path.stem, stamp)
    except OSError:
        return ""
    return newest[0]


def claim(logs):
    import msvcrt
    logs.mkdir(parents=True, exist_ok=True)
    lock = (logs / "owner.lock").open("a+b")
    try:
        lock.seek(0)
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        lock.close()
        raise
    return lock


def stop(process):
    if process.poll() is None:
        taskkill = Path(os.environ["SystemRoot"]) / "System32/taskkill.exe"
        run = subprocess.run([str(taskkill), "/PID", str(process.pid), "/T", "/F"],
                             stdin=subprocess.DEVNULL, capture_output=True, creationflags=NO_WINDOW,
                             timeout=10, check=False)
        if run.returncode and process.poll() is None:
            raise OSError("无法停止 Antigravity CLI 进程，请在 Antigravity 中核对任务状态")
        process.wait(timeout=5)


def parse(log):
    """一行 JSON 就是一轮回执；多行取最后一条，碎行忽略。"""
    envelopes = []
    with log.open("rb") as stream:
        for line in stream:
            if len(line) > MAX_EVENT_BYTES:
                raise ValueError("Antigravity CLI 的单行回执过大，请查看本地日志")
            line = line.strip()
            if not line.startswith(b"{"):
                continue
            try:
                record = json.loads(line.decode("utf-8-sig"))
            except (ValueError, UnicodeError):
                continue
            if isinstance(record, dict) and "conversation_id" in record:
                envelopes.append(record)
    if not envelopes:
        return {"text": "", "status": "", "session": "", "errors": [], "count": 0}
    last = envelopes[-1]
    identifier = last.get("conversation_id")
    text = last.get("response")
    return {
        "text": text.strip() if isinstance(text, str) else "",
        "status": str(last.get("status") or ""),
        "session": identifier if valid_session(identifier) else "",
        "errors": [str(last.get("error"))] if last.get("error") else [],
        "count": len(envelopes),
    }


def stderr_tail(log, limit=400):
    try:
        data = (log.parent / "stderr.log").read_bytes()[-limit * 4:]
    except OSError:
        return ""
    return data.decode("utf-8", "replace").strip()[-limit:]


def terminal(log, returncode, expected):
    found = parse(log)
    if returncode != 0:
        detail = stderr_tail(log)
        raise ValueError(f"Antigravity CLI 退出码 {returncode}" + (f"：{detail}" if detail else "，请核对日志"))
    if not found["count"]:
        raise ValueError("Antigravity CLI 没有输出可确认的 JSON 回执，请核对日志")
    if found["status"] != "SUCCESS":
        detail = found["errors"][0] if found["errors"] else found["text"][:200]
        raise ValueError(f"Antigravity CLI 执行状态 {found['status'] or '未知'}" + (f"：{detail}" if detail else ""))
    if not found["session"]:
        raise ValueError("Antigravity CLI 没有给出可确认的会话，请核对日志")
    # 会话 ID 写错时 agy 只在 stderr 警告，然后悄悄开一个新会话：必须按绑定值拦住。
    if expected and expected != found["session"]:
        raise ValueError("Antigravity CLI 返回的会话与绑定不一致（原会话可能不存在，已另开新会话）")
    if not found["text"]:
        raise ValueError("Antigravity CLI 返回了空回复或未知结果格式")
    return found["session"], found["text"]


def has_result(log):
    try:
        found = parse(log)
    except (OSError, ValueError):
        return False
    return bool(found["text"]) and found["status"] == "SUCCESS" and not found["errors"]


def _fields(blob):
    """够用的 protobuf 读取器：只按 wire type 跳读，不依赖厂商 .proto。"""
    index = 0
    size = len(blob)
    while index < size:
        key = shift = 0
        while True:
            byte = blob[index]
            index += 1
            key |= (byte & 0x7F) << shift
            shift += 7
            if not byte & 0x80:
                break
        number, wire = key >> 3, key & 7
        if wire == 0:
            while blob[index] & 0x80:
                index += 1
            index += 1
            yield number, wire, None
        elif wire == 2:
            length = shift = 0
            while True:
                byte = blob[index]
                index += 1
                length |= (byte & 0x7F) << shift
                shift += 7
                if not byte & 0x80:
                    break
            if index + length > size:
                raise ValueError("protobuf 长度越界")
            yield number, wire, blob[index:index + length]
            index += length
        elif wire == 5:
            index += 4
            yield number, wire, None
        elif wire == 1:
            index += 8
            yield number, wire, None
        else:
            raise ValueError(f"不认识的 protobuf wire type：{wire}")


def _text_from_step(blob):
    """模型步骤里 field 20.1 是正文；一次回复可能拆成多段，按顺序拼起来。"""
    if not blob or len(blob) > MAX_BLOB_BYTES:
        return ""
    parts = []
    for number, wire, body in _fields(blob):
        if number != 20 or wire != 2 or not body:
            continue
        try:
            nested = list(_fields(body))
        except (ValueError, IndexError):
            continue
        for inner, inner_wire, part in nested:
            if inner == 1 and inner_wire == 2 and part:
                text = part.decode("utf-8", "replace").strip()
                if text:
                    parts.append(text)
    return "\n".join(parts).strip()


def read_latest(project, session):
    """补收：直接读 agy 的单会话库，取最后一条模型步骤的正文。

    agy 没有 `session export`；对话库是每个会话一个 SQLite 文件，steps 表里
    step_type=15 是模型步骤，正文在 protobuf 的 field 20.1。只读打开，别锁它的库。
    """
    if not valid_session(session):
        raise ValueError("Antigravity 会话 ID 无效")
    path = store() / "conversations" / f"{session}.db"
    if not path.is_file():
        raise ValueError("找不到该 Antigravity 会话的对话库，请确认会话 ID 是否属于本机账户")
    connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        rows = connection.execute(
            "SELECT step_payload FROM steps WHERE step_type = 15 ORDER BY idx DESC").fetchall()
    except sqlite3.Error as error:
        raise ValueError(f"无法读取 Antigravity 会话库：{error}") from error
    finally:
        connection.close()
    for (blob,) in rows:
        text = _text_from_step(blob)
        if text:
            return text
    raise ValueError("已绑定的 Antigravity 会话尚无可导入的回复")


def _workspace_paths(raw):
    try:
        items = json.loads(raw or "[]")
    except (ValueError, TypeError):
        return []
    paths = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, str):
            continue
        parsed = urllib.parse.urlparse(item)
        if parsed.scheme != "file":
            continue
        path = urllib.parse.unquote(parsed.path)
        if re.match(r"^/[A-Za-z]:", path):
            path = path[1:]
        paths.append(Path(path))
    return paths


def sessions(project=None):
    """本项目下的 Antigravity 会话，读的是 agy 自己的会话索引库。"""
    path = store() / "conversation_summaries.db"
    if not path.is_file():
        raise ValueError("找不到 Antigravity 会话索引，请先在终端跑一次 agy 建立本地状态")
    connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        rows = connection.execute(
            "SELECT conversation_id, title, preview, workspace_uris, last_modified_time "
            "FROM conversation_summaries ORDER BY last_modified_time DESC LIMIT 200").fetchall()
    except sqlite3.Error as error:
        raise ValueError(f"无法读取 Antigravity 会话索引：{error}") from error
    finally:
        connection.close()
    wanted = Path(project).resolve(strict=False) if project else None
    records = []
    for identifier, title, preview, uris, _modified in rows:
        if not valid_session(identifier):
            continue
        if wanted is not None:
            paths = [item.resolve(strict=False) for item in _workspace_paths(uris)]
            if not any(str(item).casefold() == str(wanted).casefold() for item in paths):
                continue
        records.append((identifier, str(title or preview or "未命名")))
    return records

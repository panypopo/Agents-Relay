"""OpenCode CLI 的本地驱动。

和 doubao_cli 保持同一套约定：暂存目录、日志锁、句柄外置、终态只看
`stdout.jsonl` 里的 NDJSON 事件，不信退出码之外的任何“看起来成功”。
厂商差异全部收在这个文件里，状态机不感知。
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from doubao_cli import valid_session

MAX_INPUT_CHARS = 12_000
MAX_INPUT_BYTES = 64 * 1024
MAX_EVENT_BYTES = 32 * 1024 * 1024
MAX_HISTORY_BYTES = 64 * 1024 * 1024
DELIVERY_FILES = 4
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._:-]*")
ATTENTION = re.compile(
    r"(?i)permission denied|permission request|permission_denied|requires_action|"
    r"tool execution aborted|not allowed|需要(?:用户|人工)(?:审批|授权|确认)|用户拒绝"
)


def command():
    """按稳定性挑一个能跑的 opencode 可执行文件：环境覆盖 → PATH → npm 包 → 桌面版内置。

    PATH 上常见的是 npm 生成的 .cmd 垫片，CreateProcess 不能直接执行它，
    所以垫片只用来定位同目录下的真实 exe。
    """
    override = os.environ.get("OPENCODE_CLI")
    if override and Path(override).is_file():
        return [override]
    found = shutil.which("opencode") or shutil.which("opencode-cli")
    if found and Path(found).suffix.lower() in {".exe", ".com"}:
        return [found]
    appdata = os.environ.get("APPDATA")
    if appdata:
        for relative in ("node_modules/@opencode/cli/bin/opencode.exe",
                         "node_modules/opencode-ai/bin/opencode.exe"):
            candidate = Path(appdata) / "npm" / relative
            if candidate.is_file():
                return [str(candidate)]
    local = os.environ.get("LOCALAPPDATA")
    if local:
        bundled = Path(local) / "Programs/ai.opencode.desktop/resources/opencode-cli.exe"
        if bundled.is_file():
            return [str(bundled)]
    raise OSError("找不到 OpenCode CLI。请安装 opencode（或桌面版），或用 OPENCODE_CLI 指定可执行文件路径")


def valid_model(value):
    return isinstance(value, str) and MODEL.fullmatch(value.strip()) is not None


def file_sha256(path):
    checksum = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            checksum.update(chunk)
    return checksum.hexdigest()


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
        raise ValueError(f"草稿超过 OpenCode CLI 的输入上限（{MAX_INPUT_CHARS} 字），请缩短正文并将材料作为附件")
    return root, output, payload


def arguments(binding, prompt):
    args = ["run", "--format", "json", "--standalone"]
    session = (binding or {}).get("session") or ""
    if session:
        if not valid_session(session):
            raise ValueError("OpenCode 会话 ID 无效")
        args += ["--session", session]
    model = ((binding or {}).get("model") or "").strip()
    if model:
        if not valid_model(model):
            raise ValueError("OpenCode 模型要写成 provider/model，例如 opencode/gemini-3-flash")
        args += ["--model", model]
    # --auto 等于“没被 opencode 配置显式拒绝的一律放行”，对应豆包的 ask_risky；
    # 要更保守就把 binding["auto"] 设为 False，代价是写文件会被拒。
    if (binding or {}).get("auto", True):
        args += ["--auto"]
    args.append(prompt)
    return args


def start(argv, project, binding, payload, logs):
    prompt = payload.decode("utf-8")
    if len(prompt) > MAX_INPUT_CHARS:
        raise ValueError(f"草稿超过 OpenCode CLI 的命令行上限（{MAX_INPUT_CHARS} 字），请缩短正文")
    args = argv + arguments(binding, prompt)
    with (logs / "stdout.jsonl").open("xb") as stdout, (logs / "stderr.log").open("xb") as stderr:
        return subprocess.Popen(args, cwd=project, stdin=subprocess.DEVNULL,
                                stdout=stdout, stderr=stderr, creationflags=NO_WINDOW)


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
            raise OSError("无法停止 OpenCode CLI 进程，请在 OpenCode 中核对任务状态")
        process.wait(timeout=5)


def events(source):
    while line := source.readline(MAX_EVENT_BYTES + 1):
        if len(line) > MAX_EVENT_BYTES:
            raise ValueError("OpenCode CLI 的单条事件过大，请查看本地日志")
        if not line.lstrip().startswith(b"{"):
            continue
        try:
            event = json.loads(line)
        except (ValueError, UnicodeError):
            continue
        if isinstance(event, dict):
            yield event


def error_text(event):
    error = event.get("error")
    if isinstance(error, dict):
        data = error.get("data")
        if isinstance(data, dict) and data.get("message"):
            return str(data["message"])
        if error.get("message"):
            return str(error["message"])
        if error.get("name"):
            return str(error["name"])
    return "OpenCode 返回错误"


def parse(log):
    """把一轮 NDJSON 拆成正文、错误、授权信号和会话 ID，供终态与补收共用。"""
    texts, errors, denied = [], [], []
    identifiers = set()
    first = ""
    with log.open("rb") as stream:
        for event in events(stream):
            identifier = event.get("sessionID") or event.get("session_id")
            if valid_session(identifier):
                identifiers.add(identifier)
                first = first or identifier
            kind = event.get("type")
            part = event.get("part") if isinstance(event.get("part"), dict) else {}
            if kind == "text":
                text = part.get("text")
                if isinstance(text, str) and text:
                    texts.append(text)
            elif kind == "error":
                errors.append(error_text(event))
            elif kind == "permission":
                denied.append(error_text(event) if event.get("error") else "工具调用需要授权")
            elif kind == "tool_use" and isinstance(part.get("state"), dict):
                state = part["state"]
                if state.get("status") == "error" and ATTENTION.search(str(state.get("output") or "")):
                    denied.append(str(state.get("output") or "工具调用被拒绝")[:200])
    return {"text": "\n\n".join(texts).strip(), "errors": errors, "denied": denied,
            "sessions": identifiers, "first": first}


def terminal(log, returncode, expected):
    found = parse(log)
    if returncode != 0:
        raise ValueError(f"OpenCode CLI 退出码 {returncode}，请核对日志和会话")
    if found["errors"]:
        raise ValueError(f"OpenCode CLI 执行失败：{found['errors'][-1]}")
    if found["denied"]:
        raise ValueError("OpenCode 需要人工授权或被拒绝执行工具，请在 OpenCode 中核对")
    if not found["first"]:
        raise ValueError("OpenCode CLI 没有给出可确认的会话，请核对日志")
    # 子代理可能自带子会话 ID：已绑定时优先认绑定值，未绑定时认第一个（本轮主会话）。
    if expected:
        if expected not in found["sessions"]:
            raise ValueError("OpenCode CLI 返回的会话与绑定不一致")
        session = expected
    else:
        session = found["first"]
    if not found["text"]:
        raise ValueError("OpenCode CLI 返回了空回复或未知结果格式")
    return session, found["text"]


def has_result(log):
    """日志里是否已经有合格结果：进程结束得更早、回执没写下来时用它兜底。"""
    try:
        found = parse(log)
    except (OSError, ValueError):
        return False
    return bool(found["text"]) and not found["errors"] and not found["denied"]


def read_latest(project, session):
    """从会话导出里取最后一条助手正文，补收和绑定已经生成的会话都用它。"""
    if not valid_session(session):
        raise ValueError("OpenCode 会话 ID 无效")
    with tempfile.TemporaryFile() as output:
        try:
            completed = subprocess.run(
                command() + ["session", "export", session, "--standalone"],
                cwd=project, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.DEVNULL,
                creationflags=NO_WINDOW, timeout=90, check=False,
            )
        except subprocess.TimeoutExpired as error:
            raise ValueError("读取 OpenCode 回复超时，请检查服务端和网络后重试") from error
        if completed.returncode:
            raise ValueError("OpenCode CLI 未能导出绑定会话，请检查登录状态和会话绑定")
        output.seek(0)
        data = output.read(MAX_HISTORY_BYTES + 1)
    if len(data) > MAX_HISTORY_BYTES:
        raise ValueError("OpenCode 会话导出过大，请手动导入最新回复")
    try:
        exported = json.loads(data.decode("utf-8-sig"))
    except (ValueError, UnicodeError) as error:
        raise ValueError("无法识别 OpenCode 的会话导出，请检查 CLI 版本") from error
    messages = exported.get("messages") if isinstance(exported, dict) else None
    if not isinstance(messages, list):
        raise ValueError("OpenCode 的会话导出里没有消息列表")
    for message in reversed(messages):
        if not isinstance(message, dict) or message.get("type") != "assistant":
            continue
        content = message.get("content")
        if not isinstance(content, list):
            continue
        texts = [item["text"] for item in content
                 if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str)]
        raw = "\n\n".join(texts).strip()
        if raw:
            return raw
    raise ValueError("已绑定的 OpenCode 会话尚无可导入的回复")


def sessions(project=None):
    """当前项目下的 OpenCode 会话，供工作流绑定已有会话。"""
    folder = Path(project) if project else Path(tempfile.gettempdir())
    with tempfile.TemporaryFile() as output:
        try:
            completed = subprocess.run(
                command() + ["session", "list", "--format", "json", "--standalone", "-n", "50"],
                cwd=str(folder) if folder.is_dir() else tempfile.gettempdir(),
                stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.DEVNULL,
                creationflags=NO_WINDOW, timeout=45, check=False,
            )
        except subprocess.TimeoutExpired as error:
            raise ValueError("读取 OpenCode 会话列表超时，请检查服务端状态") from error
        if completed.returncode:
            raise ValueError("OpenCode CLI 未能返回会话列表，请检查登录状态或服务端")
        output.seek(0)
        data = output.read(MAX_HISTORY_BYTES + 1)
    if len(data) > MAX_HISTORY_BYTES:
        raise ValueError("OpenCode 会话列表过大")
    text = data.decode("utf-8-sig").strip()
    if not text:
        raise ValueError("OpenCode CLI 返回了空的会话列表")
    try:
        payload = json.loads(text)
    except (ValueError, UnicodeError) as error:
        raise ValueError("无法识别 OpenCode 的会话列表格式") from error
    if isinstance(payload, dict):
        payload = payload.get("sessions") or payload.get("data") or []
    if not isinstance(payload, list):
        raise ValueError("无法识别 OpenCode 的会话列表格式")
    records = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        row = item.get("info") if isinstance(item.get("info"), dict) else item
        identifier = row.get("id") or row.get("sessionID") or row.get("session_id")
        title = row.get("title") or row.get("name") or "未命名"
        if valid_session(identifier):
            records.append((identifier, str(title)))
    return records

import hashlib
import html
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from urllib import error as urlerror, parse, request


MAX_INPUT_BYTES = 1024 * 1024
MAX_INPUT_CHARS = 262_144
MAX_EVENT_BYTES = 32 * 1024 * 1024
MAX_HISTORY_BYTES = 64 * 1024 * 1024
MAX_IMAGE_BYTES = 20 * 1024 * 1024
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
ATTENTION = re.compile(
    r'(?i)interaction_ask_block|requires_action|approval_required|permission_denied|'
    r'permission (?:denied|request)|user rejected|需要(?:用户|人工)(?:审批|授权|确认)|用户拒绝'
)
IMAGE_TYPES = {
    "image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp", "image/gif": ".gif",
    "image/bmp": ".bmp", "image/tiff": ".tiff",
}
IMAGE_SUFFIXES = set(IMAGE_TYPES.values()) | {".jpeg", ".tif"}
IMAGE_REFERENCES = re.compile(
    r'(?P<embed>!)?\[[^\[\]\r\n]*\]\([ \t]*(?:<(?P<angle>[^>\r\n]+)>|(?P<link>[^\s)]+))'
    r'(?:[ \t]+(?:"[^"\r\n]*"|\'[^\'\r\n]*\'))?[ \t]*\)'
    r'|<img\s+[^<>]*?\bsrc\s*=\s*(?P<quote>[\'\"])(?P<src>[^\'\"\r\n]+)(?P=quote)[^<>]*>'
    r'|`(?P<code>[^`\r\n]+)`'
    r'|(?P<url>https?://[^\s<>\[\])"\'`，。；]+)',
    re.IGNORECASE,
)
WINDOWS_IMAGE_PATH = re.compile(
    r'(?<![\w.\\/])(?P<path>[A-Za-z]:[\\/](?:[^\\/:*?"<>|\r\n]+[\\/])*'
    r'[^\\/:*?"<>|\r\n]+\.(?:png|jpe?g|webp|gif|bmp|tiff?))'
    r'(?=[\s`"\'）)＞>\]，。；;、]|$)',
    re.IGNORECASE,
)


def latest_reply(output):
    data = output.read(MAX_HISTORY_BYTES + 1)
    if len(data) > MAX_HISTORY_BYTES:
        raise ValueError("豆包会话导出过大，请手动导入最新回复")
    text = data.decode("utf-8-sig")
    # The official exporter can log before the JSON array.
    for start in re.finditer(r"(?m)^[ \t]*(?P<array>\[)(?=\s*[{\]])", text):
        try:
            rows, _ = json.JSONDecoder().raw_decode(text, start.start("array"))
        except ValueError:
            continue
        if not all(isinstance(row, dict) and "query" in row and "response" in row for row in rows):
            continue
        for row in reversed(rows):
            response = row["response"]
            if response is None or (isinstance(response, str) and not response.strip()):
                continue
            if not isinstance(response, str):
                raise ValueError("豆包 CLI 返回了未知的回复格式，请手动导入最新回复")
            return response
        raise ValueError("已绑定的豆包会话尚无可导入的回复")
    raise ValueError("无法识别豆包 CLI 的历史导出，请检查 CLI 版本和登录状态")


def read_latest(project, session):
    if not valid_session(session):
        raise ValueError("豆包 CLI 会话 ID 无效")
    with tempfile.TemporaryFile() as output:
        try:
            completed = subprocess.run(
                command() + ["--export", session], cwd=project, stdin=subprocess.DEVNULL,
                stdout=output, stderr=subprocess.DEVNULL, creationflags=NO_WINDOW, timeout=30, check=False,
            )
        except subprocess.TimeoutExpired as error:
            raise ValueError("读取豆包回复超时，请检查网络后重试") from error
        if completed.returncode:
            raise ValueError("豆包 CLI 未能导出绑定会话，请检查登录状态、网络和会话绑定")
        output.seek(0)
        return latest_reply(output)


def image_references(text):
    for match in IMAGE_REFERENCES.finditer(text):
        fields = match.groupdict()
        source = html.unescape(next(fields[key] for key in ("angle", "link", "src", "code", "url") if fields[key])).strip()
        if (fields["embed"] or fields["src"] or re.match(r"https://p\d{1,3}-flow-sign\.byteimg\.com/", source, re.I)
                or re.search(r"\.(?:png|jpe?g|webp|gif|bmp|tiff?)(?:[?#]|$)", source, re.I)):
            yield source


def windows_image_paths(text):
    """回复里直接写出的本地图片绝对路径，也作为可读原图。"""
    seen = set()
    for match in WINDOWS_IMAGE_PATH.finditer(text):
        path = match.group("path").rstrip(" .")
        if path and path not in seen:
            seen.add(path)
            yield path


def doubao_image_url(source):
    url = parse.urlsplit(source)
    return url.scheme == "https" and re.fullmatch(r"p[0-9]{1,3}-flow-sign\.byteimg\.com", url.netloc, re.I)


class DoubaoImageRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not doubao_image_url(newurl):
            raise ValueError("豆包图片跳转到了其他站点")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def download_image(source, directory, number):
    if not doubao_image_url(source):
        raise ValueError("图片链接未指向可自动下载的豆包图片域名")
    opener = request.build_opener(DoubaoImageRedirect())
    deadline = time.monotonic() + 15
    try:
        with opener.open(source, timeout=8) as response:
            suffix = IMAGE_TYPES.get(response.headers.get_content_type())
            if suffix is None:
                raise ValueError("图片链接未返回受支持的图片格式")
            declared = response.headers.get("Content-Length")
            if declared and int(declared) > MAX_IMAGE_BYTES:
                raise ValueError("图片超过 20 MiB")
            path = directory / f"doubao-image-{number:02}{suffix}"
            size = 0
            with path.open("xb") as output:
                while chunk := response.read1(64 * 1024):
                    size += len(chunk)
                    if size > MAX_IMAGE_BYTES or time.monotonic() > deadline:
                        raise ValueError("图片超过下载大小或时间限制")
                    output.write(chunk)
            if size == 0 or (declared and size != int(declared)):
                raise ValueError("图片未完整下载")
            return path
    except urlerror.HTTPError as error:
        error.close()
        raise ValueError(f"豆包图片下载失败（HTTP {error.code}）") from error
    except (OSError, UnicodeError) as error:
        raise ValueError("豆包图片下载失败，请检查网络或在豆包中另存图片") from error


def valid_session(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{3,127}", value) is not None


def file_sha256(path):
    checksum = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            checksum.update(chunk)
    return checksum.hexdigest()


def command():
    appdata = os.environ.get("APPDATA")
    node = shutil.which("node")
    if appdata and node:
        npm_dirs = [Path(appdata) / "npm"]
        shim = shutil.which("doubao.cmd")
        if shim:
            npm_dirs.insert(0, Path(shim).parent)
        for folder in npm_dirs:
            launcher = folder / "node_modules/@bytedance/doubao-cli/scripts/run.cjs"
            if launcher.is_file():
                return [node, str(launcher)]
    raise OSError("找不到官方豆包 CLI。请先安装 @bytedance/doubao-cli 并执行 doubao login")


def events(source):
    while line := source.readline(MAX_EVENT_BYTES + 1):
        if len(line) > MAX_EVENT_BYTES:
            raise ValueError("豆包 CLI 的单条事件过大，请查看本地日志")
        if not line.lstrip().startswith(b"{"):
            continue
        try:
            event = json.loads(line)
        except (ValueError, UnicodeError):
            continue
        if isinstance(event, dict):
            yield event


def sessions():
    with tempfile.TemporaryFile() as output:
        completed = subprocess.run(
            command() + ["--list", "--limit", "50", "--json"],
            stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.DEVNULL,
            creationflags=NO_WINDOW, timeout=25, check=False,
        )
        output.seek(0)
        for event in events(output):
            result = event.get("result")
            if completed.returncode == 0 and event.get("is_error") is False and isinstance(result, dict):
                records = []
                for item in result.get("sessions", []):
                    if isinstance(item, dict):
                        identifier = item.get("session_id") or item.get("id") or item.get("conversation_id")
                        title = item.get("title") or item.get("name") or "未命名"
                        if valid_session(identifier):
                            records.append((identifier, str(title)))
                return records
    raise ValueError("豆包 CLI 未能返回会话列表，请检查登录状态或网络")


def stage(project, run_id, items, get_path, text):
    root = Path(project).resolve(strict=True)
    if root != Path(project):
        raise ValueError("CLI 项目目录已变化，请重新选择项目")
    base = root / ".ai-relay"
    base.mkdir(exist_ok=True)
    if base.resolve() != base:
        raise ValueError("项目的 .ai-relay 目录必须位于项目内部")
    workspace = base / run_id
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
        files.append(path.relative_to(root).as_posix())
    output_name = output.relative_to(root).as_posix()
    handoff = [
        text,
        "本轮工作目录由中转工具指定。只处理用户授权范围内的本地文件，保留工具审批。",
        f"把要随报告交给 ChatGPT 的产物保存到 `{output_name}/`，不要批量复制项目源文件。"
        "请保留原扩展名。交付文件写完后再结束任务。",
    ]
    if files:
        handoff.append("本轮随任务附带的原始文件，可通过本地文件工具读取：\n" +
                       "\n".join(f"- `{path}`" for path in files))
    prompt = "\n\n".join(handoff)
    payload = prompt.encode("utf-8")
    if len(prompt) > MAX_INPUT_CHARS or len(payload) > MAX_INPUT_BYTES:
        raise ValueError("草稿超过豆包 CLI 的输入上限，请缩短正文并将材料作为附件")
    return root, output, payload


def start(argv, project, session, payload, logs):
    args = argv + ["-C", str(project), "--permission-mode", "ask_risky", "--output-format", "stream-json"]
    if session:
        if not valid_session(session):
            raise ValueError("豆包 CLI 会话 ID 无效")
        args += ["--resume", session]
    with (logs / "stdout.jsonl").open("xb") as stdout, (logs / "stderr.log").open("xb") as stderr:
        with tempfile.TemporaryFile() as prompt:
            prompt.write(payload)
            prompt.seek(0)
            return subprocess.Popen(args + ["-p", "-"], cwd=project, stdin=prompt,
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
            raise OSError("无法停止豆包 CLI 进程，请在豆包中核对任务状态")
        process.wait(timeout=5)


def terminal(log, returncode, expected):
    initialized = []
    identifiers = set()
    finals = []
    needs_attention = False
    with log.open("rb") as stream:
        for event in events(stream):
            kind = event.get("type")
            identifier = event.get("session_id")
            if valid_session(identifier):
                identifiers.add(identifier)
            if kind == "system" and event.get("subtype") == "init":
                initialized.append(identifier)
            if kind == "result":
                finals.append(event)
            message = event.get("message")
            blocks = message.get("content", []) if isinstance(message, dict) else []
            if isinstance(blocks, list):
                for block in blocks:
                    if isinstance(block, dict):
                        needs_attention |= block.get("type") == "interaction_ask_block"
                        if block.get("type") == "tool_result" and block.get("is_error") is True:
                            needs_attention |= bool(ATTENTION.search(json.dumps(block, ensure_ascii=False)))
            update = event.get("event")
            if isinstance(update, dict):
                content = update.get("content_block")
                needs_attention |= isinstance(content, dict) and content.get("type") == "interaction_ask_block"
    if returncode != 0 or len(finals) != 1 or len(initialized) != 1:
        raise ValueError("豆包 CLI 未给出可确认的成功终态，请核对日志和会话")
    final = finals[0]
    session = final.get("session_id")
    if not valid_session(session) or initialized[0] != session or identifiers != {session} or (expected and expected != session):
        raise ValueError("豆包 CLI 返回的会话与绑定不一致")
    if final.get("subtype") != "success" or final.get("is_error") is not False or needs_attention:
        raise ValueError("豆包 CLI 执行失败或需要人工确认，请在豆包中核对")
    result = final.get("result")
    raw = result.get("content") if isinstance(result, dict) and result.get("type") == "text" else None
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("豆包 CLI 返回了空回复或未知结果格式")
    return session, raw

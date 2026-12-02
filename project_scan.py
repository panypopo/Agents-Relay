"""立项用的只读项目扫描器。

只采集事实：目录、清单、启动/测试命令、入口文件、现有文档。
不读 .env、密钥、证书；不修改项目；不调用任何模型。
"""

import json
import os
import re
from pathlib import Path

SKIP_DIRS = {
    ".git", ".ai-relay", "node_modules", "dist", "build", ".venv", "venv",
    "target", "library", "__pycache__", ".idea", ".vscode", ".cache",
}
DOC_NAMES = {
    "readme.md", "readme.txt", "agents.md", "architecture.md", "contributing.md",
    "project.godot", "package.json", "pyproject.toml", "cargo.toml", "cmakelists.txt",
    "go.mod", "composer.json", "requirements.txt", "makefile",
}
SENSITIVE = re.compile(r"(^\.env(?:\.|$)|\.pem$|\.key$|\.p12$|\.pfx$|id_rsa|credential|secret|token)", re.I)
MAX_FILES = 300
MAX_READ = 64 * 1024


def _safe_read(path):
    try:
        if path.stat().st_size > MAX_READ:
            return ""
        return path.read_text(encoding="utf-8", errors="replace")[:MAX_READ]
    except OSError:
        return ""


def _commands(root, files):
    commands = []
    package = root / "package.json"
    if package.is_file():
        try:
            data = json.loads(_safe_read(package))
            for name, value in (data.get("scripts") or {}).items():
                if isinstance(value, str):
                    commands.append(f"`npm run {name}` — {value}")
        except (ValueError, TypeError):
            pass
    for name, command in (
        ("pyproject.toml", "pytest"),
        ("requirements.txt", "python -m pytest"),
        ("cargo.toml", "cargo test"),
        ("go.mod", "go test ./..."),
        ("cmakelists.txt", "cmake --build build"),
        ("project.godot", "Godot 编辑器运行项目"),
    ):
        if (root / name).is_file():
            commands.append(f"`{command}` — 由 `{name}` 推断")
    # 测试目录存在也是事实。
    for folder in ("tests", "test", "spec"):
        if (root / folder).is_dir():
            commands.append(f"测试目录 `{folder}/` 存在")
    return list(dict.fromkeys(commands))


def _stack(root):
    found = []
    markers = (
        ("Godot", "project.godot"), ("Node", "package.json"), ("Python", "pyproject.toml"),
        ("Python", "requirements.txt"), ("Rust", "Cargo.toml"), (".NET", "*.csproj"),
        ("CMake", "CMakeLists.txt"), ("Go", "go.mod"),
    )
    for label, marker in markers:
        if "*" in marker:
            if list(root.glob(marker)):
                found.append(label)
        elif (root / marker).is_file():
            found.append(label)
    if (root / "package.json").is_file():
        try:
            package = json.loads(_safe_read(root / "package.json"))
            deps = {**(package.get("dependencies") or {}), **(package.get("devDependencies") or {})}
            for label, key in (("React", "react"), ("Vue", "vue"), ("Vite", "vite"),
                               ("TypeScript", "typescript"), ("Electron", "electron")):
                if key in deps:
                    found.append(label)
        except (ValueError, TypeError):
            pass
    return list(dict.fromkeys(found)) or ["未识别到常见技术栈清单"]


def scan(project, name="", goal="", max_depth=3, max_files=MAX_FILES):
    root = Path(project).expanduser()
    try:
        root = root.resolve(strict=True)
    except OSError as error:
        raise ValueError(f"项目目录不存在或不可访问：{project}") from error
    if not root.is_dir():
        raise ValueError("项目路径不是目录")
    if root == Path(root.anchor):
        raise ValueError("不能扫描整个磁盘，请选择具体项目目录")
    files, tree = [], []
    for current, dirs, names in os.walk(root):
        current_path = Path(current)
        depth = len(current_path.relative_to(root).parts)
        dirs[:] = [item for item in dirs if item.lower() not in SKIP_DIRS]
        if depth >= max_depth:
            dirs[:] = []
        for name_item in dirs[:40]:
            if len(tree) < 120:
                tree.append(("  " * depth) + "目录 " + name_item)
        for name_item in names:
            if len(files) >= max_files:
                break
            path = current_path / name_item
            if path.is_symlink() or not path.is_file():
                continue
            relative = path.relative_to(root)
            files.append(relative.as_posix())
            if depth < max_depth:
                tree.append(("  " * depth) + ("目录 " if path.is_dir() else "") + relative.name)
        if len(files) >= max_files:
            break
    stack = _stack(root)
    commands = _commands(root, files)
    docs = []
    for path in sorted(root.iterdir()):
        if path.is_file() and path.name.lower() in DOC_NAMES and not SENSITIVE.search(path.name):
            text = _safe_read(path).strip()
            if text:
                docs.append((path.name, text[:4000]))
    lines = [f"# 项目事实底稿 · {name or root.name}", "",
             f"- 项目根：`{root}`", f"- 用户诉求：{goal or '未填写'}", ""]
    lines += ["## 技术栈", ""] + [f"- {item}" for item in stack] + [""]
    lines += ["## 启动与测试", ""] + ([f"- {item}" for item in commands] or ["- 未识别到明确命令"]) + [""]
    lines += ["## 顶层结构", "", "```text"]
    lines += tree[:120] or ["（空）"]
    lines += ["```", ""]
    lines += ["## 已读文档与清单", ""]
    for file_name, text in docs:
        lines += [f"### `{file_name}`", "", "```text", text, "```", ""]
    lines += ["## 扫描边界", "",
              f"- 最多 {max_depth} 层、{max_files} 个文件；跳过 `.git`、`.ai-relay`、依赖和构建目录。",
              "- 未读取 `.env`、密钥、证书；未修改任何项目文件。", ""]
    return {
        "root": str(root), "stack": stack, "commands": commands, "files": files,
        "profile_md": "\n".join(lines), "warnings": [],
    }

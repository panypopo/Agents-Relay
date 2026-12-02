"""适配器注册表：配置决定用哪家网页对话端、哪家本地执行 CLI。

当前启用 ChatGPT、豆包 CLI、OpenCode CLI 与 Antigravity CLI；Claude、Gemini、
DeepSeek、Codex 在目录中保留位置，接入时实现接口并打开 enabled 即可。
"""

from chatgpt_web import ChatGPTWeb
from cli_dispatch import AntigravityDispatch, DoubaoDispatch, OpencodeDispatch

DEFAULT_PLANNER = "chatgpt"
DEFAULT_EXECUTOR = "doubao"


PLANNERS = {
    "chatgpt": {"label": "ChatGPT", "enabled": True, "factory": lambda relay: ChatGPTWeb(relay)},
    "claude": {"label": "Claude", "enabled": False, "factory": None},
    "gemini": {"label": "Gemini", "enabled": False, "factory": None},
    "deepseek": {"label": "DeepSeek", "enabled": False, "factory": None},
}

EXECUTORS = {
    "doubao": {"label": "豆包 CLI", "enabled": True, "factory": lambda relay: DoubaoDispatch(relay)},
    "codex": {"label": "Codex CLI", "enabled": False, "factory": None},
    "opencode": {"label": "OpenCode CLI", "enabled": True, "factory": lambda relay: OpencodeDispatch(relay)},
    "antigravity": {"label": "Antigravity CLI", "enabled": True, "factory": lambda relay: AntigravityDispatch(relay)},
    "claude-code": {"label": "Claude Code", "enabled": False, "factory": None},
}


def _kind(config, section, legacy, default):
    config = config or {}
    value = config.get(section)
    if isinstance(value, dict) and value.get("type"):
        return str(value["type"]).strip()
    return str(config.get(legacy) or default).strip()


def planner_kind(config):
    return _kind(config, "planner", "planner_type", DEFAULT_PLANNER)


def executor_kind(config):
    config = config or {}
    value = config.get("executor")
    if isinstance(value, dict) and value.get("type"):
        return str(value["type"]).strip()
    if config.get("executor_type"):
        return str(config["executor_type"]).strip()
    cli = config.get("cli")
    if isinstance(cli, dict) and cli.get("type"):
        return str(cli["type"]).strip()
    return DEFAULT_EXECUTOR


def planner_label(kind):
    return (PLANNERS.get(kind) or {}).get("label", kind)


# 界面上说话用的短名：厂商正式名太长，人嘴里就是“豆包”和“agy”。
EXECUTOR_SHORT = {"doubao": "豆包", "opencode": "OpenCode", "antigravity": "agy",
                  "codex": "Codex", "claude-code": "Claude Code"}
PLANNER_SHORT = {"chatgpt": "ChatGPT", "claude": "Claude", "gemini": "Gemini", "deepseek": "DeepSeek"}


def executor_short(kind):
    return EXECUTOR_SHORT.get(kind, executor_label(kind))


def planner_short(kind):
    return PLANNER_SHORT.get(kind, planner_label(kind))


def executor_label(kind):
    return (EXECUTORS.get(kind) or {}).get("label", kind)


class Registry:
    def __init__(self, relay, catalog, default, kind_of):
        self.relay = relay
        self.catalog = catalog
        self.default = default
        self.kind_of = kind_of
        self.instances = {}

    def get(self, config=None):
        kind = self.kind_of(config)
        entry = self.catalog.get(kind)
        if not entry or not entry.get("enabled") or not entry.get("factory"):
            raise ValueError(f"{kind} 适配器尚未接入，当前仅支持已启用的后端")
        if kind not in self.instances:
            self.instances[kind] = entry["factory"](self.relay)
        return self.instances[kind]

    def all(self):
        return list(self.instances.values())

    def busy(self):
        return any(adapter.busy() for adapter in self.instances.values())

    def shutdown(self):
        for adapter in self.instances.values():
            try:
                adapter.shutdown()
            except (OSError, ValueError):
                pass


def planner_registry(relay):
    return Registry(relay, PLANNERS, DEFAULT_PLANNER, planner_kind)


def executor_registry(relay):
    return Registry(relay, EXECUTORS, DEFAULT_EXECUTOR, executor_kind)


def available(catalog):
    return [dict(kind=kind, **{key: value for key, value in entry.items() if key != "factory"})
            for kind, entry in catalog.items()]

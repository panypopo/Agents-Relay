# 架构扩展

目标：把“谁负责网页对话”和“谁负责本地执行”从状态机里拆出来。轮次、协议、附件、草稿和人工核对仍由 `Relay` 统一管理；适配器只负责与该厂商交互。

## 分层

```text
app.py / webui.py
    界面、自动循环、附件选择
        │
relay.py / relay_protocol.py
    轮次状态机、RELAY_CONTROL / RELAY_RESULT、附件、SQLite
        │
runtime.py
    按配置选择适配器，管理同一类型的实例
        │
adapters.py
    PlannerAdapter / ExecutorAdapter
        │
chatgpt_web.py / cli_dispatch.py
    当前已启用：ChatGPT 网页、豆包 CLI、OpenCode CLI
```

状态机不直接依赖 Playwright 或某个 CLI。新增厂商时，不改 `relay.py` 的轮次逻辑，只实现对应接口并在 `runtime.py` 注册。

## 配置字段

工作流新增：

```json
{
  "planner_type": "chatgpt",
  "executor_type": "doubao",
  "planner": {"type": "chatgpt", "url": "https://chatgpt.com/c/..."},
  "executor": {"type": "doubao"}
}
```

旧数据由 `Relay.__init__` 自动补齐，缺少这些字段时分别回退 `chatgpt` 和 `doubao`。`chatgpt`、`cli` 两个旧字段继续保留，作为当前适配器的具体连接信息。

`runtime.py` 里的目录已经为以下类型留位，但 `enabled=False`，调用会明确报“尚未接入”：

- 对话端：`claude`、`gemini`、`deepseek`
- 执行端：`codex`、`claude-code`

执行端 `doubao`、`opencode`、`antigravity` 均已启用。

## 对话端接口

实现 `PlannerAdapter`：

```python
read(config, expect_role=None) -> (text, history)
send(task, force=False) -> task
fill(task) -> task
poll(task) -> task
cancel(task, reason) -> task
open(url="") -> None
poll_setup() / poll_idle() / shutdown() / close_setup()
owns(task) -> bool
busy() -> bool
```

约定：

- `read` 返回 `history={"files": [...], "warnings": [...], "message_id": "..."}`；附件必须经过 `Relay.cache_file` 进入中央缓存，不能直接把外部路径塞进草稿。
- `send`、`fill`、`poll`、`cancel` 必须通过 `relay` 的状态迁移方法推进任务，不能自己改 SQLite。
- `owns(task)` 表示当前适配器是否持有该任务的浏览器/进程；自动循环靠它区分“自己的进程”和“重启后待核对”。
- `busy()` 供主循环决定 1 秒还是 5 秒 tick。

ChatGPT 的实现是 `ChatGPTWeb`。Claude、Gemini 等只需实现同一组方法；如果使用网页，建议一个适配器一个持久化 profile，或统一走一个常驻 Chrome 的 CDP 连接，避免多个进程争同一 profile。

## 执行端接口

实现 `ExecutorAdapter`：

```python
dispatch(task) -> task
poll(task) -> task
cancel(task, reason) -> task
takeover(task) -> task
owns(task) -> bool
busy() -> bool
```

约定：

- `dispatch` 先调用 `relay.copy_ready(task, cli=True)`，拿到 `cli_running` 后再启动本地进程。
- 附件暂存、绝对路径、`output/` 目录和报告解析由执行端负责；最终附件通过 `relay.cache_file` 进入中央缓存。
- `poll` 必须在进程结束后把终态写回 `relay.cli_result` 或对应的异常迁移，不能绕过 `RELAY_RESULT`。
- `processes` 只用于进程管理，界面通过 `owns(task)` 判断归属。

豆包实现是 `cli_dispatch.DoubaoDispatch`，OpenCode 是 `cli_dispatch.OpencodeDispatch`，Antigravity 是 `cli_dispatch.AntigravityDispatch`；三者共用 `cli_dispatch.LocalCliDispatch` 的流程骨架（回执、日志锁、补收、取消），差异只在 `driver`（`doubao_cli` / `opencode_cli` / `antigravity_cli`）和 `label`。新增厂商时照这个结构加一个 driver 和几行子类即可，不要把状态迁移写进适配器。

## OpenCode CLI 接入

可执行文件解析顺序：环境变量 `OPENCODE_CLI` → `PATH` 上真正的 `.exe`（npm 生成的 `.cmd` 垫片不能直接 CreateProcess，只当作定位线索）→ npm 包的 `node_modules/@opencode/cli/bin/opencode.exe` → 桌面版内置的 `opencode-cli.exe`。本机对 npm 2.4.3 与桌面版 2.2.6 都核对过命令面，两者 `run`/`session` 参数一致。

一轮的调用形态：

```text
opencode run --format json --standalone [--session <id>] [--model provider/model] [--auto] "<正文>"
```

- `--format json` 输出 NDJSON，一行一个事件；解析只看 `text`（正文）、`error`（失败）、`tool_use.state`（授权/拒绝）和每行的 `sessionID`。
- 会话：不传 `--session` 就新建，终态从事件里的 `sessionID` 写回绑定；已绑定时传入并把返回值与绑定比对，不一致按异常处理。
- 模型：`cli.model` 存 `provider/model`，留空用 OpenCode 自己的默认模型。
- 权限：默认带 `--auto`（等于“没被配置显式拒绝的都放行”，对应豆包的 `ask_risky`）；`cli.auto=False` 时去掉，写文件会被 OpenCode 拒绝，界面上表现为需要人工授权。
- 补收：`opencode session export <id> --standalone` 取最后一条助手消息里的 `text` 块；`session list --format json` 供工作流绑定已有会话。
- 输入上限：正文通过命令行参数传入，按 12000 字截断报错（Windows 命令行长度限制），超出请把材料改成附件。

已验证与未验证：`--help`、`session list`、`session export`、可执行文件路径均在本机实测；`run` 的成功终态没能端到端跑通——本机 OpenCode 服务能起来（`session list` 正常），但模型请求发出后一直没有任何事件返回（provider 网络不通，静默挂住），所以 NDJSON 解析按官方文档的事件结构实现，并用合成日志做了单测。首次真机使用前先确认 `opencode run "test"` 能在终端正常返回。

## Antigravity CLI 接入

可执行文件解析顺序：环境变量 `ANTIGRAVITY_CLI` → `PATH` 上的 `agy.exe` → 官方安装器默认位置 `%LOCALAPPDATA%\agy\bin\agy.exe`（macOS/Linux 为 `~/.local/bin/agy`）。本机实测 v1.5.16。

一轮的调用形态：

```text
agy -p "<正文>" --output-format json --print-timeout 0s [--conversation <uuid>] [--model <id>] [--dangerously-skip-permissions]
```

- `--output-format json` 在结束时只打一行 JSON：`conversation_id`、`status`（`SUCCESS` 才算成功）、`response`（正文）、`duration_seconds`、`num_turns`、`usage`；诊断信息走 stderr。解析取最后一条合法回执。
- 会话：不传 `--conversation` 就新开，**启动即绑定**——派发时带上 `--log-file <日志目录>/agy.log`，进程起来后从日志里的 `Created conversation <uuid>`（兜底扫 `conversations/*.db` 的落盘时间）认出本轮会话并立刻写回任务与工作流，不等结尾回执；已绑定时传入并与返回值比对。agy 的 JSON 模式整轮不吐字，等回执等于把会话 ID 押在最后一行上——进程半路消失就永久丢失，任务只能被重发、再开一个新会话。**会话 ID 写错时 agy 只在 stderr 警告然后悄悄另开新会话**，所以必须按绑定值拦住，否则会把别人的一轮当成这轮的结果。
- 模型：`cli.model` 存裸模型 ID（如 `gemini-4-hydrogen-high`，可用 `agy models` 查），**不带 provider 前缀**，与 OpenCode 的 `provider/model` 写法不同；校验按执行端分流（`relay.model_rule`）。
- 权限：默认带 `--dangerously-skip-permissions`（放行工具调用，对应豆包的 `ask_risky` / OpenCode 的 `--auto`）；`cli.auto=False` 时去掉，写文件会停下来等授权，界面上表现为需要人工。
- 补收：agy 没有 `session export`，直接只读打开它的单会话库 `~/.gemini/antigravity-cli/conversations/<id>.db`，取最后一条 `step_type=15`（模型步骤）里 protobuf `field 20.1` 的正文。会话列表读同目录的 `conversation_summaries.db`，按 `workspace_uris` 过滤到当前项目。
- 输入上限：正文经命令行传入，按 12000 字报错（Windows 命令行长度限制），超出请把材料改成附件。

已验证：`--version`、`--help`、`agy models`、单轮 `-p` 成功回执、`--conversation` 续接同一会话（`num_turns` 递增、命中缓存）、写文件在默认与 `--dangerously-skip-permissions` 下都产物落地、`read_latest` 从真实会话库取回与本轮 `response` 一致的正文、`sessions` 能按项目过滤。单元测试另用合成回执覆盖非 `SUCCESS` 状态、会话不一致、真实子进程派发。

## 当前限制

- 网页端「更多 → 执行端设置」可改当前工作流的执行端（豆包 / OpenCode / Antigravity）、CLI 项目目录、会话 ID 与模型；三者之外的执行端仍需先注册再补选项。
- 数据库仍有全局 `one_web_run` 索引；目前只允许一个网页任务同时运行。真要多对话端并行，需要把它改成按 `planner_type` 或会话区分的部分索引，并确认各适配器不共用同一个浏览器 profile。
- 附件清理按项目扫描 `.ai-relay`，执行端如果换了新的暂存目录规范，要同步扩展 `maintenance.py`。
- 自动模式仍用 `chatgpt_after_cli` 这个历史字段控制“执行完自动回传”，后续可以改名为 `planner_after_executor`；当前保留兼容。

## 接入顺序

1. 实现适配器类，继承对应基类，填 `kind`。
2. 在 `runtime.py` 的 `PLANNERS` / `EXECUTORS` 注册工厂，设 `enabled=True`。
3. 给工作流写入 `planner_type` / `executor_type`。
4. 补适配器契约测试：读回附件入缓存、发送只走 relay、终态可恢复、取消不吞任务。
5. 再改界面选择器；在 UI 完成前，已有工作流仍固定为 ChatGPT + 豆包。

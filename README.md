# AI 协同中转（Agents Relay）

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.9%2B-3776ab.svg)](#快速开始)
[![Node](https://img.shields.io/badge/Node-20%2B-339933.svg)](#快速开始)
[![Platform](https://img.shields.io/badge/Platform-Windows-0078d6.svg)](#快速开始)

高阶模型的网页版负责规划、审阅和验收，便宜的本地 CLI 负责在项目目录里动手；正文、附件、轮次交接由本工具自动中转。工具自身不调用任何模型 API：规划端用量走网页订阅，执行端走各自 CLI 额度，它只做协议校验、草稿、附件缓存、轮次状态机和本地记账。

## 界面样例

**泳道看板**：一个项目一条泳道，按待拆 / 待执行、执行中、待验收三段对齐；顶部汇总等你、在跑、排产、收口，需要你出手的项目进待办收件箱。故事卡（US）下挂切片卡（SL）。

<img src="docs/screenshots/board.png" width="100%" alt="泳道看板桌面端">

**任务详情**：当前轮次、草稿正文、附件和执行记录在同一页，手动 / 自动两档可随时切换；卡住或空转时可以原样重跑本轮。

<img src="docs/screenshots/task.png" width="760" alt="任务详情桌面端">

**手机同屏**：电脑和手机打开同一个地址，看到同一份状态。

<img src="docs/screenshots/mobile.png" width="330" alt="手机端看板">

**结算明细**：一个项目收口后，时间拆成执行、审阅、排队/等人，按故事列出耗时，附过程账和执行端记录。

<img src="docs/shots/settle-detail.png" width="100%" alt="单项目结算界面">

**历史结算**：库里全部项目的累计耗时与各项目对比，按执行端汇总，点开任一看明细。

<img src="docs/shots/settle-history.png" width="100%" alt="全部项目历史结算">

**结项报告**：项目验收通过后自动生成一页 Markdown——范围与交付、过程账、产物位置、遗留提醒，只写库里的事实。

<img src="docs/shots/report-card.png" width="100%" alt="看板内的结项报告">

## 解决什么问题

- 高阶模型网页版对话不计入 API 账单，适合做方案拆解、审代码和验收判断。
- 便宜 CLI 能读写目录、跑命令和测试，但自己定方案、自己验收，方向和质量都不稳。
- 手动在两个会话之间来回粘正文、传截图、交执行报告，一轮几十次很费时间，还容易漏段漏图。

本工具把这段搬运固定下来：读回规划端最新回复（含原 Markdown 和图片）生成投递草稿，把草稿正文和附件交给绑定的执行端，再把执行产物按原始字节收回带进下一轮审阅；工作流、轮次、时限和发送状态存在本地 SQLite，重启不丢，也不会偷偷重发。

## 一轮流程

```mermaid
flowchart TD
    G["写下目标：工作流 · 轮数 · 时限"] --> P["规划端网页：规划 / 审阅 / 验收"]
    P -->|"RELAY_CONTROL + RELAY_PROMPT"| R["中转工具：协议校验 · 草稿 · 附件缓存 · 状态机"]
    R -->|"草稿正文和附件写进 input/"| E["本地 CLI：在授权目录里执行"]
    E -->|"RELAY_RESULT + 产物落到 output/"| R
    R -->|"审阅草稿 + 按字节收回的附件"| P
    P -->|"ACCEPT"| D["验收通过 · 导出 ZIP"]
    P -->|"REWORK 下一轮"| R
    P -->|"PAUSE / STOP"| H["暂停 · 等人处理"]
```

手动模式只填好草稿和附件，发送键由人按；自动模式由工具替你投递、读回新回复并接下一轮。两档共用同一套协议、状态机和附件校验，差别只在谁按发送键。

## 功能

- **泳道看板**：一个项目一条泳道，三段对齐（待拆 / 待执行、执行中、待验收）；顶部汇总等你、在跑、排产、收口，待办按等待时间排序。故事（US）与切片（SL）两级卡片，执行中严格 1/1；设计批准和完成签收都要人工过，模型不能自己给自己放行；已完成的故事可归档、可恢复；整条项目可取消，没做完的卡全部收起、不再排队。轮到一条还没切片的故事时，先自动补一条整体交付切片，不会静默卡在"待拆"。
- **立项**：扫描本地项目，先收用户故事再出方案，校验后创建正式工作流并生成 US / SL 卡；立项时可选执行端（豆包 / Antigravity / OpenCode），收故事和之后跑切片都用所选的这一端，方案设计仍由规划端出；未启用的端会被拒。
- **任务交接**：草稿与附件逐件核对文件名；执行产物收回后进入审阅草稿；可只填入不发送，也可填完直接发。空转、被杀或交回的产物跟上一轮一模一样时，可把本轮工单原样重发一遍（换全新草稿目录，旧产物不会被当成新交付）；待核对、失败或等额度的任务点重试都会真重跑。任务页和耗时表可直接打开本轮固定的输出目录。
- **附件**：原始字节按哈希缓存，图片可预览；单条草稿最多 12 个、单个不超过 50 MiB；执行端交付目录每轮最多收回 4 个。动态证据交关键帧拼图，确需连续画面时给短视频（mp4 / webm / mov，超 20 MB 退回压缩）；GIF 规划端只读得到第一帧，不算动态证据。
- **结算与收口**：项目全部切片验收通过后自动生成结项报告（Markdown）：范围与交付表、返工 / 暂停 / 停止 / 额度等待等过程账、产物目录和遗留提醒，可重新生成或打开文件。结算界面把累计时间拆成执行、审阅、排队/等人，按故事列耗时；历史项目也能回看，按执行端汇总。
- **网页端**：电脑与手机同一份状态，局域网访问带密钥校验；任意一端操作，另一端很快同步；带深浅色主题切换。立项、日志、设置从顶栏弹窗进入。
- **异常兜底**：协议不合规自动回问重发；规划端回了正文却缺控制区时，按协议催一次。CLI 启动即认下会话 ID，不等结尾回执；存活只看进程是否还在，不靠"安静了多久"判死。执行端报额度耗尽时识别恢复时间，挂起到点自动接着跑，不当丢进程反复重跑烧配额；时限到了但进程还在跑，先自动宽限 30 分钟再交回人；网页投递锁在任务停掉后自动释放；连续失败、卡住或需要授权时转人工；回执丢失可补收本轮结果；状态不确定时保留待核对，不盲目重发。
- **崩溃看护**：`supervisor.py` 看住主进程，非正常退出 3 秒后自动拉起；硬崩溃和未捕获异常写进 `crash.log`。
- **记录导出**：执行记录、交接草稿、附件副本和 CLI 日志可打包成 ZIP。

## 已验证与未接入

| 端 | 类型 | 状态 |
| --- | --- | --- |
| 规划端 | ChatGPT 网页 | 已端到端验证（专用 Chrome 配置登录与投递） |
| 执行端 | 豆包 CLI | 已端到端验证（本机 2.38.4，会话续接与附件交接） |
| 执行端 | Antigravity CLI（agy） | 本机跑通单轮、续接、写文件、补收、会话列表与启动即认会话；不同 provider 的配额与网络行为未覆盖 |
| 执行端 | OpenCode CLI | 命令解析、会话列表 / 导出已实测；`run` 成功终态受本机网络与账号限制，未端到端验证 |
| 规划端 | Claude / Gemini / DeepSeek 网页 | 未接入，适配器位置预留 |
| 执行端 | Codex / Claude Code / DeepSeek Harness / Trae 等 | 未接入 |

新执行端接入前提有三样：稳定的会话标识、在指定目录里真实执行、文本与文件产物可以回收。协议、轮次状态机和交接目录不变，只换两端适配器，约定见 [ARCHITECTURE.md](ARCHITECTURE.md)。

## 快速开始

### 环境要求

- Windows
- Python 3.9+（带 Tk）
- Node.js 20+ 与本机 Chrome（网页投递用）

### 从源码运行

```bash
npm ci --ignore-scripts   # 安装 playwright-core
python app.py             # 默认启动网页端 0.0.0.0:8799
```

Windows 上也可双击 `Start-Relay.cmd`：由 `supervisor.py` 看护主进程，异常退出自动拉起，崩溃栈写到数据目录的 `crash.log`。

可选：`pip install pillow`，用于附件缩略图预览。

常用参数：

| 参数 | 说明 |
| --- | --- |
| `--data-dir <目录>` | 数据目录，默认 `%LOCALAPPDATA%\AIRelay` |
| `--web-port <端口>` | 网页端端口，默认 8799 |
| `--web-host <地址>` | 监听地址，只给自己用可填 `127.0.0.1` |
| `--no-web` | 关闭网页端 |
| `--ui web\|tk` | `web` 为默认网页端；`tk` 仅作旧窗口回退 |

### 绑定一次

1. 首次使用在专用 Chrome 窗口登录 ChatGPT；专用配置和日常浏览器分开。
2. 在「立项」填名称、项目目录、一句诉求和执行端，工具收故事、出方案后生成工作流。
3. 到「设置 → 执行端设置」选执行端、填 CLI 项目目录；会话 ID 留空时首轮开工后自动绑定，续接已有会话则手动粘贴。
4. 手机 / iPad 连同一 Wi-Fi，打开「设置 → 连接」里带 `k=` 密钥的地址；不在同一网络时走 Tailscale。

访问密钥存在数据目录的 `web-token.txt`，只认带 `k=` 的地址或首次访问后写入的 Cookie。

## 交接协议

控制区和正文区标签必须独占一行，工作流与任务标识由程序生成。

```text
[RELAY_CONTROL]
ACTION=EXECUTE
WORKFLOW_ID=<工作流编号>
TASK_ID=<任务编号>
ROUND=1
APPROVAL=NONE
[/RELAY_CONTROL]

[RELAY_PROMPT]
在授权工作区执行这一个任务。
[/RELAY_PROMPT]
```

规划端动作：`EXECUTE` / `REWORK` 带提示词和 `APPROVAL`；`ACCEPT` / `PAUSE` / `STOP` 只带控制区。执行端报告由 `[RELAY_RESULT]` 控制区（`STATUS=DONE|FAILED|BLOCKED`、`HUMAN=YES|NO`）和 `[RELAY_REPORT]` 正文区组成。程序只校验协议字段、标识和本地状态；会话身份和操作风险仍由人核对。

## 目录结构

```text
app.py                  入口与状态宿主，默认 --ui web
supervisor.py           看护主进程：非正常退出自动拉起，退出码写 crash.log
webui.py                本地网页端 HTTP 服务
web/index.html          网页端单页：看板 / 任务两视图，立项 / 日志 / 设置弹窗，结算弹窗
web/app.js              网页端交互与泳道看板、结算界面渲染
relay.py                协议解析、轮次状态机、SQLite、附件缓存、结项报告与结算账
relay_protocol.py       控制区 / 正文区标记与解析
runtime.py              规划端 / 执行端适配器注册表
adapters.py             PlannerAdapter / ExecutorAdapter 扩展接口
cli_dispatch.py         本地 CLI 子进程调度骨架（三端共用）
doubao_cli.py           豆包 CLI 适配器
opencode_cli.py         OpenCode CLI 适配器
antigravity_cli.py       Antigravity CLI 适配器
provisioning.py         立项流水线：收故事 → 出方案 → 落工作流（可选执行端）
project_scan.py         立项用只读项目扫描
setup_prompts.py        故事、设计、机器校验三份契约提示词
maintenance.py          暂存目录与未引用附件定期清理
chatgpt_web.py          调用 Node 侧网页投递脚本
chatgpt_web.cjs         Playwright 操作专用 Chrome：录入、附件、读取
test_relay.py           Python 协议、轮次、附件、报告与结算回归
test_provisioning.py    立项流水线回归
test_chatgpt_web.cjs    Node 网页投递与读取回归
ARCHITECTURE.md          多对话端、多 CLI 扩展约定
PROJECT_SETUP.md         立项流水线设计取舍
kanban-mockup.html      看板原型页
可行性验证.md             各阶段实测结论与未验证项
docs/screenshots/       看板、任务、手机端截图
docs/shots/              结算明细、历史结算、结项报告截图
```

## 测试

```bash
python -m unittest test_relay test_provisioning
node --test test_chatgpt_web.cjs
```

测试使用固定文本覆盖本地流程，不依赖真实账号。真实两端验收建议各建独立测试会话，按三轮短文本逐轮核对，并用导出 ZIP 对照附件哈希。

## 数据与清理

默认数据目录 `%LOCALAPPDATA%\AIRelay`：SQLite 记录、附件哈希缓存、CLI 交接目录、结项报告（`reports/`）、可导出 ZIP 和 `crash.log`。数据库、日志和导出文件可能包含任务内容，不要随意外传。

启动时清理一次，之后每 24 小时清理超过保留期且没有活动任务占用的暂存目录和未引用附件；默认保留 7 天，可用环境变量 `AI_RELAY_RETENTION_DAYS` 调整（最小 1 天）。被历史任务引用的附件不会自动删除。

## 许可

MIT，见 [LICENSE](LICENSE)。欢迎 Issue 与 PR；涉及远端会话的改动请附上两端人工核对步骤。

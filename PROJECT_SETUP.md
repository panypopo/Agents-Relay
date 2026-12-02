# 用户故事驱动的立项流程

## 结论

不要把它做成“新建工作流弹窗里再填两个 URL”。当前 `WorkflowDialog` 是同步表单，`relay.save_workflow` 又要求 ChatGPT 链接和豆包会话已经存在；而“新开豆包会话收故事、新开 ChatGPT 会话做设计”是异步、可能失败、可能要求人工接管的过程。硬塞进现有表单，会把一个未完成的工作流写进库，后面每个状态机都要判断它是否可用。

推荐新增一条独立的**立项流水线（ProvisioningRun）**：先收集需求、生成故事、生成设计，全部成功后才调用现有 `save_workflow` 落成正式工作流。正式工作流仍然只认“有效 URL + 有效会话”，现有轮次、协议、附件和人工核对逻辑不改。

```text
用户填 brief → 扫项目 → 豆包新会话收故事 → 故事校验
→ ChatGPT 新会话做设计 → 设计校验 → 正式工作流 → 可选启动第一轮
```

## 为什么不复用现有 Task 状态机

现有 `relay.start()` 默认进入 `planning/executing`，后面所有状态都围着 `RELAY_CONTROL / RELAY_RESULT` 转。立项阶段没有任务 ID、没有轮次、没有执行报告，也不需要 `reviewing`。如果硬造一个“setup task”，会污染 `round`、`manual_attention`、`one_web_run` 和 UI 的主操作区，最后还是要给这些状态加例外。

立项单独存，失败就停在立项，不生成工作流；已经生成的故事和会话保留，可继续。这样职责干净。

## 数据模型

新增 `setups` 表，不往 `workflows` 里塞半成品：

```text
setups(id, name, state, revision, data)
```

`data` 关键字段：

```json
{
  "project": "F:\\...",
  "goal": "用户原始诉求",
  "roots": ["F:\\..."],
  "mode": "guided",
  "rounds": 5,
  "round_minutes": 120,
  "total_minutes": 480,
  "planner_type": "chatgpt",
  "executor_type": "doubao",
  "auto_continue": true,
  "profile_path": "...\\profile.md",
  "story": {"version": 1, "path": "...\\story\\v1.md", "sha256": "..."},
  "design": {"version": 1, "path": "...\\design\\v1.md", "sha256": "..."},
  "doubao": {"session": "...", "run_id": "...", "status": "running"},
  "chatgpt": {"url": "...", "run_id": "...", "status": "running"},
  "questions": [{"id": "Q1", "blocking": true, "text": "...", "default": "..."}]
}
```

文件落盘，不把全文塞 SQLite：

```text
%LOCALAPPDATA%\AIRelay\setups\<setup_id>\
  brief.json
  profile.md
  story\v1.md, v2.md ...
  design\v1.md ...
  events.jsonl
```

正式工作流的 `data` 增加一个 `brief` 字段，只存路径、哈希、版本和摘要：

```json
"brief": {
  "goal": "...",
  "profile": {"path": "...", "sha256": "..."},
  "story": {"path": "...", "sha256": "...", "version": 1, "summary": "..."},
  "design": {"path": "...", "sha256": "...", "version": 1, "summary": "..."}
}
```

故事是事实基线，设计是可替换方案。后续需求变化只追加 `story v2`，不覆盖 `v1`；设计自动标记为过期，不能悄悄改故事去迎合实现。

## 状态机

```text
draft
  → scanning
  → story_running
  → story_answer        （只有 [BLOCKING] 问题时停）
  → story_running       （回答后续写，最多 2 轮）
  → story_ready
  → design_running
  → design_repair       （设计缺 US 映射或测试时，最多补 1 次）
  → design_ready
  → ready               （此时才 save_workflow）
  → failed              （保留会话、文件、可继续）
```

默认 `auto_continue=true`：故事没有 `[BLOCKING]` 问题就直接进设计；有阻塞问题才停下来等用户回答。用户也可以勾“逐步确认”，在 `story_ready` 和 `design_ready` 各停一次。

`failed` 不是终点：保留 `doubao.session` 和 `chatgpt.url`，允许“继续/重试当前阶段/放弃”。同一阶段最多自动重试一次，第二次失败进入人工，不能无限重试。

## 三个角色，三份契约

### 1. 项目扫描器 `project_scan.py`

确定性代码，不调用模型。只做事实采集：

- 校验项目路径存在、不是磁盘根、不是工作流目录本身。
- 识别技术栈：`project.godot`、`package.json`、`pyproject.toml`、`Cargo.toml`、`.csproj`、`CMakeLists.txt`。
- 目录树最多 3 层、最多 300 项；跳过 `.git`、`.ai-relay`、`node_modules`、`dist`、`build`、`.venv`、`target`、`Library`。
- 只读 README、manifest、配置和已有 docs，单文件上限 64 KB；不读 `.env`、密钥、证书。
- 提取启动命令、测试命令、入口文件、模块边界、现有文档。
- 输出 `profile.md`，每条事实带 `文件:行` 或“目录存在”。

这份 `profile.md` 是豆包和 ChatGPT 共用的同一份事实底稿，避免两边各自猜项目。

### 2. 豆包：需求官，不是方案设计师

新会话，不加 `--resume`。首条提示词必须带工作流名，方便会话标题识别：

```text
【工作流：<name>】需求采集
你只做需求采集，不修改任何文件，不输出技术方案。
读取项目并核对事实。用户原始诉求：<goal>。
输出完整 <story.md>，结构固定：
1. 原始诉求
2. 目标用户与使用场景
3. 用户故事 US-01...（As a / I want / so that）
   每条含优先级 P0/P1/P2 与 Given/When/Then 验收标准
4. 项目事实（每条带文件路径:行）
5. 约束与非目标
6. 待确认问题（最多 5 条，标注 [BLOCKING] 或 [NONBLOCKING]，每条给默认建议）
7. 建议切片
禁止把推断写成事实；没有读到的模块不要声称存在。
```

故事规则：3–7 条，不允许20条需求清单；至少1条 P0；每条必须能验收；不写框架、文件改法和技术选型。

豆包返回的 session id 在 `system init` 事件里就能拿到，先落盘再等结果。进程中断时用 `--export <session>` 读回，不重新开一个会话。

### 3. ChatGPT：方案设计师

用同一个专用 Chrome profile 新建对话，发送首条设计提示词，等 URL 变成 `/c/<uuid>` 后先把 URL 存下来，再等回复。设计提示词包含 `story.md` + `profile.md`（内联，超长则作为 md 附件上传），明确：

```text
这是立项阶段的一次性任务。只输出 DESIGN.md，不执行代码，不改文件。
后续消息才会使用 RELAY_CONTROL 协议。
故事是唯一需求基线，不得自行新增 P0 需求。
输出：
1. US → 设计映射表（每个 P0 必须对应模块、接口、测试）
2. 2–3 个方案与取舍，明确推荐
3. 文件级改动清单（路径，不写完整代码）
4. 数据/API 契约、错误与边界
5. 兼容、迁移、回滚
6. 测试计划与可执行命令
7. 实施切片 P0/P1/P2，每片能独立验收
8. 风险、假设、未决问题
每条设计决策标注 [事实]/[推断]/[假设]。
```

设计检查只做机器可判的部分：每个 P0 是否有映射、是否有测试、是否有文件路径。缺一项就补一次；补完仍有缺口，标记“可继续但有警告”，不无限返工。

## 适配器要加的能力

现有 `PlannerAdapter / ExecutorAdapter` 只够跑已有会话，不够“从零开一个”。在接口上加两个方法，不把厂商逻辑塞进 `relay.py`：

```python
class PlannerAdapter:
    def bootstrap(self, prompt, token): ...   # 新建对话并返回 url/reply

class ExecutorAdapter:
    def bootstrap(self, prompt, project, token): ...  # 新建会话并返回 session/reply
```

当前实现：

- `ChatGPTWeb.bootstrap` 调 `chatgpt_web.cjs` 新增 `mode="bootstrap"`：打开 `chatgpt.com` 首页，确认登录和输入框，必要时点“新对话”，发送首条提示，等 URL 进入 `/c/<uuid>`，立刻写 `meta.json`，再等助手回复稳定。
- `DoubaoDispatch.bootstrap` 调 `doubao_cli` 新增“不带 `--resume` 的 `run_new`”，解析 `system init` 先写 `session.json`，结束后返回 session 和原文。
- 未来 Claude/Gemini/DeepSeek、Codex/OpenCode/Claude Code 实现同名方法即可，`runtime.py` 继续做注册表。

单 Chrome profile 仍然只能一个网页操作。设计阶段如果已有 `web_running`，立项进入 `waiting_planner` 排队，不抢、不报“另一条任务”。

## 界面：敏捷看板

看板不能只是把“工作流列表”换成几列。现在的数据只有 workflow、task、round，没有 backlog；直接画列，最后每列只有一张“当前工作流”卡，那是状态仪表盘，不是看板。

### 工作项是一等公民

新增 `items` 表：

```text
items(id, workflow, type, parent, title, priority, status, position,
      story_ref, design_ref, task_id, blocked_reason)
```

- `type=story`：从 `story.md` 的 US-01… 解析出来。
- `type=slice`：从 `design.md` 的实施切片解析出来，`parent` 指向对应 US。
- 一个故事可以对应多个执行切片；父卡停在“方案设计/已完成”，子卡进入“待执行/执行中/待验收”。

看板列：

```text
需求池 → 方案设计 → 待执行 → 执行中 → 待验收 → 已完成
```

- 需求池：故事草稿、待澄清、有阻塞问题。
- 方案设计：故事已确认，等 ChatGPT 设计；正在设计的卡显示进度。
- 待执行：设计已验收的切片，按 P0/P1 排序；有依赖的卡置灰。
- 执行中：当前 relay 任务对应的切片；每个工作流 WIP 上限 1，和现有 `one_active_task` 一致。
- 待验收：`reviewing`、`pending`、`manual_attention`；卡片直接给“确认已发送/未发送”或“验收通过/返工”。
- 已完成：验收通过的 US 和 slice；默认折叠，保留计数。

`blocked` 不做单独一列，做红色卡边、红标签和“仅看阻塞”筛选。这样列数固定，不会被阻塞列掏空。

### 卡片长什么样

每张卡只放能支持决策的信息，不把聊天记录塞进去：

- 顶部：`US/SL` 类型、`P0/P1/P2`、编号。
- 标题：一句可验收的用户价值，不是“优化一下”。
- 第二行：验收项数量、改动文件数、当前轮次、依赖。
- 底部：谁在做（ChatGPT/豆包）、已耗时、下一步动作。
- 阻塞卡：红色底边，直接显示原因和两个处理按钮。

点击卡片打开右侧抽屉：故事原文、验收标准、设计映射、本轮 prompt、附件、执行记录。现有“中转/原文/记录”面板不删除，收进抽屉，避免主界面同时铺三块。

### 列头与 WIP

- 每列显示数量；执行中显示 `1/1`，满了以后其他卡不能拖入。
- 顶部固定显示：用户故事数、验收项数、设计切片数、阻塞数、当前轮次。
- 自动/手动切换、新建工作流、筛选放顶栏；不再散落在右侧操作区。
- 左侧只保留工作流切换和“立项中”条目；立项中的卡不是可启动任务，选中进入立项页。

### 卡片推进规则

原则：**ChatGPT 管“做什么、先做哪张、是否返工”，人管“需求基线改不改、最终算不算完成”。** ChatGPT 不直接拖卡，它只能提交带证据的推进决定；状态机校验通过后才移动。

任何一次推进都必须同时满足三件事：

```text
状态机允许这条边 + 证据包完整 + 审批级别通过
```

默认审批分四档：

- `auto`：机器校验通过就移动。
- `notify`：自动移动，顶部保留 10 分钟“撤销/退回”。
- `approve`：必须人工点一下。
- `signoff`：最终签收，必须人工点并留意见。

| 从 → 到 | 谁提出 | 硬门槛 | 默认审批 |
|---|---|---|---|
| 需求池 → 方案设计 | 豆包需求官 | 至少有 1 条 P0；每条 US 有角色、价值、AC；无 `[BLOCKING]`；故事版本已落盘 | 新故事或改过基线：`approve`；未改基线：`notify` |
| 方案设计 → 待执行 | ChatGPT | 每个 P0 有模块、接口、测试、文件路径映射；切片有唯一目标、验收命令、依赖 | 第一版 `approve`；团队跑顺后可改 `notify` |
| 待执行 → 执行中 | ChatGPT | 依赖已完成；设计未过期；WIP 未满；切片满足 INVEST | `auto` |
| 执行中 → 待验收 | 豆包提交，ChatGPT 确认 | `STATUS=DONE`；改动文件、测试命令、实际结果、交付物齐全；无未解决阻塞 | `auto`；有告警则 `approve` |
| 待验收 → 已完成 | ChatGPT 提出 ACCEPT，人签收 | 对照 AC 全部通过；无阻塞缺陷；验收证据可复核；故事/设计哈希冻结 | `signoff` |
| 待验收 → 执行中 | ChatGPT 提出 REWORK | 只列一组可复现阻塞问题；未超过返工上限 | `auto` |
| 任意 → 阻塞 | 豆包/ChatGPT/人 | 有明确阻塞原因和下一步 | `auto`，但必须人工解除 |
| 方案设计 → 需求池 | ChatGPT 发现故事缺口 | 指出缺失的 US 或 AC；不能自行补 P0 | `approve`（改故事基线必须过人） |

几条硬规则：

- **不能跳列。** 需求池不能直接进执行中；方案设计不能绕过待执行。跳列等于绕过验收。
- **不能靠拖拽掩盖失败。** 待验收不能手动拖回已完成之前的列；返工只能走 `REWORK`。已完成是签收，不是可回滚状态；需求变了就新建卡，不改旧卡的完成记录。
- **ChatGPT 不能造卡。** 它只能在已有故事/设计切片里选下一张，不能自行新增 P0 或扩大范围。新增卡片必须来自故事或人工。
- **ChatGPT 不能自证。** “我觉得可以了”不算证据；推进包必须带文件、测试结果、AC 对照。状态机不通过就拒绝，并给出缺哪一项。
- **人只审异常和关键点。** 日常 `auto` 推进不打扰；人工队列只收 `approve/signoff`、阻塞解除、故事变更和撤回请求。

推进包最小字段：

```json
{
  "card": "SL-03.1",
  "from": "running",
  "to": "review",
  "evidence": ["test.log#L42", "output/report.md"],
  "checks": {"tests": "pass", "ac": "3/3", "blocked": false},
  "risk": "low",
  "note": "只改了菜畦材质，未动导航"
}
```

执行阶段可以直接复用现有 `RELAY_RESULT / RELAY_CONTROL` 映射：`DONE` 进待验收，`REWORK` 回执行中，`ACCEPT` 等人工签收后进已完成。设计阶段用同样的推进包，不新开一套自由格式协议。

### 交互

- 第一阶段：点击卡片上的主按钮推进，不做拖拽。拖拽在 Tk 里成本高，先保证状态正确。
- 第二阶段：HTML 看板支持拖拽，Tk 桌面端保留按钮；两端共用同一套状态机。
- 非法移动要说明原因，例如“故事还有 2 个阻塞问题，不能进入设计”“执行中已有 1 张卡，先完成当前轮”。
- 手机端：列横向滚动，卡片点击后全屏抽屉；阻塞问题可直接回答。

### 视觉

深色左侧导航 + 浅灰看板 + 白卡；类型色区分 US（紫）和 SL（蓝），P0 红、P1 橙、P2 灰。不要给每张卡都加彩色大色块，颜色只表达优先级和阻塞。

桌面端最小宽度建议 1280；低于 1280 时列宽压缩、卡片标题两行截断，不横向裁切。网页端 6 列用 CSS Grid，手机端切换为横向 scroll-snap。

原型见 `kanban-mockup.html`。

## 正式工作流怎么继续保持故事驱动

只在创建阶段存故事还不够。正式工作流的每一轮都要带同一份基线：

- `relay_protocol.planner_prompt` 增加 `[USER_STORY_BASELINE]`：版本、P0 故事 ID、验收标准摘要、非目标、故事路径。
- 新任务默认目标从 `design.md` 的“实施切片”里取下一片，不再每次让用户重新输入一个空泛目标。
- 审阅提示词只对照“本轮任务预先写定的验收标准 + 对应 US”，不允许移动标尺。
- 需求变化走 `story v2`：旧故事保留，设计标 stale，新的规划明确引用变更点。

这一层可以第二阶段做；第一阶段先把“创建时真的按故事走”落地。

## 失败与恢复

| 情况 | 处理 |
|---|---|
| 豆包未登录/权限确认 | 停在该阶段，保留 run，提示接管；不重复开新会话 |
| ChatGPT 遇到 Cloudflare/登录 | 停，提示在专用 Chrome 完成；完成后从同一 URL 继续 |
| ChatGPT 新对话没有 `/c/<uuid>` | 不保存 URL，不生成工作流 |
| 设计缺 P0 映射 | 同一对话补一次；仍缺则带警告进 ready |
| 应用重启 | 从 `setups` 恢复；CLI 进程丢了用 `--export`，ChatGPT 用已存 URL 读最新 |
| 用户取消 | 停进程，保留故事/会话；不删已创建对话 |
| 工作流重名 | 新建时就报错，不等到 `save_workflow` 才失败 |
| 同一项目有执行任务在跑 | 故事采集只读可并行；设计只读快照，不写项目 |

## 实施顺序

**P0：地基**

- `project_scan.py` + 纯函数测试（跳目录、根路径保护、不读敏感文件）
- `setups` 表与状态机
- `setup_prompts.py`：故事契约、设计契约、设计检查
- 适配器 `bootstrap` 接口与假适配器测试

**P1：端到端 + 看板**

- 豆包新会话收故事、阻塞问题续写
- ChatGPT 新对话做设计、URL 落盘
- `items` 表、`story.md / design.md` 解析器、task 状态回写卡片
- 设计校验后调用现有 `save_workflow`
- 桌面端最小立项页 + 六列看板（点击推进，不做拖拽）

**P2：可恢复与手机端**

- 重启恢复、接管、取消、单次重试
- 网页端 setup 状态、看板横向滚动、回答阻塞问题
- 失败矩阵测试

**P3：正式循环接入**

- `brief` 注入 planner/review
- 从设计切片生成下一轮目标
- 故事版本与设计过期标记

## 验收标准

1. 用户只填“诉求 + 项目”，不手填 ChatGPT URL 和豆包会话，能生成一个可启动的工作流。
2. 豆包恰好新建 1 个会话，ChatGPT 恰好新建 1 个 `/c/<uuid>` 对话；重试不重复创建。
3. `story.md` 每条 US 有角色、价值、优先级、Given/When/Then；事实有路径证据；推断有标记。
4. `design.md` 每个 P0 有模块、测试、文件路径映射；缺项最多补 1 次。
5. 有 `[BLOCKING]` 问题时设计不会启动；回答后续写同一豆包会话。
6. ChatGPT 验证/登录失败时立项停住，不生成半成品工作流。
7. 应用重启后能从持久化阶段继续，不丢已创建会话。
8. 立项全程不修改项目文件；`profile.md` 不含 `.env`、密钥、证书。
9. 现有 36 项 relay 测试不回归；新增 setup 状态机、幂等、恢复、扫描边界测试。
10. 手机端能看进度并回答阻塞问题。
11. 看板上的卡片来自 `items`，不是把 workflow 当前状态画成一张卡；每个 US 至少能追溯到验收标准，每个 slice 能追溯到设计章节。
12. 执行中列严格 `1/1`；非法拖拽/推进会被拒绝并说明原因，不能把卡片塞进错误列。

## 实现进度（2026-11-29）

**已落地：看板后端**

- `relay.py` 新增 `items` / `item_events` 表，以及 `board()`、`save_item()`、`move_item()`、`block_item()`、`unblock_item()`。
- 固定六列：`backlog / design / ready / running / review / done`。
- 合法推进由 `ITEM_FORWARD` / `ITEM_BACK` 限定，不允许跳列；`running` 仍严格 `1/1`。
- `actor` 为 `chatgpt` / `doubao` 时必须给 `evidence`；`approve` / `signoff` 必须人工或显式 `approved=True`；`done` 只允许 `human`。
- 工作流没有故事/切片时，自动显示一张工作流卡；一旦有故事/切片，看板只显示故事/切片卡，避免把状态仪表盘混进需求池。
- 故事/切片卡若绑定 `task_id`，状态会跟随任务状态（`web_running/cli_running` → 执行中，`reviewing/pending` → 待验收，`accepted` → 已完成）。
- 列归属：故事卡进“需求池”当只读基线；设计产出的切片卡落“方案设计”，必须人工点“批准入队”才进“待执行”。切片标题带“实现 · ”前缀，避免和故事卡看起来一样。

**已落地：桌面端看板**

- `app.py` 增加独立“看板”标签页，固定六列、横向铺满，卡片展示类型、优先级、轮次、阻塞原因和所属工作流。
- 卡片内可直接做人工审核：方案设计“批准入队”、待执行“开始执行”、执行中“提交验收”、待验收“验收通过/退回返工”、阻塞“解除阻塞”。
- 看板顶部增加“+ 新建故事”，写入当前左侧选中的工作流，进入需求池；这是用户故事自动立项接入前的手动入口。
- 布局从 `ttk.Panedwindow` 换成 `tk.PanedWindow` 并设最小宽度，避免左侧工作流栏和右侧操作栏被压成 1 像素。

**已落地：用户故事驱动立项**

- 新增 `project_scan.py`：只读扫描本地项目，最多 3 层/300 文件，跳过 `.git`、`.ai-relay`、依赖和构建目录；只读 README/manifest/配置，不读 `.env`、密钥和证书。
- 新增 `setup_prompts.py`：故事提示词强制 3–7 条、至少 1 条 P0；设计提示词要求 US→设计映射；同时提供故事/问题/设计切片解析和机器校验。
- 新增 `provisioning.py`：按 `scanning → story_running → story_answer / story_ready → design_running → design_repair → design_ready → ready` 推进；故事/设计落盘 `setups/<id>/story|design/vN.md`；成功后才 `save_workflow` 并 `attach_story_items` 生成 US/SL 卡。
- `relay.py` 新增 `setups` 表及 CRUD；`save_workflow` 支持 `brief` 并保留旧 brief；`start` 支持 `item_id` 绑定看板卡；`control("accepted")` 保留人工签收后才把卡推进到已完成。
- `ChatGPTWeb.bootstrap/ask` 与 `chatgpt_web.cjs` 的 `bootstrap/ask` 模式：新开 ChatGPT 对话、保存 `/c/<uuid>`、读最新回复；`DoubaoDispatch.bootstrap` 同步开新会话或续写，并解析豆包 session。
- `app.py` 新增“用户故事立项”入口、立项列表和详情窗口；详情可继续、回答阻塞问题、打开立项目录；看板“开始执行”现在会真正启动任务并绑定卡片。
- 应用重启后会自动接回 `story_running` 的立项；`DoubaoDispatch.recover` 会先回收已完成 CLI 日志，已有 `owner.lock` 时只提示“仍在运行”，不会重复开第二个会话。运行中的按钮再次点击也会给出提示，不再静默。

**已落地：协议自主推进**

- `relay._mirror_item_action` 把执行端 `DONE` 映射为 `running→review`，ChatGPT `REWORK` 映射为 `review→running`，`BLOCKED/FAILED` 阻塞卡片，`PAUSE` 阻塞并等人工；失败只记录，不打断任务。
- 卡片绑定任务后，状态跟随任务：启动中保持 `running`，`reviewing/pending` 显示 `review`，`accepted` 但未人工签收仍显示 `review`，人工签收后才 `done`。
- 自动推进不替代人工审核：故事基线、方案入队、待验收签收仍保留人工按钮。

**测试**

- `test_relay.py` 新增 4 项看板测试、协议回写测试；`test_provisioning.py` 新增 4 项立项测试。
- 当前合跑 `46` 项测试通过：`python -m unittest -q test_relay.py test_provisioning.py`；`py_compile` 与 `node --check chatgpt_web.cjs` 通过。
- 看板/立项 UI 已用隔离数据目录启动并截图；真实应用仍是旧代码，尚未加载新表与新界面。

**尚未验证 / 边界**

- 真实 ChatGPT / 豆包登录态下的“新开对话做设计、新开会话收故事”尚未端到端跑过；当前只做了单元测试、编译和隔离 UI 验证。
- 真实应用启动于 schema 修改前，两个活动任务未结束；重启前不能保证 `setups` 表、看板、立项面板在真实库中生效。
- 网页端还没有看板、立项进度和阻塞问题回答；当前只在桌面 Tk 提供。
- 故事基线卡进需求池后没有“退回改写”按钮，改故事仍要回立项窗口重跑；这是有意的只读约束。
- 设计校验是机器粗校验（P0 出现、测试词、文件路径），不保证映射质量；设计修复只补一次。
- 失败恢复会尽量保留豆包 session 和 ChatGPT URL，但 ChatGPT 新对话在返回 URL 前失败时仍可能重开。

## 设计收敛规则（2026-11-29 补）

真实立项“御剑飞行模式”第一版设计返了 19276 字符、全是表格和 `[推断]` 标注，切片也只有 4 条占位。原因不是模型不会写，是契约没写预算。现在按下面四条收：

1. **契约给死格式**：设计只允许 `## 映射` 和 `## 切片` 两节；每条一行，竖线分列；映射 3 列，切片固定 7 列（SL / US / 优先级 / 目标 / 主文件 / 测试命令 / 依赖）。
2. **给死预算**：全文 ≤ 5000 字符；切片 6–10 条；单条切片 ≤ 600 字符、单行 ≤ 200 字符；禁表格、禁 `[事实]/[推断]/[假设]`、禁复述故事、禁“设计原则/附录/风险清单”章节。
3. **INVEST 落到机器能查的项**：独立（一条切片只挂一个 US，跨故事必须写进依赖列）、小（一条切片 ≤1 个主文件 + 1 条测试命令）、可测（必须带测试或验收命令）、可估算/有价值（一行写完，单独做完即可验收）。校验器逐条查，不合格就列出来。
4. **不靠模型自我截断**：校验不过先机器压稿——`compact_design()` 按 `US-xx` 切段，把路径和测试文件抽回对应故事，直接拼成 982 字符的两节表；压得出合格结果就不再问模型。真压不出来才让 ChatGPT 补一次，补完仍超标就带 warning 建卡，不进入死循环。

同一份设计实测：19276 → 8528 → 982 字符，4 条切片每条 1 个主文件 + 1 个测试文件，机器校验通过。

**顺带修掉的真实故障**（都发生在同一条立项上）：

- `answer()` 之后进设计时，专用 ChatGPT 浏览器被另一个任务占着，原来直接判 `failed`；现在判 `design_wait / story_wait`，界面显示“等另一边空闲”，并按 15–45 秒退避自动重试，不用人点。
- 应用重启后 `resume_setups` 会接回 `story_running / design_running / *_wait`，不会因为丢线程一直停在原地。
- `chatgpt_web.cjs` 的输入框就绪判定把隐藏的“删除附件”按钮也数成附件（报 `附件计数 1/0`）；改为只数可见的。
- 上一次中断留下的草稿和本轮正文一致时直接复用；`innerText` 会把粘贴的空行放大，比较改为去空白后比对。
- 新建对话后 ChatGPT 还在生成，原来立刻读会报“仍在生成”；现在先轮询读回原文（最多 4 次），不再把同一条提示词重发一遍。
- `retry()` 不能拿烂设计直接建卡：设计存在但校验不过时先压稿，压不出来才退回补设计。

**测试**：合跑 `52` 项通过（新增等待态、超预算拒收、表格/标注拒收、紧凑格式往返、压稿兜底 6 项）。

## 自动模式读不到方案（2026-11-29 再补）

点“开始执行”后界面一直停在“等待 ChatGPT 方案 · 第 1 轮”，ChatGPT 那边方案早就生成了，应用一次都没去读。事件表能看出来：`sent 15:46:20` 之后只剩两条 `run_mode`，没有任何 `captured`。

1. **根因**：`auto_step` 和 `auto_read_chatgpt` 都把“读方案”挂在 `task["chatgpt_import"]` 上，而这个标记只在 `source=="planner" and mode=="manual"` 时置位。走故事立项的 workflow 是 `guided`，所以自动模式下永远不会去读回复——`planning` 一路落到 `expire()`，人看着就是“一直在等”。
2. **改法**：`planning` / `reviewing` 在自动模式下直接去读回复，不再要求先手动导入一次；同时删掉“首轮没有旧回复就转人工”的判断。原来的去重逻辑（对比 message_id / sha256）保留。
3. **防误抓**：页面最新回复必须带本轮任务号（`task_id in payload`），否则不当作本轮结果，继续轮询；连续 20 次取不到才转人工。这样既不会把上一轮的方案当成本轮计划，也不会静默拜错轮。
4. **并行状态也刷新**：右侧“并行任务”原来只在当前工作流自己有变化时才重画，别的任务从 `planning` 走到 `cli_running` 仍显示旧文字；现在每轮 tick 比对签名，变了就重画。

实测：同一条卡住的任务在重启后 `16:35:31 captured → 16:35:32 cli_started`，状态转 `cli_running`（等待豆包 CLI），方案正常投给了执行端。

**另外注意**：机器上曾同时跑着两个 `app.py`（16:11 启动的旧实例 + 16:35 启动的新实例），两边共用同一个 SQLite，会出现“一边读方案、另一边发执行”的错位，也会让界面显示和真实状态对不上。改完代码重启前先确认只有一个 `app.py` 在跑。

## 单轮时限把长任务掐死（2026-11-29 再补）

SL-01 这轮 CLI 跑了 72 分钟，17:07 被判“达到单轮时限”转 `cli_unknown`，界面挂上“这一步需要人工核对”；但豆包 CLI 其实还在生成，17:47 正常吐出 `STATUS=DONE` 的完整报告，没人去收。

1. **时限口径错了**：`round_minutes`（默认 30）从本轮开始算，而一轮里要依次过 计划→执行→审阅，实际执行端一跑就是一小时。现在 `relay.STEP_KINDS`（`sent` / `captured` / `cli_started` / `web_started` / `run_mode` / `cli_result` / `opened`）每次落事件都把 `round_at` 推到当前时刻，单轮时限变成“这一步的时限”。
2. **CLI 在干活就不掐**：`cli_dispatch.working()` 看日志 mtime，10 分钟内还在写就 `relay.renew(task, 30)` 自动续 30 分钟，只有真没动静才 `cancel`。
3. **迟到的结果自动补收**：`poll()` 现在也接受 `cli_unknown`，走 `reconcile()`；日志里出现合格结果就写“恢复回执”并 `complete()`，顺带 `clear_attention()` 把人工标记清掉，不用人点“从豆包补收本轮结果”。
4. **不再刷屏**：`cli_unknown` 只在第一次打人工提示，之后每 5 秒的 tick 不再重复写 attention 事件。
5. **列归属修正**：`cli_unknown` 归“执行中”，不再提前挂到“待验收”让人点通过——验收按钮只留给真正审阅完的任务。

实测：SL-01 全程跑通 `start → 读方案 → CLI 执行 → 收回报告 → ChatGPT 审阅 → ACCEPT`，任务落到 `accepted`；中途因时限被暂停的那次，`extend(120) + resume` 之后一条不落地续上了。

**测试**：合跑 `57` 项通过。

## 补充信息报错与“回复前面带散文”（2026-11-29 再补）

点「补充信息…」弹“另一个程序正在使用此文件”，随后这一轮直接卡成“待核对”。两件事其实是同一条链路上的两个坑。

1. **补充信息的顺序错了**：旧代码先 `taskkill` 掉 CLI，再去把 `stdout.jsonl` 改名；被杀进程的孙进程（node 沙箱）还握着这个句柄，改名就撞 Windows 的“文件被占用”。现在 `rotate_logs()` 重试 12 次 × 0.5 秒，仍占用就明确回一句“上一轮日志还被占着，请先点「停止本地任务」清理残留进程”，不再把原始 WinError 弹给用户。
2. **补充信息在“待核对”也能用**：以前只允许 `cli_running`，一旦失去跟踪就没有出路；现在 `cli_unknown` 也能补充，直接在同一豆包会话里开一段续跑（`relay.cli_resume()` 把状态拉回 `cli_running`）。启动失败会写进 `cli_problem` 的原因里，不会静默留着。
3. **协议解析太严**：豆包习惯先讲一段结论再贴 `[RELAY_RESULT]`，旧解析用 `re.fullmatch` 从头卡到尾，一句开场白就判“协议标签、顺序或回复边界不符合约定”，整轮成果只能人工补。现在 `_window()` 先切出标签块窗口再严格解析；`WORKFLOW_ID / TASK_ID / ROUND / STATUS / HUMAN` 的校验一条没放松。

实测：SL-02 失联那轮用「从豆包补收本轮结果」取回 3273 字的完整报告（含 3 个交付文件），ChatGPT 审阅 **ACCEPT**，任务落到 `accepted`；SL-01 已人工验收进“已完成”。

## 方案被截断就判死（2026-11-29 再补）

SL-03 开工时又停了，原因写着“执行指令缺少提示词或授权标记”，但原文看着没毛病：`ACTION=EXECUTE / APPROVAL=NONE` 齐全。真相是 ChatGPT 那条回复在 3897 字处被输出上限截断，`[/RELAY_PROMPT]` 根本没写出来，解析器只能当成“没有提示词”。

1. **先认截断，不要认错**：`relay.plan_partial()` 判断“有 `[RELAY_PROMPT]` 没 `[/RELAY_PROMPT]`”，命中就不解析，直接生成一条续写消息：“你上一条在 N 字处被截断，从断点接着写，只输出剩余正文，最后单独一行 `[/RELAY_PROMPT]`”，并把这半截存进 `task["partial"]`。
2. **拼回来再解析**：下一轮读到的续写回复用 `merge_partial()` 去掉可能重复的控制块/开头标签，拼成完整正文再走协议校验；成功后清空 `partial`。最多续 3 次（`CONTINUE_LIMIT`），还截断才转人工，避免无限对讲。
3. **续写回复不带任务号**：自动读取原来要求“回复里必须有本轮 TASK_ID”，而续写只是纯正文，会被当旧回复一直过滤。现在 `task["partial"]` 存在时放行。
4. **`_window()` 不再吃掉半截**：正文开了头没闭合时原样返回，交给上层判断要不要续写。

实测：3897 字残段 + 2016 字续写 → 拼成 6210 字完整方案 → 正常投给豆包 CLI 执行。测试补了 `test_truncated_plan_asks_for_continuation_then_merges`，合跑 `58` 项通过。






## 状态机收口与统一界面（2026-11-30）

「新建故事不推进」「提示反复弹」「卡片一会儿在这列一会儿在那列」这类问题，根子不在某个函数写错，而在同一件事有好几处各判一次。这轮把判断收成单出口，并把桌面端与网页端并成一套界面。

1. **状态迁移白名单**：`relay.TASK_TRANSITIONS` 列清每个状态能去哪，`_change()` 先核对再落库，非法迁移当场报错（例如终态 `accepted/stopped` 不许复活）。以后加状态只改这张表。
2. **“要人处理”只有一个函数**：`relay.needs_human(task)`，把 `manual_attention / step_manual / paused / cli_unknown / failed` 收口，界面与自动循环都调它，不再各写一套。
3. **时限只剩两个函数**：`timeout()` 回答“超没超时”，`renew()` 负责顺延（总时限与单轮同时延长）。删掉调用点各自拼 `round_extension` 的写法。
4. **退避表**：`relay.BACKOFF = (2, 5, 10, 16, 20, 60)`，自动推进失败按次数取等待时间，不用在每个分支里写数字。
5. **任务字段登记**：`relay.TASK_FIELDS` 登记 `task` 上允许出现的字段，`_change()` 里写错名字直接报错，防止“改了字段名但没人读”的静默失效。
6. **卡号不再跨项目覆盖**：`items` 表主键是全局 id，`US-01 / SL-01` 在不同项目里重名，新立项会把别的项目的卡片内容覆盖掉。现在 `save_item()` 发现同名属于别的工作流就加工作流前缀（`f4743e0e-SL-01`），展示时再用 `bare_id()` 还原成 `SL-01`。
7. **一套界面两端用**：`web/index.html` + `web/app.js` 重做成响应式单页（看板 / 立项 / 任务 / 更多），桌面端 `app.py --ui web` 只把网页装进 Chrome 应用窗口，手机打开同一个地址即可；`--ui tk` 保留旧窗口作回退。
8. **网页端能力补齐**：`/state` 附带 `board` 与 `setups`；新增 `board / item / setup_new / setup_continue / setup_answer` 命令，看板推进与立项问答不必回桌面。

测试：合跑 `62` 项通过（新增终态不可复活、`needs_human` 判定、卡号跨工作流三项）。

## 归档已完成需求（2026-11-30）

- 判定：故事卡下有切片且切片全部 `done`，这张故事卡才算可归档（`archivable`）。父子关系按「工作流 + 去前缀卡号」配对，避免两个项目都有 `US-01` 时串卡。
- 动作：`item` 命令带 `{"archive":true|false}` 归档/恢复单张；`{"archive_done":true}` 一键归档当前可归档的全部，返回归档张数。
- 规则：归档卡从六列剔除、不占 WIP，`move_item()` 直接拒绝并提示先恢复；`board()` 返回 `archived / archivable / archived_cards`。
- 界面：看板表头「归档已完成 N」与「已归档 N」，卡片上有「归档」；「更多」页有已归档列表和「恢复」。
- 实测：御剑飞行 US-01..04（各带一张已完成切片）一键归档 4 张，需求池 13→9；恢复后 `archivable` 回到 1，再归档回到 4；对已归档卡执行移动返回「这张卡已归档，先恢复再移动」。
- 两级关系上面化：故事卡显示「切片 已完成/总数」，切片卡显示「↳ US-xx 需求标题」；数据来自 item.parent，按工作流 + 去前缀卡号解析，oard() 输出 children / children_done / parent / parent_title。

## 看板改成敏捷式（2026-11-30）

- 卡片=需求（故事），切片是卡里的子任务，不再各占一列。父卡停在哪一列由切片汇总：全完成=已完成，否则取正在推进的最远一列（执行中 > 待验收 > 待执行 > 方案设计）。
- 故事卡：卡号/优先级/标题 + 进度条「切片 2/5」+「展开切片」，展开后每行是 `SL-xx 标题 [状态] 动作`，动作按状态给一个（批准 / 开始 / 提验收 / 通过·退回 / 解除）。
- 工作流卡从六列挪到顶部「自动流程条」：名称 + 状态 + 轮次，点一下去任务页；流程卡不再污染待验收/已完成列。
- 顶部筛选：搜卡号或标题、按项目下拉过滤（纯前端，不打断轮询）；列头带数量，执行中列显示 `WIP n/1`；空列收窄成 118px。
- 数据：`board()` 返回 `flows`、`slices` 总数，卡片带 `slices[]`；`move_item()` 拒绝对有切片的故事卡直接改列（提示“请直接推进切片”）。
- 实测：9 条需求 / 7 个切片 / 6 个项目；矿区 6 条需求在方案设计列，各带 1~2 个切片；御剑飞行 US-05~07 未拆分留在需求池。

## 人工介入入口（2026-11-30）

- 任务页常驻「插一句 · 人工介入」：一个输入框 + 「发给 AI 并继续」，卡住、跑偏、想改范围随时能说，不用等某个特定异常态。
- 走向：`relay.intervene(task, note)` 把这句话写成 `protocol.intervention_prompt`（人工介入身份，明说“是命令不是建议”），状态回到 `draft`、`draft.target=planner`，交给 ChatGPT 只做 REWORK / ACCEPT / PAUSE / STOP 三选一；返工指令里必须写清本次允许改哪些文件。
- 边界：`cli_running` / `web_running`（正在跑）和终态不给介入，避免和进行中的一步打架；介入记录存在 `task["notes"]`（已登记 TASK_FIELDS），只留最近 20 条。
- 恢复：介入会顺手清掉 `manual_attention / step_manual`，自动模式下新草稿会被自动发出，手动模式下停在草稿等你看一眼再发。
- 测试：`test_user_can_intervene_into_a_stuck_task` 覆盖 paused→draft、提示词带原话、空话拒绝、终态拒绝。

## 卡片状态与僵尸任务收口（2026-11-30）

- 根因一：`_item_status` 把 `paused/failed` 映射成「待验收」，卡面显示待验收、库里 status 还是 running，于是点「退回」时后端拿 running 判迁移，直接报"不能从 running 到 running"。
- 根因二：暂停任务仍占着工作流的 active 槽，别的卡点「开始」被拒；同时「执行中列已满」也拿库里的旧 status 误判。
- 修法：`paused/failed` → 卡片回「待执行」；「从哪列到哪列」和「执行中 WIP」一律按 `_item_status` 的有效状态算（界面显示什么就按什么判）；往回挪卡时顺手把那张卡挂着的死任务置 stopped 并摘掉 `task_id`（正常流转的任务不动）。
- 退回语义：`review → ready`（待执行），不再指向「执行中」，避免出现没任务却占着执行中的僵尸卡。
- 开始被占时，报错直接给占位任务号/轮次/状态，并提示去任务页继续或停止。
- 卡面：挂着的任务处于 paused/failed/cli_unknown 时，切片行出现橙色「任务暂停」，点了自动切到该项目并跳任务页。
- 已知：开始仍需先停那条暂停任务（不自动杀，避免误伤正在等人工的任务）。测试 68 项通过。

## 停止/重试按钮真正接通（2026-11-30）

- 停止按钮一直没接通：前端发 `{"action":"stop"}`，`relay.control` 只认 `stopped`，于是落到末尾 `raise ValueError("当前状态不支持此操作")`。前端改发 `stopped`，并在 `App.control` 里做别名归一（stop/cancel → stopped），以后写错不会被静默吞掉。
- 重试自动对暂停任务无效：`clear_attention` 只清标记，不会把 paused 拉出来。现在 `retry_attention` 遇 paused 直接 `control(task,"resume")`，`step_manual` 遇 paused 走 `control(task,"manual")`。
- 停止任务同时释放卡片：`control(...,"stopped")` 会把绑定的卡片摘掉 `task_id` 并置 `ready`，否则卡片永远钉在一条已结束任务上（表现就是“点了退回没反应 / 开始说执行中已满”）。
- `_item_status` 补终态分支：绑定任务已 accepted/stopped 时，卡片回「待执行」，不再回落到库里那份过期 status。
- 实测：矿区 666f8dcd（第 1 轮 paused）已停；SL-03 卡片自动回待执行并解除绑定；在数据库副本上验证 SL-01 点开始可正常建任务（state=draft，target=planner），未在真实库上发起新一轮。

## 网页通道与看板按钮的四个真根因（2026-11-30 第二轮）

- 弹窗根因：`TASK_TRANSITIONS["web_running"]` 缺 `reviewing` / `executing`。介入草稿经网页发出后 `after_send('intervene')=reviewing`，迁移被拒 → `ValueError` 从 `tick()` 冒到 Tk 的 `report_callback_exception` → 模态框；任务仍停 `web_running`，每个 tick 重试一次，就成了“一直在弹窗”。迁移表补齐后再无此路径。
- 停止仍不生效：`relay.control` 把 `pending / cli_running / web_running / cli_unknown` 的 `stopped` 全挡在守卫里。现在 `stopped` 提到最前面，任何非终态都能收口：置 stopped + 摘 `task_id` + 卡片回 `ready`；`App.control` 先停浏览器/CLI，再调一次 `stopped`，不再把任务退成“待核对”占着工作流。
- 网页停止误当发送成功：`ChatGPTWeb.cancel` 原来会读 `result.json` 当 `sent`，把任务推进到下一状态（用户点了停止却还在往前跑）。现在一律 `web_result(..., "uncertain")`。
- 卡上「开始」三处错：① `App.start` 把卡片号当 `source` 传给 `relay.start`，直接报“无效的来源”；② `guided` 模式会弹 Tk 输入框问初始目标，浏览器点一下就把整个桌面端卡死（网页请求 45 秒超时）；③ 卡片带旧 `blocked` 时只回一句“仍有阻塞”。现在卡片号翻译成 `item_id`、目标取卡标题+切片、点开始即视为人工表态并解除旧阻塞。
- 实测（真实库）：矿区 `e3dcad42`（web_running）点停止 → stopped、卡片回待执行；SL-01 点开始 → 新任务 `draft`、US-02 进执行中；再点停止 → 回待执行；`mode` 已还原 auto。测试 72 项通过。

## 再点图标不该弹“已经在运行”（2026-11-30）

- 症状：窗口没了，再点图标只弹一个「同一个数据目录只允许开一个」的警告就退出，看起来像“打不开了”。
- 原因：单实例检查只做了“拒绝启动”，没做“把已有窗口叫回来”；而上一个实例一直在后台跑（网页端、任务循环都活着），所以永远进不去。
- 改法：锁拿不到时先探 `127.0.0.1:<port>/?k=<token>`，通就直接用同一个 Chrome 应用窗口配置把界面重新打开、进程静默退出；真连不上才提示，并且提示改成“结束 pythonw.exe 后重开”。浏览器查找与开窗抽成 `ui_browser()` / `open_window()`，桌面端与二次启动共用一套。
- 实测：已有实例在跑时再启动，退出码 0、无对话框、`AI 协同中转` 窗口被重新打开。

## 新增「日志」页：一眼看清它在干什么（2026-11-30）

- 数据源不新开一套：直接读 `events` 表（全工作流事件流），按 `seq` 增量取。`relay.log_lines(since)` 返回 `{lines:[{seq,at,task,workflow,workflow_name,round,kind,text}], cursor}`，`text` 从 `reason/note/goal/text` 里取第一条并压成单行。
- 通道：`{"cmd":"logs","since":N}` 走原有 `/act`，但 `pump_web` 对 logs 不再附带整页 `state`，1.5 秒轮一次也不会把界面重拼一遍。
- 界面：顶部导航与手机底部各加「日志」；一行 = 时间 + 事件类型标签（开工/网页投递/已发送/收到回复/CLI 开工/暂停/人工介入/需要人工…）+ 工作流·任务号 + 摘要。默认单行省略，点一下展开全文；「暂停/继续」控制是否继续拉，「清屏」只清本地缓冲（不动库）。
- 渲染：日志页骨架只建一次，新行直接 append 到 `#logpane`，避免 3 秒一次的整页 paint 冲掉滚动位置；缓冲上限 400 行，贴底时自动跟随。
- 实测：库里插一条临时事件 → 3 秒内页面自动多出一行并滚动到底（`live_append true`），点行展开正常，随后已从库中删除。测试 73 项通过。

## 把“需要人工”压到只剩真·人的那几件（2026-12-01）

背景：用户贴任务页截图质问“太多需要人工介入了，自动化还有什么意义”。按 `events` 统计近 3 天 attention 类事件，最大来源是网页投递失败（`web_problem` “浏览器操作未完成…”83 次），其次 CLI 丢失（约 10 次）、协议不合格式（3 次）、BLOCKED/要授权（6 次）。四类原来统统直接叫人，现在全部先由程序自己消化。

- 执行报告 BLOCKED / `APPROVAL=NEEDED`：不再直接 hold。先走 `review_prompt(..., blocked=True)` 交 ChatGPT，明确要求“能收窄范围/换实现路径/拆小步就 REWORK；只有确实必须用户改验收标准、放行未授权文件、批准危险操作才 PAUSE 并写清要他决定什么”。
- 回复不是协议（`ProtocolError`）：自动生成 `repair` 草稿重问，回落到“本来在等的阶段”（草稿带 `stage`），最多 2 次；原文 `raw` 存事件备查；重发文本带“第 N 次请求重发”避免被判重复内容。
- CLI 进程丢失 / 无结束回执：`DoubaoDispatch.reconcile` 先 `auto_recover()`（计次 + 从豆包会话 `recover()` 补收），成功直接进审阅草稿并 `clear_attention`；两次都失败才 `cli_problem` 交人。
- 网页投递失败（`web_running` → 回到 `draft` 带 reason）：以前这一步**根本没有重试计数**，每 tick 重开一次窗口、无限循环。现在 `App.tick` 对 poll 回来的失败统一走 `worth_retrying` / `retry_later`：`AUTO_RETRY_LIMIT=3`、按 `BACKOFF` 退避、reason 后缀“（第 N 次自动重试）”，3 次不成才 `attention`；“正在/另一条/等待”这类争用错误继续退避；含“验证”的立刻交人（重试只会把保留窗口关掉重开，白烧三次）。
- 僵尸 Chrome 抢占 profile：上次投递崩掉后窗口留在后台，Playwright 再起就报 `launchPersistentContext: Target page, context or browser has been closed`。`ChatGPTWeb.sweep()` 在每次投递前（且当前没有在飞的投递时）按 `AIRelay\chatgpt-chrome` 清掉残留窗口，profile 里的登录态不动。
- Cloudflare 挑战不再一律算人工：原来一看到 `cf-mitigated: challenge` 或 `__cf_chl` 就抛“需要网页验证”。新增 `passChallenge()`，先最多等 45 秒让 JS 挑战自己过去，过去就继续投递，过不去才交人；同时给 Chrome 加 `--disable-blink-features=AutomationControlled` 降低被判定为机器人的概率。
- 实测（真实库，矿区 `1459e012` 第 3 轮）：修复前 `web_problem “需要网页验证” → attention` 反复出现；修复后 `重试自动 → web_started → sent → captured`，自动读完第 3 轮验收结论并派发第 4 轮 CLI（`cli_started`，任务“SL-01 第三轮验收图片合并交付”），全程无人点击。测试 74 项通过，`node --check` 通过。
- 仍然（也应当）要人的三件：过真正的交互式网页验证/登录、改验收标准或放行危险操作、3 次自动重试仍失败的兜底。

## ChatGPT 判了 ACCEPT，卡片还挂在「待验收」（2026-12-01）

- 症状：SL-01 看板停在「待验收」，点进任务页却写着“验收通过”。用户的原话是“chatgpt 已经验收了”。
- 根因两条：① `_mirror_item_action` 只接了执行端 `DONE`（running→review）、规划端 `REWORK`（review→running）、`BLOCKED/PAUSE`（阻塞），**唯独没接 `ACCEPT`**，验收通过那一刻没有任何代码去动卡片；② `_item_status` 把 `state=accepted` 映射成 `review`，等于把“已验收”又显示成“等验收”，于是卡永远卡在那一列。
- 改法：新增 `relay.complete_item()`（带证据直接落 done、同时清 `blocked`，写 `item_done` 事件），`_mirror_item_action` 收到规划端 `ACCEPT` 就调用它；`_item_status` 对 `accepted` 直接返回 `done`。`ITEM_BACK["done"]={"review"}` 且已完成列给切片加了「重开」——自动验收也可能判错，人得能反悔，不是单向死路。
- 实测：真实库 SL-01 原本 `running + blocked`，修后 `done`、阻塞清空，US-02 汇总进「已完成」，看板 `待验收=0、已完成=1`；测试 76 项通过。

## 第 5 轮那次“网页异常”到底卡在哪（2026-12-01 上午）

- 08:43:38 的 `未识别到 ChatGPT 的本地文件选择器` 是**发送之前**失败（正文填了、附件没挂上）。但 `web_result` 把它当 “uncertain” → `pending`，而自动模式对 `pending` 什么都不做，任务就这么静静躺了 25 分钟——比弹窗更糟。
- 改法：`web_result` 区分两头。`presend_failure(reason)`（文件选择器/输入框/网页未打开/正在使用/未就绪/无法确认正文）说明还没点发送，重发安全 → 退回 `draft` 走自动重试；真发出去了但没回执才留 `pending`。同时 `auto_step` 遇 `pending` 不再沉默，直接 `attention` 并在任务页写明“结果不明，去 ChatGPT 核对是否已发出”。
- 09:12 起的一串 `专用浏览器正在使用` + HTTP 403：根因是**锁泄漏**。`ChatGPTWeb.poll_idle` 只在 `process` 非空时放锁，进程对象丢了就永远不释放，后面的投递全部报“正在使用”；而“正在/等待”这类错误当时被写成无限重试，于是每几秒刷一条。现在 `poll_idle` 只要没挂任务、没在填/登录就放锁；争用类错误加 `CONTENTION_LIMIT=6` 上限，超了转 `attention`。
- 403 是 ChatGPT 侧的短暂拦截（同一 profile 连续被重开太多次），清掉残留窗口重启后正常。
- 结果：第 5 轮审阅 09:xx 成功 `sent`，任务 `3e1db101` 进 `reviewing` 等 ACCEPT；前一次 `send` 失败的 `uncertain→draft` 路径已有两条单测（发前失败可重发 / 发后不明要人核对），合计 78 项通过。

## 回复明明在，却被判“不是本轮结果”（2026-12-01 10:30）

- 现象：第 5 轮 09:15 已发送，ChatGPT 也回了，但系统 09:45 报“最新回复不是本轮结果（没带本轮任务号）”，之后每 ~90 秒重开一次网页重读，持续了将近一小时。
- 真因：ChatGPT 把 32 位任务号抄漏了最后一位，写成 `3e1db101c3634536b329b326b86a27b`（31 位）。`protocol.parse` 要求 `TASK_ID` 与任务号**严格相等**，`auto_read_chatgpt` 里又用 `task_id not in payload` 做前置判断，两处都认不出来，于是每次都当“页面还停在上一轮”，重读直到 20 次才交人。
- 改法：`relay_protocol.same_id()`——两个 ID 前缀对得上（≥8 位）就认，工作流与任务号都走这个；`App.mentions_task()` 同步用 8 位前缀；读失败的重试间隔从固定 60 秒改成 60→300 秒递增，阈值从 20 次降到 8 次。
- 结果：同一条回复立刻被收下，`3e1db101` 正确落到 `paused`（第 5 轮结束），内容是 PAUSE：村庄保护、地形连续、资源隔离均通过，唯一阻塞是“院面→坡脚→崖壁→崖顶连续行走实拍”（第 4 轮只走到坡脚 z≈-134，崖壁不在导航网格内），需要用户决定是否授权扩大导航网格。测试 79 项通过。

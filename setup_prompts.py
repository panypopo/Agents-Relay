"""立项阶段的三份契约：故事、设计、机器校验。

模型输出只作为文本处理，不在这里执行任何代码。
"""

import re

STORY_ID = re.compile(r"\bUS-(\d{1,3})\b", re.I)
SLICE_ID = re.compile(r"\bSL-(\d{1,3}(?:\.\d{1,3})?)\b", re.I)
STORY_LINE = re.compile(r"^\s*(?:[#>*\-]+\s*)*(?:US-(\d{1,3}))\b", re.I)
SLICE_LINE = re.compile(r"^\s*(?:[#>*\-]+\s*)*(?:SL-(\d{1,3}(?:\.\d{1,3})?))\b", re.I)
PRIORITY = re.compile(r"\bP([0-2])\b")
FILE_PATH = re.compile(r"(?:[A-Za-z]:[\\/][^\s`'\"<>|]+|(?:\.{1,2}/)?[\w@.-]+(?:/[\w@.-]+)+\.[A-Za-z0-9]{1,8}"
                       r"|(?:\.{1,2}/)?[\w@.-]+(?:/[\w@.-]+)+/)")
TEST_WORD = re.compile(r"(?i)(test|pytest|npm run|godot|验收|测试|命令|assert|检查|"
                       r"实机|走拍|走查|对照|截图|录屏|机位|观察|核对|证据)")

# 设计文档的硬预算：超过就不是设计，是论文。
DESIGN_LIMIT = 5000
SLICE_LIMIT = 12
SLICE_CHARS = 600
NOISE = re.compile(r"\[(?:事实|推断|假设)\]")


def story_prompt(name, goal, profile_md):
    return f"""工作流「{name}」· 需求采集

你只做需求采集，不修改任何文件，不输出技术方案。
用户原始诉求：{goal}

下面这份《项目事实底稿》只用于核对事实，不是让你重新设计项目：
<PROJECT_PROFILE>
{profile_md}
</PROJECT_PROFILE>

输出完整 STORY.md，结构固定：
1. 原始诉求
2. 目标用户与使用场景
3. 用户故事 US-01...（As a / I want / so that）
   每条含优先级 P0/P1/P2 与 Given/When/Then 验收标准
4. 项目事实（每条带文件路径:行，没有读到的不要写）
5. 约束与非目标
6. 待确认问题（最多 5 条，标注 [BLOCKING] 或 [NONBLOCKING]，每条给默认建议）
7. 建议切片

规则：3–7 条故事；至少 1 条 P0；每条都能验收；不写框架、文件改法和技术选型。
禁止把推断写成事实；无法确认就标 [推断] 或 [假设]。
全文控制在 3000 字以内，条目能一行写完就一行写完，不写前言、不写总结段。
"""


def design_prompt(name, goal, story_md, profile_md):
    return f"""工作流「{name}」· 方案设计

只输出一份极简 DESIGN.md。不执行代码，不改文件，不写实现代码。
用户诉求：{goal}
故事是唯一基线：不新增 P0，不改验收标准，不复述故事原文。

<STORY_BASELINE>
{story_md}
</STORY_BASELINE>

<PROJECT_PROFILE>
{profile_md}
</PROJECT_PROFILE>

硬性格式（不遵守视为不通过）：
1. 全文不超过 5000 字符；不写表格、不用制表符、不用 [事实]/[推断]/[假设] 标注、
   不写"设计原则""背景""附录""风险清单""FAQ"这类章节，不复述需求。
2. 只有两个小节，标题必须写成这两行：
   ## 映射
   ## 切片
3. "映射"一节每个 P0 只占一行，用竖线分隔，共 3 列：
   - US-01 | 主模块/文件路径 | 核心接口或测试编号
4. "切片"一节每条切片只占一行，用竖线分隔，固定 7 列：
   - SL-01 | US-01 | P0 | 一句话目标 | 主文件路径 | 验收或测试命令 | 依赖（没有写"无"）
5. 切片 6–10 条，每条只服务一个 US；每个 P0 至少一条切片。

切片必须满足 INVEST：
- 独立：只挂一个 US，除"依赖"列声明的以外不跨故事；
- 可协商：只写目标和验收口径，不写具体函数实现；
- 有价值：单独做完就能被用户验收；
- 可估算：一条切片最多 1 个主文件 + 1 条测试命令，半天量；
- 小：一行写完，不超过 200 字符；
- 可测：必须带可执行的测试或验收命令。

示例（只示意格式，不要照抄内容）：
## 映射
- US-01 | src/ui/title_menu.gd | FlightEntry.press()
## 切片
- SL-01 | US-01 | P0 | 标题页加入口并进入飞行会话 | src/ui/title_menu.gd | godot --headless --check-only | 无

除以上两节外不要有第三段文字。宁少不宁多，写不下就砍细节，不要加章节。
"""


def repair_prompt(problems, budget=DESIGN_LIMIT):
    return f"""设计校验没通过。这一轮只做删减和对齐，不新增任何内容、不补解释、不加重写。

问题：
""" + "\n".join(f"- {item}" for item in problems) + f"""

要求：
1. 只保留 "## 映射" 和 "## 切片" 两节，其余全部删掉。
2. 每个 P0 一行：- US-01 | 主文件路径 | 接口或测试编号
3. 每条切片一行 7 列：- SL-01 | US-01 | P0 | 目标 | 主文件路径 | 测试命令 | 依赖
4. 全文不超过 {budget} 字符，切片不超过 10 条，每条不超过 200 字符。
5. 不要表格、不要 [事实]/[推断] 标注、不要复述故事。
"""


def answer_prompt(answers):
    lines = [f"- {key}：{value}" for key, value in answers.items() if str(value).strip()]
    return """用户已回答立项阻塞问题：

""" + "\n".join(lines) + """

请把答案并入同一份 STORY.md：更新对应验收标准/约束，去掉已解决的问题标记；
不要新增未经用户确认的 P0。然后重新输出完整 STORY.md，全文控制在 3000 字以内。
"""


def _lines(text):
    return text.replace("\r\n", "\n").replace("\r", "\n").splitlines()


def _section(block):
    return "\n".join(block).strip()


def _priority(block, default="P1"):
    found = PRIORITY.search(block)
    return f"P{found.group(1)}" if found else default


def _title(block, identifier):
    first = block[0]
    cleaned = re.sub(r"^[#>*\-\s]+", "", first)
    cleaned = re.sub(rf"^{re.escape(identifier)}[\s:：.\-—]*", "", cleaned, flags=re.I)
    cleaned = cleaned.strip(" :：-—")
    # 模型常把优先级写进标题（“（P0）xxx**”），卡片上只留正文。
    cleaned = re.sub(r"^[（(]\s*P[0-2]\s*[)）]\s*", "", cleaned).strip("* ").strip()
    cleaned = re.sub(r"[*]{1,}$", "", cleaned).strip()
    return cleaned or identifier


def parse_story(text):
    lines = _lines(text)
    boundary = next((index for index, line in enumerate(lines)
                     if re.match(r"^#{1,4}\s*(?:(?:4|5|6|7)[.、\s]|项目事实|约束与非目标|待确认问题|建议切片)", line)), len(lines))
    starts = [(index, f"US-{match.group(1)}".upper())
              for index, line in enumerate(lines[:boundary]) if (match := STORY_LINE.match(line))]
    if not starts:
        raise ValueError("STORY.md 里没有找到 US-01… 形式的用户故事")
    stories = []
    for number, (start, identifier) in enumerate(starts):
        end = starts[number + 1][0] if number + 1 < len(starts) else boundary
        block = lines[start:end]
        content = _section(block)
        stories.append({
            "id": identifier, "type": "story", "title": _title(block, identifier),
            "priority": _priority(content), "body": content,
            "ac": len(re.findall(r"(?i)given|when|then|当|那么|验收", content)),
            "blocking": "[BLOCKING]" in content,
        })
    if len(stories) < 1:
        raise ValueError("故事数量不足")
    if not 3 <= len(stories) <= 7:
        raise ValueError("用户故事应为 3–7 条，避免需求清单化")
    if not any(story["priority"] == "P0" for story in stories):
        raise ValueError("至少需要 1 条 P0 用户故事")
    return {
        "stories": stories,
        "blocking": [story["id"] for story in stories if story["blocking"]],
        "p0": [story["id"] for story in stories if story["priority"] == "P0"],
        "summary": f"{len(stories)} 条故事，P0 {sum(1 for s in stories if s['priority'] == 'P0')} 条",
    }


def parse_questions(text):
    questions = []
    for line in _lines(text):
        if "[BLOCKING]" not in line and "[NONBLOCKING]" not in line:
            continue
        blocking = "[BLOCKING]" in line
        clean = re.sub(r"^[\s#>*\-\d.、]+", "", line).strip()
        identifier = f"Q{len(questions) + 1}"
        questions.append({"id": identifier, "blocking": blocking, "text": clean})
    return questions


PIPE_SLICE = re.compile(
    r"^\s*(?:[-*+]\s*)?SL-(\d{1,3})\s*[|｜]\s*(.*)$", re.I)
PIPE_STORY = re.compile(
    r"^\s*(?:[-*+]\s*)?US-(\d{1,3})\s*[|｜]\s*(.+)$", re.I)


def _cells(line):
    return [cell.strip(" `*_") for cell in re.split(r"[|｜]", line)]


def _pipe_slices(lines):
    """紧凑格式：- SL-01 | US-01 | P0 | 目标 | 文件 | 测试 | 依赖"""
    slices = []
    for line in lines:
        match = PIPE_SLICE.match(line)
        if not match:
            continue
        cells = _cells(line)
        parent = ""
        for cell in cells[1:]:
            found = STORY_ID.search(cell)
            if found and cell.strip().upper().startswith("US-"):
                parent = f"US-{found.group(1)}".upper()
                break
        priority = next((cell.strip().upper() for cell in cells[1:]
                         if re.fullmatch(r"P[0-2]", cell.strip().upper())), "P1")
        files = sorted({item.group(0) for item in FILE_PATH.finditer(line)})
        goal = next((cell for cell in cells[3:5] if cell and not FILE_PATH.search(cell)
                     and not STORY_ID.search(cell)), "")
        slices.append({
            "id": f"SL-{match.group(1)}", "type": "slice", "parent": parent,
            "title": (goal or f"实现 {parent}")[:80], "goal": (goal or f"实现 {parent}")[:200],
            "priority": priority, "body": line.strip(),
            "files": files, "tests": bool(TEST_WORD.search(line)),
            "compact": True,
        })
    return slices


def parse_design(text, stories):
    lines = _lines(text)
    known = {story["id"] for story in stories}
    slices = [item for item in _pipe_slices(lines) if item["parent"] in known or not item["parent"]]
    if not slices:
        starts = [(index, f"SL-{match.group(1)}".upper())
                  for index, line in enumerate(lines) if (match := SLICE_LINE.match(line))]
        for number, (start, identifier) in enumerate(starts):
            end = starts[number + 1][0] if number + 1 < len(starts) else len(lines)
            block = _section(lines[start:end])
            refs = [f"US-{match.group(1)}".upper() for match in STORY_ID.finditer(block)]
            parent = next((item for item in refs if item in known), "")
            slices.append({
                "id": identifier, "type": "slice", "parent": parent,
                "title": _title(lines[start:end], identifier),
                "priority": _priority(block), "body": block,
                "files": sorted({match.group(0) for match in FILE_PATH.finditer(block)}),
                "tests": bool(TEST_WORD.search(block)),
            })
    if not slices:
        # 设计没写切片时，不阻塞到无法继续；按 P0 故事生成占位切片，卡上标 warning。
        for number, story in enumerate((s for s in stories if s["priority"] == "P0"), 1):
            slices.append({"id": f"SL-{number:02d}", "type": "slice", "parent": story["id"],
                           "title": f"实现 {story['id']} {story['title']}", "priority": "P0",
                           "body": "设计未给出独立切片，按父故事验收。", "files": [], "tests": False,
                           "warning": "设计未提供独立切片"})
    return slices


def _story_lines(lines, story_id):
    return [line for line in lines if STORY_ID.search(line)
            and f"US-{STORY_ID.search(line).group(1)}".upper().startswith(story_id)]


def validate_design(text, stories):
    """机器粗校验：先审预算和形状，再审 P0 覆盖，避免长篇文档混过去。"""
    p0 = [story for story in stories if story["priority"] == "P0"]
    lines = _lines(text)
    problems, warnings = [], []
    if len(text) > DESIGN_LIMIT:
        problems.append(f"设计正文 {len(text)} 字符，超出预算 {DESIGN_LIMIT}，必须删减而不是改写")
    if "\t" in text:
        problems.append("设计里有表格/制表符，改成一行一条的竖线格式")
    if NOISE.search(text):
        problems.append("设计里有多余的 [事实]/[推断]/[假设] 标注，全部删掉")
    for story in p0:
        rows = [line for line in lines if story["id"] in line.upper()]
        if not rows:
            problems.append(f"{story['id']} 没有出现在设计映射里")
            continue
        hit = next((line for line in rows
                    if FILE_PATH.search(line) and TEST_WORD.search(line)), "")
        if not hit:
            if not any(FILE_PATH.search(line) for line in rows):
                problems.append(f"{story['id']} 没有对应的文件路径")
            else:
                problems.append(f"{story['id']} 没有对应的测试/验收命令")
        elif len(hit) > 200:
            problems.append(f"{story['id']} 那行 {len(hit)} 字符，压到 200 以内")
    slices = parse_design(text, stories)
    if len(slices) > SLICE_LIMIT:
        problems.append(f"切片 {len(slices)} 条，超过上限 {SLICE_LIMIT}，合并成 10 条以内")
    covered = {item["parent"] for item in slices}
    for story in p0:
        if story["id"] not in covered:
            problems.append(f"{story['id']} 没有对应的实施切片")
    for item in slices:
        if len(item["body"]) > SLICE_CHARS:
            problems.append(f"切片 {item['id']} 描述 {len(item['body'])} 字符，超过 {SLICE_CHARS}，拆小或删细节")
        if not item["files"]:
            problems.append(f"切片 {item['id']} 没有写文件路径")
        if not item["tests"]:
            problems.append(f"切片 {item['id']} 没有写测试或验收命令")
    return {"ok": not problems, "missing": problems, "warnings": warnings,
            "chars": len(text), "slices": len(slices)}


def _segments(text):
    """按 US-xx 出现位置切段：表格被拆成多行时也能把路径收回到对应故事名下。"""
    marks = [(match.start(), f"US-{match.group(1)}".upper()) for match in STORY_ID.finditer(text)]
    segments = {}
    for index, (start, identifier) in enumerate(marks):
        end = marks[index + 1][0] if index + 1 < len(marks) else len(text)
        segments.setdefault(identifier, []).append(text[start:end])
    return segments


def _is_test_path(path):
    lowered = path.lower()
    return ("test" in lowered or "spec" in lowered) and lowered.endswith(
        (".gd", ".py", ".ts", ".js", ".cs", ".gdscript"))


def compact_design(text, stories):
    """兜底收敛：只抽出 US→文件 与 US→测试，拼成固定两节的极简设计。

    已经写好的切片必须原样带过来：早先这里只按 P0 故事各生成一条，P1/P2 的切片
    连同 P0 的细分一起被压没了，看板上就剩下一堆「待拆成切片」的死卡。
    """
    segments = _segments(text)
    rows, extra = [], []
    kept = _pipe_slices(_lines(text))[:SLICE_LIMIT]
    covered = {item.get("parent") for item in kept}
    for story in stories:
        found = segments.get(story["id"], [])
        paths = []
        for chunk in found:
            for match in FILE_PATH.finditer(chunk):
                path = match.group(0).rstrip("。，,、)")
                if path not in paths:
                    paths.append(path)
        tests = [item for item in paths if _is_test_path(item)]
        files = [item for item in paths if item not in tests]
        main = files[0] if files else (tests[0] if tests else "")
        check = tests[0] if tests else f"手工验收：{story['title']}"
        if main:
            shown = "、".join(files[:2]) if files else ""
            rows.append(f"- {story['id']} | {shown or main} | {check}")
            if story["priority"] == "P0" and story["id"] not in covered:
                extra.append(f"- SL-{len(kept) + len(extra) + 1:02d} | {story['id']} | P0 | "
                             f"{story['title'][:40]} | {main} | {check} | 无")
    if not rows:
        return ""
    slices = [item["body"] for item in kept] + extra
    body = ["## 映射"] + rows + ["## 切片"] + slices
    return "\n".join(body).strip() + "\n"



import json
import tempfile
import unittest
from pathlib import Path

import project_scan
import provisioning
from relay import Relay
import setup_prompts
from setup_prompts import parse_design, parse_questions, parse_story, validate_design


STORY = """# STORY

## 用户故事
### US-01 村庄入口可交互
优先级 P0
As a 玩家，I want 靠近村口时看到提示，so that 我知道可以进入。
Given 玩家距离入口 3 米，When 按下交互键，Then 显示入口提示。
### US-02 村口 NPC 有巡逻
优先级 P0
Given 进入村庄，When NPC 到达路口，Then 转向另一条巡逻路径。
### US-03 夜晚灯笼有照明
优先级 P1
Given 进入夜晚，When 靠近灯笼，Then 周围地面变亮。
## 待确认问题
- [BLOCKING] 入口提示是否需要音效？默认：需要
"""

DESIGN = """# DESIGN

## US → 设计映射
- US-01：模块 `src/village/interaction.gd`，接口 `VillageGate`，测试 `godot test` 通过。
- US-02：模块 `src/npc/patrol.gd`，接口 `PatrolPath`，测试 `godot test` 通过。
- US-03：模块 `src/world/lantern.gd`，接口 `LanternLight`，测试 `godot test` 通过。

## 实施切片
### SL-01 入口提示
父 US US-01，优先级 P0，目标：靠近入口显示提示。
文件 `src/village/interaction.gd`，测试命令 `godot test`。
### SL-02 NPC 巡逻
父 US US-02，优先级 P0，目标：路口转向。
文件 `src/npc/patrol.gd`，测试命令 `godot test`。
### SL-03 灯笼照明
父 US US-03，优先级 P1，目标：夜晚照亮地面。
文件 `src/world/lantern.gd`，测试命令 `godot test`。
"""


class FakePlanner:
    def bootstrap(self, prompt, workdir, files=None):
        return {"url": "https://chatgpt.com/c/12345678-1234-1234-1234-123456789abc",
                "text": DESIGN, "status": "bootstrapped"}

    def ask(self, url, prompt, workdir, files=None):
        return {"text": DESIGN, "status": "ask"}


class FakeExecutor:
    def __init__(self, text=STORY):
        self.text = text

    def bootstrap(self, prompt, project, workdir, session=""):
        return {"session": "sess123456", "text": self.text}


class BusyPlanner:
    def __init__(self):
        self.calls = 0

    def bootstrap(self, prompt, workdir, files=None):
        self.calls += 1
        raise ValueError("专用 ChatGPT 浏览器正在使用，请先完成当前投递、读取，或关闭填充/登录窗口")

    def ask(self, url, prompt, workdir, files=None):
        return {"text": DESIGN, "status": "ask"}


class ProvisioningTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.project = self.root / "project"
        self.project.mkdir()
        (self.project / "project.godot").write_text("[application]\nconfig/name=\"Demo\"\n", encoding="utf-8")
        (self.project / "README.md").write_text("# Demo\n运行项目。\n", encoding="utf-8")
        (self.project / ".env").write_text("SECRET=do-not-read\n", encoding="utf-8")
        self.data = self.root / "store"

    def test_project_scan_skips_secret_and_records_facts(self):
        result = project_scan.scan(self.project, "Demo", "做一个村庄")
        self.assertIn("project.godot", result["profile_md"])
        self.assertNotIn("do-not-read", result["profile_md"])
        with self.assertRaises(ValueError):
            project_scan.scan(Path(self.root.anchor), "Root", "")

    def test_story_and_design_parsers(self):
        story = parse_story(STORY)
        self.assertEqual([item["id"] for item in story["stories"]], ["US-01", "US-02", "US-03"])
        self.assertEqual(story["p0"], ["US-01", "US-02"])
        questions = parse_questions(STORY)
        self.assertEqual(questions[0]["blocking"], True)
        slices = parse_design(DESIGN, story["stories"])
        self.assertEqual([item["id"] for item in slices], ["SL-01", "SL-02", "SL-03"])
        self.assertEqual(slices[0]["parent"], "US-01")
        self.assertTrue(validate_design(DESIGN, story["stories"])["ok"])

    def test_setup_uses_chosen_executor_and_defaults_to_doubao(self):
        from cli_dispatch import AntigravityDispatch, DoubaoDispatch

        default_id = provisioning.create(self.data, "默认立项", "收集需求", str(self.project))
        relay = Relay(self.data)
        try:
            self.assertEqual(relay.get_setup(default_id)["executor_type"], "doubao")
        finally:
            relay.db.close()
        picked_id = provisioning.create(self.data, "agy立项", "收集需求", str(self.project),
                                        executor_type="antigravity")
        relay = Relay(self.data)
        try:
            self.assertEqual(relay.get_setup(picked_id)["executor_type"], "antigravity")
        finally:
            relay.db.close()
        runner = provisioning.Provisioner(self.data, picked_id, planner=FakePlanner())
        self.addCleanup(runner.close)
        self.assertIsInstance(runner.executor, AntigravityDispatch)
        default_runner = provisioning.Provisioner(self.data, default_id, planner=FakePlanner())
        self.addCleanup(default_runner.close)
        self.assertIsInstance(default_runner.executor, DoubaoDispatch)

    def test_unknown_executor_is_rejected(self):
        with self.assertRaises(ValueError):
            provisioning.create(self.data, "乱填立项", "收集需求", str(self.project),
                                executor_type="codex")

    def test_provisioning_creates_workflow_and_items(self):
        setup_id = provisioning.create(self.data, "村庄立项", "让村口可交互", str(self.project))
        runner = provisioning.Provisioner(self.data, setup_id,
                                           planner=FakePlanner(),
                                           executor=FakeExecutor(STORY.replace("[BLOCKING]", "[NONBLOCKING]")))
        result = runner.run()
        self.assertEqual(result["state"], "ready")
        self.assertTrue(result["workflow_id"])
        relay = Relay(self.data)
        try:
            workflow = next(item for item in relay.workflows() if item["id"] == result["workflow_id"])
            self.assertEqual(workflow["brief"]["story"]["version"], 1)
            items = [item for item in relay.items(result["workflow_id"]) if item["type"] != "workflow"]
            self.assertEqual([item["id"] for item in items],
                             ["US-01", "US-02", "US-03", "SL-01", "SL-02", "SL-03"])
            self.assertEqual(items[3]["status"], "design")
            self.assertEqual(items[0]["status"], "backlog")
            self.assertTrue(items[3]["title"].startswith("实现"))
        finally:
            relay.db.close()

    def test_blocking_question_stops_before_design(self):
        setup_id = provisioning.create(self.data, "阻塞立项", "收集需求", str(self.project))
        runner = provisioning.Provisioner(self.data, setup_id,
                                           planner=FakePlanner(), executor=FakeExecutor())
        result = runner.run()
        self.assertEqual(result["state"], "story_answer")
        self.assertTrue(result["questions"][0]["blocking"])
        self.assertFalse(result.get("design"))

    def test_busy_planner_waits_then_advances_without_user(self):
        """浏览器被占用不该判失败：进入等待态，重试后自己往下走。"""
        planner = BusyPlanner()
        setup_id = provisioning.create(self.data, "占用立项", "收集需求", str(self.project))
        runner = provisioning.Provisioner(self.data, setup_id, planner=planner,
                                           executor=FakeExecutor(STORY.replace("[BLOCKING]", "[NONBLOCKING]")))
        result = runner.run()
        self.assertEqual(result["state"], "design_wait")
        self.assertEqual(result.get("wait_stage"), "design_running")
        self.assertIn("浏览器正在使用", result.get("error", ""))
        self.assertEqual(planner.calls, 1)

        retry = provisioning.Provisioner(self.data, setup_id, planner=planner,
                                          executor=FakeExecutor())
        self.assertEqual(retry.retry()["state"], "design_running")
        later = retry.run()
        self.assertEqual(later["state"], "design_wait")
        self.assertEqual(later.get("wait_count"), 2)

        ok = provisioning.Provisioner(self.data, setup_id, planner=FakePlanner(),
                                       executor=FakeExecutor())
        ok.retry()
        self.assertEqual(ok.run()["state"], "ready")

    def test_waiting_setup_is_not_reported_as_failure(self):
        self.assertTrue(provisioning.transient("专用 ChatGPT 浏览器正在使用，请先完成"))
        self.assertFalse(provisioning.transient("豆包没有返回故事正文"))
        self.assertIn("design_wait", provisioning.WAITING)
        self.assertIn("story_wait", provisioning.STAGES)

    def test_compact_design_format_round_trips(self):
        compact = """## 映射
- US-01 | src/ui/title_menu.gd | FlightEntry.press()
- US-02 | src/npc/patrol.gd | PatrolPath.step()
## 切片
- SL-01 | US-01 | P0 | 标题页加入口 | src/ui/title_menu.gd | godot --headless --check-only | 无
- SL-02 | US-02 | P0 | 路口转向 | src/npc/patrol.gd | godot --headless --check-only | SL-01
"""
        stories = parse_story(STORY)["stories"]
        check = validate_design(compact, stories)
        self.assertTrue(check["ok"], check["missing"])
        slices = parse_design(compact, stories)
        self.assertEqual([item["id"] for item in slices], ["SL-01", "SL-02"])
        self.assertEqual(slices[1]["parent"], "US-02")
        self.assertEqual(slices[0]["files"], ["src/ui/title_menu.gd"])
        self.assertTrue(slices[0]["tests"])

    def test_verbose_design_is_rejected_for_budget(self):
        stories = parse_story(STORY)["stories"]
        bloated = DESIGN + ("\n补充说明" * 900)
        check = validate_design(bloated, stories)
        self.assertFalse(check["ok"])
        self.assertTrue(any("超出预算" in item for item in check["missing"]))
        self.assertGreater(check["chars"], setup_prompts.DESIGN_LIMIT)

    def test_design_with_tables_and_tags_is_rejected(self):
        stories = parse_story(STORY)["stories"]
        messy = DESIGN + "\n\tUS-01\t[推断]\t模块\n"
        check = validate_design(messy, stories)
        self.assertTrue(any("表格" in item for item in check["missing"]))
        self.assertTrue(any("[事实]/[推断]" in item for item in check["missing"]))

    def test_compact_design_fallback_keeps_only_rows(self):
        stories = parse_story(STORY)["stories"]
        loose = "\n".join([
            "# 设计说明", "这是一段很长的背景叙述。" * 200,
            "## 映射",
            "- US-01 | src/a.gd | A.run()",
            "- US-02 | src/b.gd | B.run()",
            "## 切片",
            "- SL-01 | US-01 | P0 | 入口 | src/a.gd | godot check | 无",
            "- SL-02 | US-02 | P0 | 巡逻 | src/b.gd | godot check | 无",
            "## 附录", "又一段废话。" * 200,
        ])
        small = setup_prompts.compact_design(loose, stories)
        self.assertLess(len(small), 800)
        check = validate_design(small, stories)
        self.assertTrue(check["ok"], check["missing"])


if __name__ == "__main__":
    unittest.main()

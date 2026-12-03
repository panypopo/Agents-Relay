import hashlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from zipfile import ZipFile

import antigravity_cli
import doubao_cli
import opencode_cli
import maintenance
import relay_protocol as protocol
import runtime
import setup_prompts
from adapters import ExecutorAdapter, PlannerAdapter
from chatgpt_web import ChatGPTWeb
from cli_dispatch import AntigravityDispatch, DoubaoDispatch, OpencodeDispatch
from relay import (AttachmentOutsideRoots, Relay, draft as new_draft, encode, quota_delay,
                   send_fingerprint, transition_ok, uid, valid_link)


class RelayTests(unittest.TestCase):
    def setUp(self):
        self.workspace = tempfile.TemporaryDirectory()
        self.addCleanup(self.workspace.cleanup)
        root = Path(self.workspace.name)
        self.authorized = root / "authorized"
        self.authorized.mkdir()
        self.directory = root / "store"
        self.relay = Relay(self.directory)
        self.addCleanup(self.relay.db.close)
        self.link = "https://chatgpt.com/c/9697c365-6f69-433d-ad20-2ba73cbfebf9"
        self.config = self.workflow("测试", "guided")

    def workflow(self, name, mode):
        self.relay.save_workflow(None, name, self.link, "独立测试", [str(self.authorized)], mode, 3, 20, 40)
        return next(config for config in self.relay.workflows() if config["name"] == name)

    def ids(self, task, number=None):
        return protocol.identifiers(task["config"]["id"], task["id"], number or task["round"])

    def plan(self, task, action, text="", round_number=None):
        fields = f"ACTION={action}\n{self.ids(task, round_number)}"
        if text:
            return protocol.block("RELAY_CONTROL", fields + "\nAPPROVAL=NONE") + "\n\n" + protocol.block("RELAY_PROMPT", text)
        return protocol.block("RELAY_CONTROL", fields)

    def result(self, task, status="DONE", human="NO"):
        return (
            protocol.block("RELAY_RESULT", f"{self.ids(task)}\nSTATUS={status}\nHUMAN={human}")
            + "\n\n" + protocol.block("RELAY_REPORT", "已核对。\n```text\n示例\n```")
        )

    def send(self, task):
        return self.relay.resolve(self.relay.copy_ready(task), True)

    def plan_ready(self):
        return self.send(self.relay.start(self.config, "只处理测试文本"))

    def test_terminal_task_cannot_revive(self):
        stopped = self.relay._change(self.plan_ready(), "stopped", {}, state="stopped")
        self.assertEqual(stopped["state"], "stopped")
        with self.assertRaises(ValueError):
            self.relay._change(stopped, "resumed", {}, state="planning")

    def test_needs_human_covers_the_four_markers(self):
        from relay import needs_human
        self.assertFalse(needs_human({"state": "planning"}))
        self.assertTrue(needs_human({"state": "paused"}))
        self.assertTrue(needs_human({"state": "cli_unknown"}))
        self.assertTrue(needs_human({"state": "planning", "manual_attention": True}))
        self.assertTrue(needs_human({"state": "draft", "step_manual": True}))

    def test_story_archivable_when_all_slices_done(self):
        self.relay.save_item(self.config["id"], {"id": "US-01", "type": "story",
                                                 "title": "矿区改造", "status": "backlog"})
        self.relay.save_item(self.config["id"], {"id": "SL-01", "type": "slice", "title": "实现 1",
                                                 "parent": "US-01", "status": "done", "priority": "P0"})
        board = self.relay.board(self.config["id"])
        story = next(c for col in board["columns"] for c in col["cards"] if c["id"] == "US-01")
        self.assertTrue(story["archivable"])
        self.assertEqual((story["children"], story["children_done"]), (1, 1))
        # 切片不再单独占列，挂在故事卡下面，父卡停在哪一列由子切片汇总。
        self.assertFalse(any(c["id"] == "SL-01" for col in board["columns"] for c in col["cards"]))
        self.assertEqual([(s["id"], s["status"]) for s in story["slices"]], [("SL-01", "done")])
        self.assertEqual(story["status"], "done")
        self.assertEqual(self.relay.archive_done(self.config["id"]), 1)
        after = self.relay.board(self.config["id"])
        self.assertFalse(any(c["id"] == "US-01" for col in after["columns"] for c in col["cards"]))
        self.assertEqual(after["archived"], 1)

    def test_intervention_restarts_the_round_clock(self):
        """介入生成的是一份新草稿，时钟要从此刻重算，不能刚生成就被判超时。"""
        task = self.plan_ready()
        stale = self.relay._change(task, "aged", {}, round_at=time.time() - 6 * 3600)
        self.assertIn("时限", self.relay.timeout(stale))
        fresh = self.relay.intervene(stale, "修改范围可以扩展")
        self.assertEqual(fresh["state"], "draft")
        self.assertEqual(fresh["draft"]["target"], "planner")
        self.assertEqual(self.relay.timeout(fresh), "")
        # 新草稿是新的一次机会：上一段的“自动续跑次数”不能带过来，否则一生成就直接交人。
        self.assertEqual(fresh.get("auto_resume") or 0, 0)

    def test_resume_after_timeout_extends_instead_of_refusing(self):
        """点“继续”不该弹“请先延长时限”：流程自己续上再跑，人只点一次。"""
        task = self.plan_ready()
        paused = self.relay._hold(self.relay._change(task, "aged", {}, round_at=time.time() - 6 * 3600),
                                  "达到单轮时限")
        self.assertIn("时限", self.relay.timeout(paused, include_paused=True))
        resumed = self.relay.control(paused, "resume")
        self.assertNotEqual(resumed["state"], "paused")
        self.assertEqual(self.relay.timeout(resumed, include_paused=True), "")
        self.assertIn("renewed", [event["kind"] for event in self.relay.events(task["id"])])

    def test_time_can_be_extended_before_hitting_the_wall(self):
        """正在跑的时候也能先加时间，别逼人等它撞墙。"""
        task = self.plan_ready()
        before = self.relay.deadline(task)["round_left"]
        extended = self.relay.extend(task, 45)
        self.assertGreater(self.relay.deadline(extended)["round_left"], before)
        self.assertEqual(extended["state"], task["state"])
        self.assertFalse(self.relay.deadline(extended)["over"])

    def test_one_click_extend_and_resume(self):
        task = self.plan_ready()
        paused = self.relay._hold(self.relay._change(task, "aged", {}, round_at=time.time() - 6 * 3600),
                                  "达到单轮时限")
        back = self.relay.extend_and_resume(paused, 30)
        self.assertNotEqual(back["state"], "paused")
        self.assertEqual(self.relay.timeout(back, include_paused=True), "")

    def test_planner_stop_parks_the_card_for_a_decision(self):
        """ChatGPT 判 STOP 是内容结论：卡停在「待验收」并挂起，绝不能被记成已完成。"""
        self.relay.save_item(self.config["id"], {"id": "US-01", "type": "story",
                                                 "title": "统一风源", "status": "backlog"})
        self.relay.save_item(self.config["id"], {"id": "SL-01", "type": "slice", "title": "实现 1",
                                                 "parent": "US-01", "status": "ready"})
        task = self.send(self.relay.start(self.config, "STOP 测试", "planner", "SL-01"))
        task = self.relay.capture(task, self.plan(task, "EXECUTE", "去改草"), "planner")
        task = self.send(task)
        task = self.relay.capture(task, self.result(task), "executor")
        task = self.send(task)
        self.assertEqual(task["state"], "reviewing")

        task = self.relay.capture(task, self.plan(task, "STOP"), "planner")
        self.assertEqual(task["state"], "stopped")
        card = self.relay.get_item("SL-01")
        self.assertNotEqual(card["status"], "done")
        self.assertEqual(card["status"], "review")
        self.assertTrue(card["blocked"])
        self.assertIn("STOP", card["blocked_reason"])
        # 挂起的卡不能被自动链当成“下一件活”抓起来重跑。
        self.assertIsNone(self.relay.next_auto_item(self.config["id"]))

    def test_stop_hands_the_decision_back_to_planner(self):
        """STOP 之后不是流程收尾：把证据原样送回，请 ChatGPT 自己定返工/降标/拆卡。"""
        self.relay.save_item(self.config["id"], {"id": "US-01", "type": "story",
                                                 "title": "统一风源", "status": "backlog"})
        self.relay.save_item(self.config["id"], {"id": "SL-01", "type": "slice", "title": "实现 1",
                                                 "parent": "US-01", "status": "ready"})
        task = self.send(self.relay.start(self.config, "STOP 测试", "planner", "SL-01"))
        task = self.relay.capture(task, self.plan(task, "EXECUTE", "去改草"), "planner")
        task = self.send(task)
        task = self.relay.capture(task, self.result(task), "executor")
        task = self.send(task)
        task = self.relay.capture(task, self.plan(task, "STOP"), "planner")
        self.assertEqual(task["state"], "stopped")

        self.assertEqual([item["id"] for item in self.relay.stop_pending()], [task["id"]])
        opened = self.relay.reopen_after_stop(self.relay.get_task(task["id"]))
        # 回到“等 ChatGPT 给方向”，草稿是发给 planner 的，且带着这一轮的执行原文。
        self.assertEqual((opened["state"], opened["draft"]["target"]), ("draft", "planner"))
        self.assertIn("STOP", opened["draft"]["text"])
        self.assertIn("已核对", opened["draft"]["text"])
        self.assertGreaterEqual(opened["config"]["rounds"], opened["round"] + 1)
        self.assertEqual(opened["stop_reopens"], 1)
        # 它要是再说 REWORK，这一轮必须有轮次可用，不能被上限当场挡死。
        allowed = self.relay.capture(self.send(opened), self.plan(opened, "REWORK", "只要求近丛", 2), "planner")
        self.assertEqual((allowed["state"], allowed["round"], allowed["draft"]["target"]),
                         ("draft", 2, "executor"))
        # 裁决次数用完就交给人工，不无限自问自答。
        again = self.relay._change(self.relay.get_task(task["id"]), "stop", {}, state="stopped",
                                   reason="ChatGPT 判 STOP（未通过）", stop_reopens=2)
        with self.assertRaises(ValueError):
            self.relay.reopen_after_stop(again)

    def test_user_can_intervene_into_a_stuck_task(self):
        task = self.relay.control(self.plan_ready(), "pause")
        self.assertEqual(task["state"], "paused")
        updated = self.relay.intervene(task, "允许改 mine.tscn，不再只改 mine.json")
        self.assertEqual(updated["state"], "draft")
        self.assertEqual(updated["draft"]["target"], "planner")
        self.assertIn("mine.tscn", updated["draft"]["text"])
        self.assertFalse(updated["manual_attention"])
        self.assertEqual(len(updated["notes"]), 1)
        with self.assertRaises(ValueError):
            self.relay.intervene(updated, "   ")
        # 介入草稿发出去不能炸成 KeyError：要落到“等 ChatGPT 回话”的状态。
        sent = self.send(updated)
        self.assertEqual(sent["state"], "reviewing")
        with self.assertRaises(ValueError):
            self.relay.intervene(self.relay.control(sent, "stopped"), "再来一次")

    def test_intervene_draft_sent_from_the_web_lands_in_review(self):
        task = self.relay.intervene(self.relay.control(self.plan_ready(), "pause"), "放宽可改文件")
        queued = self.relay.fill_ready(task)
        self.assertEqual(queued["state"], "web_running")
        sent = self.relay.web_result(queued, "sent", "")
        self.assertEqual(sent["state"], "reviewing")
        # 网页里发出去的工作草稿也得能落到执行中，否则整条网页通道只有“送规划”一种能走。
        self.assertTrue(transition_ok("web_running", "executing"))

    def test_stopping_a_task_waiting_on_the_web_releases_its_card(self):
        task = self.relay.fill_ready(self.relay.start(self.config, "填草稿"))
        self.assertEqual(task["state"], "web_running")
        self.relay.save_item(self.config["id"], {"id": "SL-02", "type": "slice", "title": "实现 2",
                                                 "parent": "US-01", "status": "running",
                                                 "task_id": task["id"]})
        stopped = self.relay.control(task, "stopped")
        self.assertEqual(stopped["state"], "stopped")
        card = self.relay.get_item("SL-02")
        self.assertFalse(card.get("task_id"))
        self.assertEqual(card["status"], "ready")
        # 排队待核对、豆包状态不明这两种半截状态也必须停得掉，否则工作流会被一直占住。
        pending = self.relay.copy_ready(self.relay.start(self.config, "待核对"))
        self.assertEqual(self.relay.control(pending, "stopped")["state"], "stopped")

    def test_stopping_a_paused_task_releases_its_card(self):
        task = self.relay.control(self.plan_ready(), "pause")
        self.relay.save_item(self.config["id"], {"id": "SL-01", "type": "slice", "title": "实现 1",
                                                 "parent": "US-01", "status": "running",
                                                 "task_id": task["id"]})
        stopped = self.relay.control(task, "stopped")
        self.assertEqual(stopped["state"], "stopped")
        card = self.relay.get_item("SL-01")
        self.assertFalse(card.get("task_id"))
        self.assertEqual(card["status"], "ready")

    def test_paused_task_returns_its_card_to_ready(self):
        item = {"id": "SL-01", "type": "slice", "parent": "US-01",
                "status": "running", "task_id": "t1"}
        self.assertEqual(self.relay._item_status(item, {"id": "t1", "item_id": "SL-01",
                                                        "state": "paused"}), "ready")

    def test_review_card_can_be_sent_back_and_detaches_dead_task(self):
        self.relay.save_item(self.config["id"], {"id": "US-01", "type": "story",
                                                 "title": "矿区改造", "status": "backlog"})
        self.relay.save_item(self.config["id"], {"id": "SL-01", "type": "slice", "title": "实现 1",
                                                 "parent": "US-01", "status": "review"})
        moved = self.relay.move_item("SL-01", "ready", actor="human", approved=True)
        self.assertEqual(moved["status"], "ready")
        self.assertFalse(moved.get("task_id"))

    def test_start_points_at_the_task_still_holding_the_workflow(self):
        task = self.relay.control(self.plan_ready(), "pause")
        self.relay.save_item(self.config["id"], {"id": "SL-09", "type": "slice",
                                                 "title": "实现 9", "parent": "US-01",
                                                 "status": "ready"})
        with self.assertRaises(ValueError) as caught:
            self.relay.start(self.config, "SL-09 实现 9", "planner", item_id="SL-09")
        self.assertIn(task["id"][:8], str(caught.exception))
        self.assertIn("停止", str(caught.exception))

    def test_starting_a_blocked_card_clears_the_stale_block(self):
        self.relay.save_item(self.config["id"], {"id": "SL-11", "type": "slice", "title": "崖壁",
                                                 "parent": "US-01", "status": "ready"})
        self.relay.block_item("SL-11", "上一轮执行报告说这一步要人定")
        task = self.relay.start(self.config, "崖壁", "planner", item_id="SL-11")
        self.assertEqual(task["item_id"], "SL-11")
        self.assertFalse(self.relay.get_item("SL-11").get("blocked"))

    def test_log_lines_only_returns_what_is_new(self):
        task = self.relay.start(self.config, "日志测试")
        first = self.relay.log_lines(0)
        self.assertTrue(first["lines"])
        self.assertEqual(first["lines"][-1]["seq"], first["cursor"])
        self.assertEqual(first["lines"][0]["workflow_name"], "测试")
        self.assertEqual(self.relay.log_lines(first["cursor"])["lines"], [])
        self.relay.control(self.relay.get_task(task["id"]), "stopped")
        more = self.relay.log_lines(first["cursor"])
        self.assertEqual([line["kind"] for line in more["lines"]], ["stopped"])
        self.assertEqual(more["cursor"], more["lines"][-1]["seq"])

    def test_story_column_follows_slice_rollup(self):
        self.relay.save_item(self.config["id"], {"id": "US-01", "type": "story",
                                                 "title": "矿区改造", "status": "backlog"})
        self.relay.save_item(self.config["id"], {"id": "SL-01", "type": "slice", "title": "实现 1",
                                                 "parent": "US-01", "status": "design"})
        self.relay.save_item(self.config["id"], {"id": "SL-02", "type": "slice", "title": "实现 2",
                                                 "parent": "US-01", "status": "done"})

        def column_of(story_id):
            board = self.relay.board(self.config["id"])
            for column in board["columns"]:
                if any(card["id"] == story_id for card in column["cards"]):
                    return column["key"]
            return None

        self.assertEqual(column_of("US-01"), "design")
        with self.assertRaises(ValueError):
            self.relay.move_item("US-01", "ready", actor="human", approved=True)
        self.relay.move_item("SL-01", "ready", actor="human", approved=True)
        self.assertEqual(column_of("US-01"), "ready")

    def test_item_ids_do_not_cross_workflows(self):
        # 卡号只在工作流内唯一：两个项目都有 US-01 时不许互相覆盖。
        other = self.workflow("第二个", "guided")
        item = {"id": "US-01", "type": "story", "title": "原来的故事", "status": "backlog"}
        self.relay.save_item(self.config["id"], dict(item))
        self.relay.save_item(other["id"], dict(item, title="第二个故事"))
        self.assertEqual(self.relay.get_item("US-01")["title"], "原来的故事")
        prefixed = [i for i in self.relay.items(other["id"]) if i["id"] == f"{other['id'][:8]}-US-01"]
        self.assertEqual([i["title"] for i in prefixed], ["第二个故事"])

    def test_three_guided_rounds_and_acceptance(self):
        task = self.plan_ready()
        for number, action in ((1, "EXECUTE"), (2, "REWORK"), (3, "REWORK")):
            task = self.relay.capture(task, self.plan(task, action, f"草稿 {number}", number), "planner")
            self.assertEqual((task["state"], task["round"]), ("draft", number))
            task = self.send(task)
            self.assertEqual(task["state"], "executing")
            result = self.result(task)
            task = self.relay.capture(task, result, "executor")
            self.assertIn(result, task["draft"]["text"])
            task = self.send(task)
            self.assertEqual(task["state"], "reviewing")
        task = self.relay.capture(task, self.plan(task, "ACCEPT"), "planner")
        self.assertEqual(task["state"], "accepted")
        sent = [entry for entry in self.relay.events(task["id"]) if entry["kind"] == "sent"]
        self.assertEqual(len({entry["data"]["id"] for entry in sent}), 7)

    def test_invalid_protocol_records_raw_and_preserves_stage(self):
        task = self.plan_ready()
        raw = self.plan(task, "EXECUTE", "错误轮次", 2)
        with self.assertRaises(ValueError):
            self.relay.capture(task, raw, "executor")
        task = self.relay.capture(task, raw, "planner")
        # 轮次写错不是用户的活：自动让规划方按模板重发，同时把原文留档备查。
        self.assertEqual(task["state"], "draft")
        self.assertEqual(task["draft"]["kind"], "repair")
        self.assertEqual(task["draft"]["stage"], "planning")
        self.assertEqual(self.relay.events(task["id"])[-1]["data"]["raw"], raw)
        task = self.send(task)
        self.assertEqual(task["state"], "planning")
        # 回复前后带散文是常态（豆包尤其爱先讲结论），只要标签块本身合规就收；轮次/任务号仍严格校验。
        wrapped = "普通回复中的引用\n" + self.plan(task, "EXECUTE", "正文") + "\n补充一句收尾。"
        task = self.relay.capture(task, wrapped, "planner")
        self.assertEqual(task["state"], "draft")
        self.assertEqual(task["draft"]["target"], "executor")

    def test_reply_with_a_slightly_misquoted_task_id_is_still_this_round(self):
        """模型偶尔抄漏 id 末位，别把它判成“不是本轮结果”再无限重读。"""
        task = self.plan_ready()
        round5 = dict(task, round=5)
        raw = self.plan(round5, "EXECUTE", "正文")
        shorts = raw.replace(task["id"], task["id"][:-1])
        parsed = protocol.parse(shorts, "planner", task["config"]["id"], task["id"], 5, "planning")
        self.assertEqual(parsed[0], "EXECUTE")
        wrong = raw.replace(task["id"], "ffffffff" + task["id"][8:])
        with self.assertRaises(ValueError):
            protocol.parse(wrong, "planner", task["config"]["id"], task["id"], 5, "planning")

    def test_truncated_plan_asks_for_continuation_then_merges(self):
        task = self.plan_ready()
        full = self.plan(task, "EXECUTE", "第一段正文。" * 40)
        cut = full[: full.index("[/RELAY_PROMPT]")]
        task = self.relay.capture(task, cut, "planner")
        self.assertEqual(task["state"], "draft")
        self.assertEqual(task["draft"]["target"], "planner")
        self.assertEqual(task["draft"]["kind"], "goal")
        self.assertIn("被截断", task["draft"]["text"])
        self.assertEqual(task["partial"], cut.strip())
        task = self.send(task)
        task = self.relay.capture(task, "第二段正文。\n[/RELAY_PROMPT]", "planner")
        self.assertEqual(task["state"], "draft")
        self.assertEqual(task["draft"]["target"], "executor")
        self.assertIn("第一段正文", task["draft"]["text"])
        self.assertIn("第二段正文", task["draft"]["text"])
        self.assertEqual(task.get("partial"), "")

    def test_executor_adapter_surface_is_declared(self):
        import inspect

        from adapters import ExecutorAdapter
        from cli_dispatch import DoubaoDispatch

        for name in ("dispatch", "poll", "cancel", "takeover", "supplement", "recover", "bootstrap"):
            self.assertTrue(hasattr(ExecutorAdapter, name), f"基类没声明 {name}")
            self.assertIsNot(getattr(DoubaoDispatch, name), getattr(ExecutorAdapter, name),
                             f"豆包执行端没实现 {name}")
        self.assertTrue(hasattr(DoubaoDispatch, "owns") and hasattr(DoubaoDispatch, "busy"))
        self.assertEqual(list(inspect.signature(DoubaoDispatch.recover).parameters), ["self", "task"])
        self.assertEqual(list(inspect.signature(DoubaoDispatch.supplement).parameters),
                         ["self", "task", "text"])

    def test_restart_with_uncertain_delivery_and_stale_copy(self):
        original = self.relay.start(self.config, "检查")
        pending = self.relay.copy_ready(original)
        with self.assertRaises(ValueError):
            self.relay.copy_ready(original)
        restarted = Relay(self.directory)
        self.addCleanup(restarted.db.close)
        recovered = restarted.get_tasks(self.config["id"])[0]
        self.assertEqual(recovered, pending)
        with self.assertRaises(ValueError):
            restarted.copy_ready(recovered)
        alerted = restarted.attention(recovered, "需要人工核对")
        retried = restarted.resolve(alerted, False)
        self.assertEqual(retried["draft"]["id"], pending["draft"]["id"])
        self.assertFalse(retried["manual_attention"])
        self.assertEqual(retried["reason"], "")
        confirmed = self.send(retried)
        self.assertEqual(confirmed["state"], "planning")
        with self.assertRaises(ValueError):
            self.relay.resolve(recovered, True)

    def test_confirm_manual_send_enables_later_delivery_in_the_same_task(self):
        binding = {"project": self.authorized, "session": "session_switch"}
        workflow_id = self.relay.save_workflow(None, "切换", self.link, "已绑定豆包", [], "manual", 3, 20, 40,
                                               binding, chatgpt_auto=False)
        config = next(item for item in self.relay.workflows() if item["id"] == workflow_id)
        task = self.relay.start(config, source="executor")
        task = self.relay.capture(task, "第一份回执", "executor")
        pending = self.relay.copy_ready(task)
        self.assertTrue(self.relay.can_enable_auto(pending))
        with self.assertRaises(ValueError):
            self.relay.resolve(pending, False, enable_auto=True)
        task = self.relay.resolve(pending, True, enable_auto=True)
        self.assertEqual((task["id"], task["state"], task["round"]), (pending["id"], "reviewing", 1))
        self.assertEqual(task["config"]["cli"], config["cli"])
        self.assertEqual(task["mode"], "manual")
        self.assertIsNone(task["draft"])
        with self.assertRaises(ValueError):
            self.relay.resolve(pending, True, enable_auto=True)

        reopened = Relay(self.directory)
        self.addCleanup(reopened.db.close)
        task = reopened.get_task(task["id"])
        workflow = next(item for item in reopened.workflows() if item["id"] == workflow_id)
        self.assertTrue(workflow["chatgpt_after_cli"])
        self.assertTrue(task["config"]["chatgpt_auto"] and task["config"]["chatgpt_after_cli"])
        self.assertEqual([event["kind"] for event in reopened.events(task["id"])].count("sent"), 1)
        running = reopened.copy_ready(reopened.capture(task, "第二轮指令", "planner"), cli=True)
        self.assertEqual(running["state"], "cli_running")

    def test_can_enable_automatic_delivery_after_manual_send_was_already_registered(self):
        workflow_id = self.relay.save_workflow(None, "只投递网页", self.link, "手动豆包", [], "manual", 3, 20, 40,
                                               chatgpt_auto=False)
        config = next(item for item in self.relay.workflows() if item["id"] == workflow_id)
        task = self.relay.start(config, source="executor")
        self.assertFalse(self.relay.can_enable_auto(task))
        task = self.send(self.relay.capture(task, "首轮手动回执", "executor"))
        self.assertFalse(task["config"]["chatgpt_auto"])
        self.assertTrue(self.relay.can_enable_auto(task))
        enabled = self.relay.enable_auto_delivery(task)
        self.assertEqual(enabled["state"], "reviewing")
        self.assertTrue(enabled["config"]["chatgpt_auto"])
        self.assertFalse(enabled["config"]["chatgpt_after_cli"])
        self.assertEqual([event["kind"] for event in self.relay.events(task["id"])].count("sent"), 1)

    def test_workflow_binding_snapshot(self):
        task = self.plan_ready()
        self.relay.save_workflow(self.config["id"], "测试", self.link, "其他会话", [], "manual", 5, 30, 80)
        snapshot = self.relay.get_tasks(self.config["id"])[0]
        self.assertEqual(snapshot["config"]["doubao"], "独立测试")
        other = self.workflow("其他工作流", "guided")
        outbound = self.plan(task, "EXECUTE", "独立任务").replace(self.config["id"], other["id"])
        mismatched = self.relay.capture(snapshot, outbound, "planner")
        # 别的会话发来的指令一律不收，改成要求重发，快照里的绑定保持原样。
        self.assertEqual(mismatched["state"], "draft")
        self.assertEqual(mismatched["draft"]["kind"], "repair")
        self.assertEqual(mismatched["config"]["doubao"], "独立测试")
        self.assertFalse(valid_link("https://chatgpt.com.evil.local/c/9697c365-6f69-433d-ad20-2ba73cbfebf9"))
        self.assertFalse(valid_link(self.link + "?redirect=https://example.com"))
        self.assertTrue(valid_link(self.link.replace("/c/", "/g/g-p-abc/c/")))

    def test_history_takes_latest_available_reply_from_cli_export(self):
        records = [{"query": "旧", "response": "旧回复"}, {"query": "新", "response": "  最新\n正文\n"},
                   {"query": "尚在生成", "response": ""}]
        output = lambda: io.BytesIO(b"[INFO] export\n" + json.dumps(records, indent=2).encode() + b"\n[INFO] done")
        self.assertEqual(doubao_cli.latest_reply(output()), "  最新\n正文\n")
        records[-1]["response"] = {"unsupported": "content"}
        with self.assertRaisesRegex(ValueError, "未知的回复格式"):
            doubao_cli.latest_reply(output())

    def test_cli_export_drops_work_log_and_keeps_final_answer(self):
        response = ("继续处理任务\n\n已读取 C:\\work\\a.gd\n\nWrite file C:\\work\\b.gd\n\n"
                    "12_施工报告.md\n\nPath: C:\\relay\\output\\12_施工报告.md\n\n"
                    "## 结论\n\n五院已经落地。")
        records = [{"query": "任务", "response": response}]
        output = lambda: io.BytesIO(json.dumps(records, ensure_ascii=False).encode())
        self.assertEqual(doubao_cli.latest_reply(output()), "## 结论\n\n五院已经落地。")

    def test_direct_history_import_prepares_draft_with_images_and_local_warnings(self):
        self.relay.save_workflow(self.config["id"], "测试", self.link, "独立测试", [], "guided", 3, 20, 40,
                                 {"project": self.authorized, "session": "session_import"}, chatgpt_after_cli=True)
        config = self.relay.workflows()[0]
        task = self.relay.start(config, source="executor")
        self.assertTrue(task["history_import"])
        self.assertEqual(task["mode"], "manual")
        (self.authorized / "local image.png").write_bytes(b"image bytes")
        outside = self.authorized.parent / "unauthorized.png"
        outside.write_bytes(b"not authorized")
        raw = ("最新回复\n![原件](<local image.png>)\n`local image.png`\n"
               f"![外部](<{outside}>)\n[在线](https://p6-flow-sign.byteimg.com/figure.png?signature=example)")

        def fetch(source, directory, number):
            self.assertTrue(doubao_cli.doubao_image_url(source))
            path = directory / "remote.png"
            path.write_bytes(b"downloaded original")
            return path

        with patch.object(doubao_cli, "read_latest", return_value=raw) as export, \
                patch.object(doubao_cli, "download_image", side_effect=fetch):
            reply, history = self.relay.read_doubao_history(config)
        export.assert_called_once_with(str(self.authorized.resolve()), "session_import")
        task = self.relay.capture(task, reply, "executor", history=history)
        self.assertEqual((task["state"], task["draft"]["text"]), ("draft", raw))
        files = task["draft"]["files"]
        self.assertEqual([self.relay.file_path(item).read_bytes() for item in files], [b"image bytes", b"downloaded original"])
        self.assertEqual(len(task["draft"]["warnings"]), 1)
        self.assertFalse(doubao_cli.doubao_image_url("https://p6-flow-sign.byteimg.com.evil.test/a.png"))

    def test_chatgpt_history_import_attaches_images_before_the_manual_draft(self):
        config = self.workflow("反向", "manual")
        task = self.relay.start(config, source="planner")
        self.assertTrue(task["chatgpt_import"])
        self.assertEqual((task["state"], task["mode"]), ("planning", "manual"))
        folder = self.directory / "web-reads" / "run"
        folder.mkdir(parents=True)
        (folder / "chatgpt-image-01.png").write_bytes(b"chatgpt image bytes")
        item = self.relay.cache_file(folder / "chatgpt-image-01.png", [folder])
        task = self.relay.capture(task, "最新回复\n\n正文", "planner",
                                  history={"files": [item], "warnings": ["图片 2 · 无法读取图片"]})
        self.assertEqual((task["state"], task["draft"]["target"]), ("draft", "executor"))
        self.assertEqual([self.relay.file_path(file).read_bytes() for file in task["draft"]["files"]],
                         [b"chatgpt image bytes"])
        self.assertEqual(len(task["draft"]["warnings"]), 1)
        self.assertIn("部分图片", task["reason"])

        task = self.relay.start(self.workflow("反向失败", "manual"), source="planner")
        task = self.relay.planner_history_problem(task, "请先在专用浏览器登录 ChatGPT")
        self.assertEqual(task["state"], "planning")
        self.assertIn("ChatGPT 最新回复", task["reason"])
        task = self.relay.capture(task, "手动粘贴的回复", "planner")
        self.assertEqual((task["state"], task["reason"]), ("draft", ""))

    def test_plain_windows_paths_are_read_as_image_references(self):
        text = ("产物：\nC:\\workspace\\a\\grid shot.PNG\nPath: C:\\workspace\\a\\grid shot.PNG\n"
                "日志 C:\\workspace\\a\\build.log\nD:/art/b.jpg\n")
        self.assertEqual(list(doubao_cli.windows_image_paths(text)),
                         ["C:\\workspace\\a\\grid shot.PNG", "D:/art/b.jpg"])

    def test_plain_reply_paths_attach_inside_roots_and_warn_outside(self):
        self.relay.save_workflow(self.config["id"], "测试", self.link, "独立测试", [], "guided", 3, 20, 40,
                                 {"project": self.authorized, "session": "session_paths"})
        config = self.relay.workflows()[0]
        task = self.relay.start(config, source="executor")
        inside = self.authorized / "grid shot.png"
        inside.write_bytes(b"grid bytes")
        outside = self.authorized.parent / "outside shot.png"
        outside.write_bytes(b"outside bytes")
        raw = f"产物：\n{inside}\nPath: {inside}\n外部 {outside}\n无关 {self.authorized / 'readme.md'}"
        with patch.object(doubao_cli, "read_latest", return_value=raw):
            reply, history = self.relay.read_doubao_history(config)
        self.assertEqual(reply, raw)
        task = self.relay.capture(task, reply, "executor", history=history)
        self.assertEqual([self.relay.file_path(item).read_bytes() for item in task["draft"]["files"]],
                         [b"grid bytes"])
        self.assertEqual(len(task["draft"]["warnings"]), 1)
        self.assertIn("授权目录", task["draft"]["warnings"][0])

    def test_blocked_report_goes_to_planner_and_repeat_instruction_is_held(self):
        task = self.plan_ready()
        task = self.send(self.relay.capture(task, self.plan(task, "EXECUTE", "先\r\n检查"), "planner"))
        blocked = self.relay.capture(task, self.result(task, "BLOCKED", "YES"), "executor")
        # 执行方说“受阻、要授权”先给规划方自己消化，不直接把人叫起来。
        self.assertEqual(blocked["state"], "draft")
        self.assertEqual(blocked["draft"]["target"], "planner")
        self.assertIn("先自己消化", blocked["draft"]["text"])
        reviewing = self.send(blocked)
        self.assertEqual(reviewing["state"], "reviewing")
        # 同一个要求换个换行再提一次：识别成重复指令，停下来而不是让豆包白跑一遍。
        duplicate = self.relay.capture(reviewing, self.plan(reviewing, "REWORK", "先\n检查", 2), "planner")
        self.assertEqual(duplicate["state"], "paused")
        self.assertIn("相同", duplicate["reason"])
        task = self.relay.control(duplicate, "resume")
        timeout = self.relay.expire(dict(task, round_at=0))
        self.assertEqual(timeout["state"], "paused")
        # 超时后点“继续”不再把人挡在门外：流程自己续 30 分钟再跑。
        task = self.relay.control(timeout, "resume")
        self.assertEqual(task["state"], "reviewing")

    def test_malformed_reply_is_asked_again_before_bothering_the_human(self):
        task = self.plan_ready()
        broken = self.relay.capture(task, "我改好了，你看看吧。", "planner")
        self.assertEqual(broken["state"], "draft")
        self.assertEqual(broken["draft"]["kind"], "repair")
        self.assertIn("没有通过协议校验", broken["draft"]["text"])
        self.assertEqual(broken["auto_retry"], 1)
        again = self.relay.capture(self.send(broken), "还是我改好了。", "planner")
        self.assertEqual(again["auto_retry"], 2)
        # 次数用完后不再自动回问，交给人看清楚到底发生了什么。
        held = self.relay.capture(self.send(again), "我就是不改格式。", "planner")
        self.assertEqual(held["state"], "paused")
        self.assertIn("协议", held["reason"])

    def test_single_attachments_partial_export_and_authorization(self):
        task = self.relay.start(self.workflow("手动", "manual"), source="executor")
        task = self.relay.capture(task, "原始 Markdown\n\n# 标题", "executor")
        source = self.authorized / "测试.log"
        source.write_bytes(b"actual local file")
        outside = self.authorized.parent / "another.log"
        outside.write_text("outside", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.relay.cache_file(outside, task["config"]["roots"])
        item = self.relay.cache_file(source, task["config"]["roots"])
        self.assertEqual(item["sha256"], hashlib.sha256(source.read_bytes()).hexdigest())
        with self.assertRaises(ValueError):
            self.relay.save_draft(task, "重复", [item, item])
        task = self.relay.save_draft(task, "编辑后的文本", [item])
        task = self.relay.record_partial(self.relay.copy_ready(task))
        self.assertEqual(task["state"], "stopped")
        target = self.directory / "export.zip"
        self.relay.export_workflow(task["config"], target)
        with ZipFile(target) as archive:
            self.assertEqual(archive.read(f"files/{item['sha256']}/{item['name']}"), source.read_bytes())
            records = json.loads(archive.read("记录.json"))["tasks"][0]["events"]
        self.assertEqual([r["data"]["raw"] for r in records if r["kind"] == "captured"], ["原始 Markdown\n\n# 标题"])
        self.assertTrue(any(r["kind"] == "partial" and r["data"]["text"] == "编辑后的文本" for r in records))

    def test_draft_preserves_code_indentation_and_checks_cached_bytes(self):
        task = self.plan_ready()
        prompt = "    indented line\n\tindented with tab"
        task = self.relay.capture(task, self.plan(task, "EXECUTE", prompt), "planner")
        self.assertTrue(task["draft"]["text"].startswith(prompt))
        source = self.authorized / "code.py"
        source.write_bytes(b"pass")
        file = self.relay.cache_file(source, task["config"]["roots"])
        task = self.relay.save_draft(task, task["draft"]["text"], [file])
        self.relay.file_path(file).write_bytes(b"fail")
        with self.assertRaisesRegex(ValueError, "已变化"):
            self.relay.copy_ready(task)
        self.assertEqual(self.relay.get_tasks(self.config["id"])[0]["state"], "draft")

    def cli_task(self, name, session=""):
        workflow = self.relay.save_workflow(
            None, name, self.link, "CLI 测试", [], "manual", 3, 20, 40,
            dict(project=str(self.authorized), session=session),
        )
        config = next(record for record in self.relay.workflows() if record["id"] == workflow)
        return self.relay.capture(self.relay.start(config), "合成草稿", "planner")

    def cli_receipt(self, task, session, raw="任务已完成", extra=None):
        logs = self.relay.cli_logs(task)
        logs.mkdir(parents=True, exist_ok=True)
        final = dict(type="result", subtype="success", is_error=False, session_id=session,
                     result=dict(type="text", content=raw))
        events = [dict(type="system", subtype="init", session_id=session)]
        if extra:
            events.append(extra)
        events.append(final)
        (logs / "stdout.jsonl").write_text("[INFO] CLI startup\n" + "\n".join(json.dumps(item) for item in events),
                                           encoding="utf-8")
        (logs / "exit.json").write_text('{"exit_code":0}', encoding="utf-8")

    def opencode_task(self, name, session="", model=""):
        workflow = self.relay.save_workflow(
            None, name, self.link, "OpenCode 测试", [], "manual", 3, 20, 40,
            dict(project=str(self.authorized), session=session, model=model),
            executor_type="opencode",
        )
        config = next(record for record in self.relay.workflows() if record["id"] == workflow)
        return self.relay.capture(self.relay.start(config), "合成草稿", "planner")

    def opencode_receipt(self, task, session, raw="任务已完成", extra=None):
        logs = self.relay.cli_logs(task)
        logs.mkdir(parents=True, exist_ok=True)
        events = [
            {"type": "step_start", "sessionID": session, "part": {"type": "step-start"}},
            {"type": "text", "sessionID": session, "part": {"type": "text", "text": raw, "time": {}}},
            {"type": "step_finish", "sessionID": session, "part": {"type": "step-finish", "reason": "stop"}},
        ]
        if extra:
            events.insert(1, extra)
        (logs / "stdout.jsonl").write_text(
            "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in events), encoding="utf-8")
        (logs / "exit.json").write_text('{"exit_code":0}', encoding="utf-8")

    def test_cli_stage_scopes_inputs_and_recovers_completed_run(self):
        source = self.authorized / "trace.log"
        source.write_bytes(b"source")
        item = self.relay.cache_file(source, [self.authorized])
        task = self.cli_task("新 CLI 会话")
        task = self.relay.save_draft(task, task["draft"]["text"], [item])
        running = self.relay.copy_ready(task, cli=True)
        another = self.cli_task("第二个工作流")
        another_running = self.relay.copy_ready(another, cli=True)
        self.assertEqual(another_running["state"], "cli_running")
        project, output, prompt = doubao_cli.stage(running["config"]["cli"]["project"], running["draft"]["id"],
                                                   [item], self.relay.file_path, running["draft"]["text"])
        self.assertEqual(project, self.authorized.resolve())
        self.assertIn(b"trace.log", prompt)
        self.assertIn("交付附件最多 4 个".encode("utf-8"), prompt)
        self.assertIn("拼接成一张拼图".encode("utf-8"), prompt)
        self.assertIn("10 MB 以内的 mp4".encode("utf-8"), prompt)
        self.assertNotIn(str(self.directory).encode("utf-8"), prompt)
        staged = output.parent / "input" / "1" / "trace.log"
        self.assertEqual(staged.read_bytes(), source.read_bytes())
        self.assertIn(str(staged.resolve()).encode("utf-8"), prompt)
        self.assertIn(str(output.resolve()).encode("utf-8"), prompt)
        (output / "result.json").write_text('{"ok":true}', encoding="utf-8")
        (output / "unknown.exe").write_bytes(b"test placeholder")
        self.cli_receipt(running, "session-123456")
        restarted = Relay(self.directory)
        self.addCleanup(restarted.db.close)
        recovered = restarted.get_tasks(task["config"]["id"])[0]
        done = DoubaoDispatch(restarted).poll(recovered)
        self.assertEqual(done["state"], "draft")
        self.assertEqual(done["draft"]["target"], "planner")
        self.assertEqual([entry["name"] for entry in done["draft"]["files"]], ["result.json"])
        self.assertIn("unknown.exe", done["draft"]["text"])
        config = next(config for config in restarted.workflows() if config["id"] == done["config"]["id"])
        self.assertEqual(config["cli"]["session"], "session-123456")
        archive_path = self.directory / "cli-export.zip"
        restarted.export_workflow(config, archive_path)
        with ZipFile(archive_path) as archive:
            entry = f"cli-runs/{running['draft']['id']}/stdout.jsonl"
            self.assertIn(b"session-123456", archive.read(entry))

    def test_registry_defaults_and_reserves_future_adapter_slots(self):
        planners = runtime.planner_registry(self.relay)
        executor = runtime.executor_registry(self.relay).get({})
        planner = planners.get({})
        self.assertIsInstance(planner, PlannerAdapter)
        self.assertEqual(planner.kind, "chatgpt")
        self.assertIsInstance(executor, ExecutorAdapter)
        self.assertEqual(executor.kind, "doubao")
        with self.assertRaisesRegex(ValueError, "尚未接入"):
            planners.get({"planner": {"type": "gemini"}})
        self.assertIn("claude", {item["kind"] for item in runtime.available(runtime.PLANNERS)})
        self.assertIn("codex", {item["kind"] for item in runtime.available(runtime.EXECUTORS)})

    def test_workflow_records_provider_types_for_legacy_and_new(self):
        workflow = self.relay.save_workflow(
            None, "架构类型", self.link, "独立测试", [str(self.authorized)], "manual", 3, 20, 40,
            planner_type="chatgpt", executor_type="doubao")
        config = next(item for item in self.relay.workflows() if item["id"] == workflow)
        self.assertEqual(config["planner_type"], "chatgpt")
        self.assertEqual(config["executor_type"], "doubao")
        self.assertEqual(config["planner"]["type"], "chatgpt")
        self.assertEqual(config["executor"]["type"], "doubao")

    def test_cleanup_prunes_old_runs_and_unreferenced_cache_only(self):
        project = self.authorized.resolve()
        source = self.authorized / "keep.log"
        source.write_bytes(b"keep")
        item = self.relay.cache_file(source, [self.authorized])
        base = project / ".ai-relay"
        old_run = base / ("a" * 32)
        new_run = base / ("b" * 32)
        for run in (old_run, new_run):
            (run / "input" / "1").mkdir(parents=True)
            (run / "input" / "1" / "file.txt").write_text("x", encoding="utf-8")
        stamp = time.time() - 30 * 86400
        for path in [old_run, *old_run.rglob("*")]:
            os.utime(path, (stamp, stamp))
        self.cli_task("清理测试")
        task = self.cli_task("引用附件")
        self.relay.save_draft(task, "带附件", [item])
        self.assertEqual(maintenance.cleanup_staging(self.relay, days=7)["removed"], 1)
        self.assertFalse(old_run.exists())
        self.assertTrue(new_run.exists())
        old_cache = self.relay.directory / "files" / ("c" * 64)
        old_cache.mkdir(parents=True)
        (old_cache / "orphan.bin").write_bytes(b"orphan")
        for path in [old_cache, *old_cache.rglob("*")]:
            os.utime(path, (stamp, stamp))
        cache_dir = self.relay.file_path(item).parent
        for path in [cache_dir, *cache_dir.rglob("*")]:
            os.utime(path, (stamp, stamp))
        result = maintenance.cleanup_cache(self.relay, days=7)
        self.assertEqual(result["removed"], 1)
        self.assertFalse(old_cache.exists())
        self.assertTrue(self.relay.file_path(item).is_file())

    def test_cli_wrong_session_and_unknown_delivery_cannot_retry(self):
        task = self.cli_task("已有 CLI 会话", "session-expected")
        running = self.relay.copy_ready(task, cli=True)
        dispatch = DoubaoDispatch(self.relay)
        self.assertEqual(dispatch.poll(running), running)
        with doubao_cli.claim(self.relay.cli_logs(running)):
            with self.assertRaisesRegex(ValueError, "另一个"):
                dispatch.takeover(running)
        self.cli_receipt(running, "session-other")
        paused = dispatch.poll(running)
        self.assertEqual(paused["state"], "cli_unknown")
        self.assertIn("绑定不一致", paused["reason"])
        with self.assertRaises(ValueError):
            self.relay.copy_ready(paused, cli=True)
        with self.assertRaises(ValueError):
            self.relay.resolve(paused, False)
        manual = self.relay.cli_takeover(paused)
        self.assertEqual(manual["state"], "executing")
        self.assertTrue(manual["cli_disabled"])

    def test_cli_run_without_receipt_is_recovered_from_log_result(self):
        running = self.relay.copy_ready(self.cli_task("无回执", "session-noreceipt"), cli=True)
        logs = self.relay.cli_logs(running)
        logs.mkdir(parents=True, exist_ok=True)
        finals = [
            {"type": "system", "subtype": "init", "session_id": "session-noreceipt"},
            {"type": "result", "session_id": "session-noreceipt", "subtype": "success", "is_error": False,
             "result": {"type": "text", "content": "本轮完成，正文在这里。"}},
        ]
        (logs / "stdout.jsonl").write_text("".join(json.dumps(item) + "\n" for item in finals), encoding="utf-8")
        stale = time.time() - 600
        os.utime(logs / "stdout.jsonl", (stale, stale))
        self.assertTrue(doubao_cli.has_result(logs / "stdout.jsonl"))
        done = DoubaoDispatch(self.relay).poll(running)
        self.assertEqual(done["state"], "draft")
        self.assertIn("本轮完成", done["draft"]["text"])

    def test_cli_run_without_receipt_or_result_becomes_recoverable(self):
        running = self.relay.copy_ready(self.cli_task("无回执无结果", "session-dead"), cli=True)
        logs = self.relay.cli_logs(running)
        logs.mkdir(parents=True, exist_ok=True)
        (logs / "stdout.jsonl").write_text(
            json.dumps({"type": "assistant", "session_id": "session-dead"}) + "\n", encoding="utf-8")
        stale = time.time() - 600
        os.utime(logs / "stdout.jsonl", (stale, stale))
        with patch.object(doubao_cli, "read_latest", side_effect=ValueError("豆包 CLI 未能导出绑定会话")):
            lost = DoubaoDispatch(self.relay).poll(running)
        self.assertEqual(lost["state"], "cli_unknown")
        self.assertIn("补收", lost["reason"])
        self.assertEqual(lost["auto_retry"], 1)

    def test_silent_live_cli_is_never_closed_for_silence(self):
        """豆包一轮最长能跑两小时：进程还在，就算一小时没吭声也不能收掉它。"""
        running = self.relay.copy_ready(self.cli_task("卡死", "session-hung"), cli=True)
        logs = self.relay.cli_logs(running)
        logs.mkdir(parents=True, exist_ok=True)
        (logs / "stdout.jsonl").write_text(
            json.dumps({"type": "assistant", "session_id": "session-hung"}) + "\n", encoding="utf-8")
        stale = time.time() - 3600
        os.utime(logs / "stdout.jsonl", (stale, stale))
        output = Path(running["config"]["cli"]["project"]) / ".ai-relay" / running["draft"]["id"] / "output"
        output.mkdir(parents=True, exist_ok=True)
        (output / "SL02-报告.md").write_text("# 报告\n草浪已改", encoding="utf-8")
        os.utime(output / "SL02-报告.md", (stale, stale))
        os.utime(output, (stale, stale))

        dispatch = DoubaoDispatch(self.relay)
        hung = Mock(pid=4321)
        hung.poll.return_value = None
        dispatch.processes[running["id"]] = hung
        with patch.object(doubao_cli, "stop") as stopped, \
                patch("cli_dispatch.cpu_seconds", return_value=0.0):
            kept = dispatch.poll(self.relay.get_task(running["id"]))
        stopped.assert_not_called()
        self.assertEqual(kept["state"], "cli_running")
        self.assertEqual([e["kind"] for e in self.relay.events(kept["id"]) if e["kind"] == "sent"], [])

    def test_live_cli_past_the_round_limit_is_extended_not_killed(self):
        """到了单轮时限但进程还在跑：先加时交回人，不许直接把正在干活的 CLI 掐掉。"""
        running = self.relay.copy_ready(self.cli_task("超时还在跑", "session-slow"), cli=True)
        logs = self.relay.cli_logs(running)
        logs.mkdir(parents=True, exist_ok=True)
        (logs / "stdout.jsonl").write_text(
            json.dumps({"type": "assistant", "session_id": "session-slow"}) + "\n", encoding="utf-8")
        stale = time.time() - 7200
        os.utime(logs / "stdout.jsonl", (stale, stale))
        overdue = self.relay._change(running, "round_at", {}, round_at=time.time() - 3600)

        dispatch = DoubaoDispatch(self.relay)
        slow = Mock(pid=4323)
        slow.poll.return_value = None
        dispatch.processes[overdue["id"]] = slow
        with patch.object(doubao_cli, "stop") as stopped, \
                patch("cli_dispatch.cpu_seconds", return_value=0.0):
            kept = dispatch.poll(self.relay.get_task(overdue["id"]))
        stopped.assert_not_called()
        self.assertEqual(kept["state"], "cli_running")
        self.assertTrue(kept["manual_attention"])
        self.assertGreater(kept["round_extension"], overdue["round_at"])

    def test_orphan_with_live_pid_is_left_alone(self):
        """程序重启过、句柄丢了：落盘 pid 还活着就一直等，不许因为“日志安静很久”把它收掉。"""
        running = self.relay.copy_ready(self.cli_task("重启后还在跑", "session-live"), cli=True)
        logs = self.relay.cli_logs(running)
        logs.mkdir(parents=True, exist_ok=True)
        (logs / "stdout.jsonl").write_text(
            json.dumps({"type": "assistant", "session_id": "session-live"}) + "\n", encoding="utf-8")
        stale = time.time() - 3600
        os.utime(logs / "stdout.jsonl", (stale, stale))
        (logs / "pid.txt").write_text("4321", encoding="utf-8")

        dispatch = DoubaoDispatch(self.relay)
        with patch("cli_dispatch.pid_alive", return_value=True), \
                patch.object(doubao_cli, "claim", side_effect=OSError("busy")):
            kept = dispatch.poll(self.relay.get_task(running["id"]))
        self.assertEqual(kept["state"], "cli_running")

    def test_cli_refused_tool_approval_is_not_success(self):
        running = self.relay.copy_ready(self.cli_task("CLI 审批", "session-approved"), cli=True)
        event = {"type": "user", "session_id": "session-approved", "message": {"content": [
            {"type": "tool_result", "is_error": True, "content": "approval_required"},
        ]}}
        self.cli_receipt(running, "session-approved", extra=event)
        paused = DoubaoDispatch(self.relay).poll(running)
        self.assertEqual(paused["state"], "cli_unknown")
        self.assertIn("需要人工确认", paused["reason"])

    def test_opencode_is_registered_as_a_real_executor(self):
        executor = runtime.executor_registry(self.relay).get({"executor_type": "opencode"})
        self.assertIsInstance(executor, OpencodeDispatch)
        self.assertIsInstance(executor, ExecutorAdapter)
        self.assertEqual(executor.kind, "opencode")
        enabled = {item["kind"]: item["enabled"] for item in runtime.available(runtime.EXECUTORS)}
        self.assertTrue(enabled["opencode"])
        self.assertFalse(enabled["codex"])

    def test_opencode_receipt_binds_session_and_lands_in_review(self):
        task = self.opencode_task("OpenCode 新会话")
        running = self.relay.copy_ready(task, cli=True)
        self.assertEqual(running["state"], "cli_running")
        self.assertEqual(running["config"]["cli"]["type"], "opencode")
        self.opencode_receipt(running, "ses_0123456789abcdef", "本轮做完了")
        done = OpencodeDispatch(self.relay).poll(running)
        self.assertEqual(done["state"], "draft")
        self.assertEqual(done["draft"]["target"], "planner")
        self.assertIn("本轮做完了", done["draft"]["text"])
        config = next(record for record in self.relay.workflows() if record["id"] == done["config"]["id"])
        self.assertEqual(config["executor_type"], "opencode")
        self.assertEqual(config["cli"]["session"], "ses_0123456789abcdef")

    def test_opencode_error_event_is_not_a_success(self):
        running = self.relay.copy_ready(self.opencode_task("OpenCode 报错", "ses_error00001"), cli=True)
        error = {"type": "error", "sessionID": "ses_error00001",
                 "error": {"name": "UnknownError", "data": {"message": "Model not found: opencode/nope"}}}
        self.opencode_receipt(running, "ses_error00001", extra=error)
        paused = OpencodeDispatch(self.relay).poll(running)
        self.assertEqual(paused["state"], "cli_unknown")
        self.assertIn("Model not found", paused["reason"])

    def test_bind_executor_switches_workflow_to_opencode(self):
        workflow_id = self.relay.save_workflow(None, "网页端换执行端", self.link, "独立测试", [],
                                               "manual", 3, 20, 40,
                                               {"project": self.authorized, "session": "session_bind"})
        bound = self.relay.bind_executor(workflow_id, "opencode", self.authorized,
                                         session="ses_switch000001",
                                         model="opencode/gemini-3-flash")
        self.assertEqual(bound["executor_type"], "opencode")
        self.assertEqual(bound["executor"]["type"], "opencode")
        self.assertEqual(bound["cli"]["session"], "ses_switch000001")
        self.assertEqual(bound["cli"]["model"], "opencode/gemini-3-flash")
        self.assertEqual(bound["mode"], "manual")
        self.assertEqual(bound["rounds"], 3)
        reopened = next(item for item in self.relay.workflows() if item["id"] == workflow_id)
        self.assertEqual(runtime.executor_kind(reopened), "opencode")
        with self.assertRaises(ValueError):
            self.relay.bind_executor(workflow_id, "opencode", self.authorized, model="gemini-3-flash")
        with self.assertRaises(ValueError):
            self.relay.bind_executor(workflow_id, "opencode", "F:\\")

    def test_opencode_wrong_session_is_rejected(self):
        running = self.relay.copy_ready(self.opencode_task("OpenCode 会话校验", "ses_expected0001"), cli=True)
        self.opencode_receipt(running, "ses_other000001")
        paused = OpencodeDispatch(self.relay).poll(running)
        self.assertEqual(paused["state"], "cli_unknown")
        self.assertIn("绑定不一致", paused["reason"])

    def test_opencode_denied_tool_is_attention_not_delivery(self):
        running = self.relay.copy_ready(self.opencode_task("OpenCode 授权", "ses_denied00001"), cli=True)
        denied = {"type": "tool_use", "sessionID": "ses_denied00001",
                  "part": {"type": "tool", "tool": "bash", "callID": "call_1",
                           "state": {"status": "error", "output": "permission denied by user"}}}
        self.opencode_receipt(running, "ses_denied00001", extra=denied)
        paused = OpencodeDispatch(self.relay).poll(running)
        self.assertEqual(paused["state"], "cli_unknown")
        self.assertIn("授权", paused["reason"])

    def test_opencode_stage_scopes_output_and_caps_prompt(self):
        (self.authorized / "trace.log").write_bytes(b"source")
        item = self.relay.cache_file(self.authorized / "trace.log", [self.authorized])
        project, output, payload = opencode_cli.stage(
            str(self.authorized.resolve()), "run-opencode", [item], self.relay.file_path, "做点活")
        self.assertEqual(project, self.authorized.resolve())
        self.assertEqual(output.name, "output")
        self.assertIn(str(output.resolve()).encode("utf-8"), payload)
        self.assertIn("交付附件最多 4 个".encode("utf-8"), payload)
        with self.assertRaises(ValueError):
            opencode_cli.stage(str(self.authorized.resolve()), "run-opencode-2", [], self.relay.file_path,
                               "字" * (opencode_cli.MAX_INPUT_CHARS + 1))

    def test_opencode_arguments_keep_model_and_auto_switch(self):
        args = opencode_cli.arguments({"session": "ses_abc12345", "model": "opencode/gemini-3-flash"}, "干活")
        self.assertEqual(args[0], "run")
        self.assertIn("--format", args)
        self.assertIn("json", args)
        self.assertIn("--session", args)
        self.assertIn("--model", args)
        self.assertIn("--auto", args)
        self.assertEqual(args[-1], "干活")
        quiet = opencode_cli.arguments({"session": "", "auto": False}, "干活")
        self.assertNotIn("--auto", quiet)
        with self.assertRaises(ValueError):
            opencode_cli.arguments({"model": "gemini-3-flash"}, "干活")
        with self.assertRaises(ValueError):
            opencode_cli.arguments({"session": "坏 会话"}, "干活")

    def test_opencode_dispatch_polls_a_real_process_to_review(self):
        task = self.opencode_task("OpenCode 实进程")
        script = Path(self.workspace.name) / "fake_opencode.py"
        script.write_text(
            "import json, sys\n"
            "sid = sys.argv[1]\n"
            "for event in (\n"
            "    {'type': 'step_start', 'sessionID': sid, 'part': {'type': 'step-start'}},\n"
            "    {'type': 'text', 'sessionID': sid, 'part': {'type': 'text', 'text': '真实进程交付'}},\n"
            "    {'type': 'step_finish', 'sessionID': sid, 'part': {'type': 'step-finish', 'reason': 'stop'}},\n"
            "):\n"
            "    print(json.dumps(event, ensure_ascii=False), flush=True)\n",
            encoding="utf-8")

        def fake_start(argv, project, binding, payload, logs):
            stdout = (logs / "stdout.jsonl").open("wb")
            stderr = (logs / "stderr.log").open("wb")
            self.addCleanup(stdout.close)
            self.addCleanup(stderr.close)
            return subprocess.Popen([sys.executable, str(script), "ses_real000001"], cwd=str(project),
                                    stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr)

        with patch.object(opencode_cli, "command", return_value=["opencode"]), \
                patch.object(opencode_cli, "start", side_effect=fake_start):
            dispatch = OpencodeDispatch(self.relay)
            started = dispatch.dispatch(task)
            self.assertEqual(started["state"], "cli_running")
            for _ in range(100):
                done = dispatch.poll(started)
                if done["state"] != "cli_running":
                    break
                time.sleep(0.05)
        self.assertEqual(done["state"], "draft")
        self.assertIn("真实进程交付", done["draft"]["text"])
        config = next(record for record in self.relay.workflows() if record["id"] == done["config"]["id"])
        self.assertEqual(config["cli"]["session"], "ses_real000001")

    def test_opencode_read_latest_takes_last_assistant_text(self):
        exported = {
            "info": {"id": "ses_0123456789abcdef", "title": "测试"},
            "messages": [
                {"type": "user", "text": "第一问"},
                {"type": "assistant", "content": [
                    {"type": "reasoning", "text": "想一想"},
                    {"type": "text", "text": "旧答复"}]},
                {"type": "user", "text": "第二问"},
                {"type": "assistant", "content": [
                    {"type": "tool", "name": "bash"},
                    {"type": "text", "text": "新答复"},
                    {"type": "text", "text": "第二段"}]},
            ],
        }

        def fake_run(argv, **kwargs):
            kwargs["stdout"].write(json.dumps(exported, ensure_ascii=False).encode("utf-8"))
            return Mock(returncode=0)

        with patch.object(opencode_cli, "command", return_value=["opencode"]), \
                patch.object(opencode_cli.subprocess, "run", side_effect=fake_run):
            raw = opencode_cli.read_latest(str(self.authorized), "ses_0123456789abcdef")
        self.assertEqual(raw, "新答复\n\n第二段")

    def antigravity_task(self, name, session="", model=""):
        workflow = self.relay.save_workflow(
            None, name, self.link, "Antigravity 测试", [], "manual", 3, 20, 40,
            dict(project=str(self.authorized), session=session, model=model),
            executor_type="antigravity",
        )
        config = next(record for record in self.relay.workflows() if record["id"] == workflow)
        return self.relay.capture(self.relay.start(config), "合成草稿", "planner")

    def antigravity_receipt(self, task, session, raw="任务已完成", status="SUCCESS"):
        logs = self.relay.cli_logs(task)
        logs.mkdir(parents=True, exist_ok=True)
        envelope = {"conversation_id": session, "status": status, "response": raw,
                    "duration_seconds": 3.9, "num_turns": 1}
        (logs / "stdout.jsonl").write_text(json.dumps(envelope, ensure_ascii=False) + "\n",
                                           encoding="utf-8")
        (logs / "exit.json").write_text('{"exit_code":0}', encoding="utf-8")

    def test_antigravity_is_registered_as_a_real_executor(self):
        executor = runtime.executor_registry(self.relay).get({"executor_type": "antigravity"})
        self.assertIsInstance(executor, AntigravityDispatch)
        self.assertIsInstance(executor, ExecutorAdapter)
        self.assertEqual(executor.kind, "antigravity")
        self.assertEqual(executor.label, "Antigravity")
        enabled = {item["kind"]: item["enabled"] for item in runtime.available(runtime.EXECUTORS)}
        self.assertTrue(enabled["antigravity"])

    def test_antigravity_conversation_is_found_before_any_receipt(self):
        home = self.directory / "agy-bind"
        (home / "conversations").mkdir(parents=True)
        stale = home / "conversations" / "11111111-2222-3333-4444-555555555555.db"
        stale.write_bytes(b"old")
        os.utime(stale, (time.time() - 3600, time.time() - 3600))
        fresh = home / "conversations" / "b72fa75e-0665-4310-afcd-dd5d7b363d48.db"
        fresh.write_bytes(b"new")
        with patch.dict(os.environ, {"ANTIGRAVITY_CLI_HOME": str(home)}):
            found = antigravity_cli.started_session(time.time() - 2)
            empty = antigravity_cli.started_session(time.time() + 60, timeout=0.2)
        self.assertEqual(found, "b72fa75e-0665-4310-afcd-dd5d7b363d48")
        self.assertEqual(empty, "")

    def test_antigravity_reads_conversation_from_its_own_log(self):
        home = self.directory / "agy-log"
        home.mkdir()
        log = self.directory / "agy.log"
        log.write_text(
            "I1203 11:29:13.500000 68 server.go:2723] Starting language server process\n"
            "I1203 11:29:19.589884 1 server.go:1269] Created conversation "
            "b72fa75e-0665-4310-afcd-dd5d7b363d48 (backend=BACKEND_TYPE_UNSPECIFIED)\n",
            encoding="utf-8",
        )
        with patch.dict(os.environ, {"ANTIGRAVITY_CLI_HOME": str(home)}):
            found = antigravity_cli.started_session(time.time(), log)
        self.assertEqual(found, "b72fa75e-0665-4310-afcd-dd5d7b363d48")

    def test_cli_bind_records_session_before_the_process_finishes(self):
        task = self.relay.copy_ready(self.antigravity_task("Antigravity 启动绑定"), cli=True)
        self.assertEqual(task["state"], "cli_running")
        self.assertEqual(task["config"]["cli"]["session"], "")
        bound = self.relay.cli_bind(task, "b72fa75e-0665-4310-afcd-dd5d7b363d48")
        self.assertEqual(bound["state"], "cli_running")
        self.assertEqual(bound["config"]["cli"]["session"], "b72fa75e-0665-4310-afcd-dd5d7b363d48")
        workflow = next(record for record in self.relay.workflows() if record["id"] == bound["config"]["id"])
        self.assertEqual(workflow["cli"]["session"], "b72fa75e-0665-4310-afcd-dd5d7b363d48")
        with self.assertRaisesRegex(ValueError, "另一个会话"):
            self.relay.cli_bind(bound, "99999999-8888-7777-6666-555555555555")

    def test_antigravity_receipt_binds_conversation_and_lands_in_review(self):
        task = self.antigravity_task("Antigravity 新会话")
        running = self.relay.copy_ready(task, cli=True)
        self.assertEqual(running["config"]["cli"]["type"], "antigravity")
        self.antigravity_receipt(running, "b72fa75e-0665-4310-afcd-dd5d7b363d48", "本轮做完了")
        done = AntigravityDispatch(self.relay).poll(running)
        self.assertEqual(done["state"], "draft")
        self.assertEqual(done["draft"]["target"], "planner")
        self.assertIn("本轮做完了", done["draft"]["text"])
        config = next(record for record in self.relay.workflows() if record["id"] == done["config"]["id"])
        self.assertEqual(config["cli"]["session"], "b72fa75e-0665-4310-afcd-dd5d7b363d48")

    def test_antigravity_non_success_status_is_not_a_delivery(self):
        running = self.relay.copy_ready(self.antigravity_task("Antigravity 报错", "11111111-2222-3333-4444-555555555555"),
                                        cli=True)
        self.antigravity_receipt(running, "11111111-2222-3333-4444-555555555555",
                                 "quota exhausted", status="ERROR")
        paused = AntigravityDispatch(self.relay).poll(running)
        self.assertEqual(paused["state"], "cli_unknown")
        self.assertIn("ERROR", paused["reason"])

    def test_antigravity_wrong_conversation_is_rejected(self):
        # 会话 ID 写错时 agy 只警告然后另开新会话，绝不能被当成原会话的结果。
        running = self.relay.copy_ready(
            self.antigravity_task("Antigravity 会话校验", "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"), cli=True)
        self.antigravity_receipt(running, "99999999-8888-7777-6666-555555555555")
        paused = AntigravityDispatch(self.relay).poll(running)
        self.assertEqual(paused["state"], "cli_unknown")
        self.assertIn("会话与绑定不一致", paused["reason"])

    def test_antigravity_arguments_keep_conversation_model_and_auto_switch(self):
        args = antigravity_cli.arguments({"session": "b72fa75e-0665-4310-afcd-dd5d7b363d48",
                                          "model": "gemini-4-hydrogen-high"}, "干活")
        self.assertEqual(args[0], "-p")
        self.assertIn("--output-format", args)
        self.assertIn("json", args)
        self.assertIn("--conversation", args)
        self.assertIn("--model", args)
        self.assertIn("--dangerously-skip-permissions", args)
        quiet = antigravity_cli.arguments({"session": "", "auto": False}, "干活")
        self.assertNotIn("--dangerously-skip-permissions", quiet)
        with self.assertRaises(ValueError):
            antigravity_cli.arguments({"model": "opencode/gemini-3-flash"}, "干活")
        with self.assertRaises(ValueError):
            antigravity_cli.arguments({"session": "坏 会话"}, "干活")

    def test_antigravity_stage_scopes_output_and_caps_prompt(self):
        project, output, payload = antigravity_cli.stage(
            str(self.authorized.resolve()), "a" * 32, [], self.relay.file_path, "做点事")
        self.assertEqual(project, self.authorized.resolve())
        self.assertEqual(output, project / ".ai-relay" / ("a" * 32) / "output")
        self.assertIn("交付附件最多 4 个".encode("utf-8"), payload)
        with self.assertRaises(ValueError):
            antigravity_cli.stage(str(self.authorized.resolve()), "b" * 32, [], self.relay.file_path,
                                  "长" * (antigravity_cli.MAX_INPUT_CHARS + 1))

    def test_antigravity_stage_can_reuse_the_same_draft(self):
        """重试复用同一草稿号：上一轮暂存目录还在，也得能再起一次（WinError 183 回归）。"""
        first, output, _ = antigravity_cli.stage(
            str(self.authorized.resolve()), "c" * 32, [], self.relay.file_path, "第一次")
        (output / "旧产物.md").write_text("上一轮", encoding="utf-8")
        again, output2, payload = antigravity_cli.stage(
            str(self.authorized.resolve()), "c" * 32, [], self.relay.file_path, "第二次")
        self.assertEqual(again, first)
        self.assertEqual(output2, output)
        self.assertEqual(list(output.iterdir()), [])
        self.assertIn("第二次".encode("utf-8"), payload)

    def test_quiet_cli_that_keeps_writing_delivery_is_not_called_hung(self) -> None:
        """agy 整轮不写 stdout：交付目录还在长，就不能判卡死。"""
        running = self.relay.copy_ready(self.cli_task("静默干活", "session-quiet"), cli=True)
        logs = self.relay.cli_logs(running)
        logs.mkdir(parents=True, exist_ok=True)
        (logs / "stdout.jsonl").write_text("", encoding="utf-8")
        stale = time.time() - 3600
        os.utime(logs / "stdout.jsonl", (stale, stale))
        output = Path(running["config"]["cli"]["project"]) / ".ai-relay" / running["draft"]["id"] / "output"
        output.mkdir(parents=True, exist_ok=True)
        (output / "正在写.md").write_text("# 进度", encoding="utf-8")

        dispatch = DoubaoDispatch(self.relay)
        alive = Mock(pid=4322)
        alive.poll.return_value = None
        dispatch.processes[running["id"]] = alive
        with patch.object(doubao_cli, "stop") as stopped:
            still = dispatch.poll(self.relay.get_task(running["id"]))
        stopped.assert_not_called()
        self.assertEqual(still["state"], "cli_running")

    def test_antigravity_read_latest_takes_last_model_step(self):
        home = self.directory / "agy-home"
        folder = home / "conversations"
        folder.mkdir(parents=True)
        session = "b72fa75e-0665-4310-afcd-dd5d7b363d48"

        def model_step(text):
            body = text.encode("utf-8")
            inner = b"\x0a" + bytes([len(body)]) + body
            return b"\xa2\x01" + bytes([len(inner)]) + inner

        connection = sqlite3.connect(folder / f"{session}.db")
        connection.execute("CREATE TABLE steps (idx integer primary key, step_type integer, step_payload blob)")
        connection.execute("INSERT INTO steps VALUES (1, 14, ?)", (b"user step",))
        connection.execute("INSERT INTO steps VALUES (2, 15, ?)", (model_step("旧答复"),))
        connection.execute("INSERT INTO steps VALUES (3, 15, ?)", (model_step("新答复"),))
        connection.commit()
        connection.close()
        with patch.dict(os.environ, {"ANTIGRAVITY_CLI_HOME": str(home)}):
            self.assertEqual(antigravity_cli.read_latest(str(self.authorized), session), "新答复")
            with self.assertRaisesRegex(ValueError, "找不到"):
                antigravity_cli.read_latest(str(self.authorized), "00000000-0000-0000-0000-000000000000")

    def test_antigravity_sessions_filter_by_workspace(self):
        home = self.directory / "agy-index"
        home.mkdir()
        connection = sqlite3.connect(home / "conversation_summaries.db")
        connection.execute(
            "CREATE TABLE conversation_summaries (conversation_id text, title text, preview text, "
            "workspace_uris text, last_modified_time text)")
        connection.execute("INSERT INTO conversation_summaries VALUES (?,?,?,?,?)",
                           ("b72fa75e-0665-4310-afcd-dd5d7b363d48", "", "本项目会话",
                            json.dumps([self.authorized.resolve().as_uri()]), "2026-12-02 14:40:23"))
        connection.execute("INSERT INTO conversation_summaries VALUES (?,?,?,?,?)",
                           ("99999999-8888-7777-6666-555555555555", "别的项目", "",
                            json.dumps([(self.directory / "other").as_uri()]), "2026-12-01 10:00:00"))
        connection.commit()
        connection.close()
        with patch.dict(os.environ, {"ANTIGRAVITY_CLI_HOME": str(home)}):
            records = antigravity_cli.sessions(str(self.authorized))
        self.assertEqual(records, [("b72fa75e-0665-4310-afcd-dd5d7b363d48", "本项目会话")])

    def test_antigravity_model_uses_bare_id_not_provider_slash_model(self):
        workflow = self.relay.save_workflow(
            None, "Antigravity 模型", self.link, "Antigravity 测试", [str(self.authorized)], "manual", 3, 20, 40,
            dict(project=str(self.authorized), session="", model="gemini-4-hydrogen-high"),
            executor_type="antigravity")
        config = next(item for item in self.relay.workflows() if item["id"] == workflow)
        self.assertEqual(config["cli"]["model"], "gemini-4-hydrogen-high")
        with self.assertRaises(ValueError):
            self.relay.save_workflow(
                None, "Antigravity 模型错", self.link, "Antigravity 测试", [str(self.authorized)], "manual",
                3, 20, 40, dict(project=str(self.authorized), session="", model="opencode/gemini-3-flash"),
                executor_type="antigravity")

    def test_antigravity_dispatch_polls_a_real_process_to_review(self):
        task = self.antigravity_task("Antigravity 实进程")
        script = Path(self.workspace.name) / "fake_agy.py"
        script.write_text(
            "import json\n"
            "print(json.dumps({'conversation_id': '11111111-2222-3333-4444-555555555555',\n"
            "                  'status': 'SUCCESS', 'response': '真实进程交付', 'num_turns': 1},\n"
            "                 ensure_ascii=False), flush=True)\n",
            encoding="utf-8")

        def fake_start(argv, project, binding, payload, logs):
            stdout = (logs / "stdout.jsonl").open("wb")
            stderr = (logs / "stderr.log").open("wb")
            self.addCleanup(stdout.close)
            self.addCleanup(stderr.close)
            return subprocess.Popen([sys.executable, str(script)], cwd=str(project),
                                    stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr)

        with patch.object(antigravity_cli, "command", return_value=["agy"]), \
                patch.object(antigravity_cli, "start", side_effect=fake_start):
            dispatch = AntigravityDispatch(self.relay)
            started = dispatch.dispatch(task)
            self.assertEqual(started["state"], "cli_running")
            for _ in range(100):
                done = dispatch.poll(started)
                if done["state"] != "cli_running":
                    break
                time.sleep(0.05)
        self.assertEqual(done["state"], "draft")
        self.assertIn("真实进程交付", done["draft"]["text"])
        config = next(record for record in self.relay.workflows() if record["id"] == done["config"]["id"])
        self.assertEqual(config["cli"]["session"], "11111111-2222-3333-4444-555555555555")

    def test_workflow_rejects_a_model_that_is_not_provider_slash_model(self):
        with self.assertRaises(ValueError):
            self.relay.save_workflow(
                None, "模型校验", self.link, "OpenCode 测试", [str(self.authorized)], "manual", 3, 20, 40,
                dict(project=str(self.authorized), session="", model="gemini-3-flash"),
                executor_type="opencode")

    def test_one_file_outside_roots_can_be_added_to_the_current_draft(self):
        config = self.workflow("单个文件授权", "manual")
        task = self.relay.start(config, source="executor")
        task = self.relay.capture(task, "豆包已完成的正文", "executor")
        source = self.authorized.parent / "cmp_bake.png"
        source.write_bytes(b"image fixture")
        another = self.authorized.parent / "another.png"
        another.write_bytes(b"other fixture")
        with self.assertRaises(AttachmentOutsideRoots) as check:
            self.relay.cache_file(source, config["roots"])
        with self.assertRaises(AttachmentOutsideRoots):
            self.relay.cache_file(another, config["roots"], approved_path=check.exception.path)
        item = self.relay.cache_file(source, config["roots"], approved_path=check.exception.path)
        saved = self.relay.save_draft(task, task["draft"]["text"], [item])
        reopened = Relay(self.directory)
        self.addCleanup(reopened.db.close)
        draft = reopened.get_task(saved["id"])["draft"]
        self.assertEqual(draft["text"], "豆包已完成的正文")
        self.assertEqual(reopened.file_path(draft["files"][0]).read_bytes(), source.read_bytes())
        self.assertEqual(reopened.get_task(saved["id"])["config"]["roots"], config["roots"])

    def test_chatgpt_reader_accepts_only_an_assistant_reply_when_awaiting_review(self):
        import chatgpt_web
        config = self.workflow("审阅读取", "manual")
        browser = chatgpt_web.ChatGPTWeb(self.relay)
        folder = self.directory / "web-reads" / "fixed"
        folder.mkdir(parents=True)
        receipt = {"status": "read", "reason": "", "role": "user", "text": "我自己刚发出去的草稿",
                   "images": [], "warnings": []}
        (folder / "result.json").write_text(json.dumps(receipt, ensure_ascii=False), encoding="utf-8")
        with patch.object(chatgpt_web, "uid", return_value="fixed"), \
                patch.object(chatgpt_web.subprocess, "run", return_value=Mock()):
            with self.assertRaisesRegex(ValueError, "还不是 ChatGPT"):
                browser.read(config, "assistant")
            text, history = browser.read(config)
        self.assertEqual(text, "我自己刚发出去的草稿")
        self.assertEqual(history["files"], [])
        receipt["role"] = "assistant"
        (folder / "result.json").write_text(json.dumps(receipt, ensure_ascii=False), encoding="utf-8")
        with patch.object(chatgpt_web, "uid", return_value="fixed"), \
                patch.object(chatgpt_web.subprocess, "run", return_value=Mock()):
            text, _ = browser.read(config, "assistant")
        self.assertEqual(text, "我自己刚发出去的草稿")

    def test_fill_ready_queues_composer_only_and_waits_for_human_send(self):
        task = self.relay.start(self.config, "填入网页草稿")
        filled = self.relay.fill_ready(task)
        self.assertEqual(filled["state"], "web_running")
        self.assertEqual(filled["draft"]["web_mode"], "fill")
        self.assertEqual(filled["draft"]["id"], task["draft"]["id"])
        waiting = self.relay.web_result(filled, "filled", "")
        self.assertEqual(waiting["state"], "pending")
        self.assertEqual(waiting["draft"]["web_mode"], "fill")
        self.assertIn("网页", waiting["reason"])
        sent = self.relay.resolve(waiting, True)
        self.assertEqual(sent["state"], "planning")
        self.assertIsNone(sent["draft"])
        self.assertEqual(self.relay.events(sent["id"])[-1]["kind"], "sent")

    def test_fill_ready_can_refill_a_pending_draft_and_keeps_its_state(self):
        pending = self.relay.copy_ready(self.relay.start(self.config, "待核对的草稿"))
        self.assertEqual(pending["state"], "pending")
        queued = self.relay.fill_ready(pending)
        self.assertEqual(queued["state"], "web_running")
        self.assertEqual(queued["draft"]["web_from"], "pending")
        failed = self.relay.web_result(queued, "clean", "输入框里已有未发送内容")
        self.assertEqual(failed["state"], "pending")
        self.assertEqual(failed["reason"], "输入框里已有未发送内容")

    def test_uncertain_send_that_failed_before_the_button_can_be_resent(self):
        task = self.relay.start(self.config, "第 5 轮审阅")
        queued = self.relay.copy_ready(task, web=True)
        self.assertEqual(queued["state"], "web_running")
        failed = self.relay.web_result(
            queued, "uncertain", "未识别到 ChatGPT 的本地文件选择器。请在保留的网页中查看附件状态。")
        self.assertEqual(failed["state"], "draft")

    def test_uncertain_send_after_the_button_waits_for_a_human(self):
        task = self.relay.start(self.config, "第 5 轮审阅")
        queued = self.relay.copy_ready(task, web=True)
        failed = self.relay.web_result(queued, "uncertain", "按下发送后没有拿到回执")
        self.assertEqual(failed["state"], "pending")

    def test_fill_ready_rejects_non_planner_or_busy_drafts(self):
        task = self.relay.start(self.config, "填入网页草稿")
        queued = self.relay.fill_ready(task)
        with self.assertRaises(ValueError):
            self.relay.fill_ready(task)
        restored = self.relay.web_result(queued, "clean", "无法识别 ChatGPT 输入框")
        self.assertEqual(restored["state"], "draft")
        sent = self.send(restored)
        self.assertEqual(sent["state"], "planning")
        with self.assertRaises(ValueError):
            self.relay.fill_ready(sent)

    def test_forced_web_send_ignores_auto_setting(self):
        self.relay.save_workflow(None, "手动", self.link, "独立测试", [str(self.authorized)],
                                 "guided", 3, 20, 40, chatgpt_auto=False)
        config = next(item for item in self.relay.workflows() if item["name"] == "手动")
        task = self.relay.start(config, "手动发送")
        with self.assertRaises(ValueError):
            self.relay.copy_ready(task, web=True)
        forced = self.relay.copy_ready(task, web=True, force=True)
        self.assertEqual(forced["state"], "web_running")

    def test_two_workflows_run_cli_tasks_in_parallel(self):
        def cli_workflow(name):
            self.relay.save_workflow(None, name, self.link, "独立测试", [str(self.authorized)],
                                     "manual", 3, 20, 40,
                                     cli={"project": str(self.authorized), "session": ""})
            config = next(item for item in self.relay.workflows() if item["name"] == name)
            return self.relay.capture(self.relay.start(config, ""), "合成草稿", "planner")

        first = self.relay.copy_ready(cli_workflow("并行甲"), cli=True)
        second = self.relay.copy_ready(cli_workflow("并行乙"), cli=True)
        self.assertEqual((first["state"], second["state"]), ("cli_running", "cli_running"))

    def test_web_receipt_resolves_after_reopen_and_retry_has_new_id(self):
        task = self.relay.start(self.config, "网页自动发送")
        queued = self.relay.copy_ready(task, web=True)
        self.assertEqual(queued["state"], "web_running")
        clean = self.relay.web_result(queued, "clean", "需要登录")
        self.assertEqual(clean["state"], "draft")
        retried = self.relay.copy_ready(clean, web=True)
        self.assertNotEqual(self.relay.web_logs(retried), self.relay.web_logs(queued))
        logs = self.relay.web_logs(retried)
        logs.mkdir(parents=True)
        (logs / "result.json").write_text('{"status":"sent","reason":""}', encoding="utf-8")
        reopened = Relay(self.directory)
        self.addCleanup(reopened.db.close)
        finished = ChatGPTWeb(reopened).poll(reopened.get_task(retried["id"]))
        self.assertEqual(finished["state"], "planning")
        self.assertEqual(reopened.events(finished["id"])[-1]["data"]["channel"], "web")

    def test_missing_web_receipt_stays_blocked_until_user_verifies(self):
        running = self.relay.copy_ready(self.relay.start(self.config, "网页自动发送"), web=True)
        browser = ChatGPTWeb(self.relay)
        self.assertEqual(browser.poll(running), running)
        with self.assertRaises(ValueError):
            self.relay.copy_ready(running, web=True)
        pending = browser.cancel(running, "发送可能已经发生")
        self.assertEqual(pending["state"], "pending")
        with self.assertRaises(ValueError):
            self.relay.copy_ready(pending, web=True)
        unsent = self.relay.resolve(pending, False)
        self.assertEqual(unsent["state"], "draft")

    def test_web_preflight_failure_restores_draft_without_closing_browser(self):
        task = self.relay.copy_ready(self.relay.start(self.config, "正在发送的草稿"), web=True)
        browser = ChatGPTWeb(self.relay)
        original_process = Mock()
        original_process.poll.return_value = None
        browser.process = original_process
        browser.task_id = task["id"]
        browser.lock = browser.acquire()
        self.addCleanup(browser.close_setup)
        logs = self.relay.web_logs(task)
        logs.mkdir(parents=True)
        receipt = {"status": "clean", "reason": "网页返回 HTTP 403", "keep_open": True}
        (logs / "result.json").write_text(json.dumps(receipt), encoding="utf-8")
        recovered = browser.poll(task)
        self.assertEqual(recovered["state"], "draft")
        self.assertEqual(recovered["draft"]["text"], task["draft"]["text"])
        self.assertEqual(recovered["reason"], "网页返回 HTTP 403")
        self.assertIs(browser.process, original_process)
        self.assertIsNone(browser.task_id)
        original_process.terminate.assert_not_called()
        with self.assertRaisesRegex(ValueError, "正在使用"):
            browser.acquire()


    def test_capture_keeps_chatgpt_message_id(self):
        workflow = self.workflow("消息编号", "manual")
        task = self.relay.start(workflow, "", "planner")
        captured = self.relay.capture(task, "原始回复", "planner",
                                     history={"files": [], "warnings": [], "message_id": "msg_test_01"})
        event = next(item for item in self.relay.events(task["id"]) if item["kind"] == "captured")
        self.assertEqual(event["data"].get("message_id"), "msg_test_01")
        self.assertEqual(captured["state"], "draft")

    def test_run_id_survives_after_the_draft_is_cleared(self):
        running = self.relay.copy_ready(self.cli_task("输出目录"), cli=True)
        run = running["draft"]["id"]
        self.assertEqual(self.relay.run_id(running), run)
        cleared = dict(running, draft=None)
        self.assertEqual(self.relay.run_id(cleared), run)

    def test_timings_roll_up_task_story_and_project(self):
        task = self.relay.start(self.config, "目标", "planner")
        task_id = task["id"]
        base = time.time() + 100_000  # 放在真实事件之后，min/max 才按合成时间轴算
        with self.relay.db:
            self.relay.db.execute("DELETE FROM events WHERE task=?", (task_id,))
        events = [
            ("start", base, {"round": 1}),
            ("web_started", base + 10, {"target": "planner", "round": 1}),
            ("captured", base + 40, {"round": 1}),
            ("cli_started", base + 50, {"target": "executor", "round": 1}),
            ("captured", base + 110, {"round": 1}),
            ("accepted", base + 120, {"round": 1}),
        ]
        with self.relay.db:
            for kind, at, data in events:
                self.relay.db.execute("INSERT INTO events(task, at, kind, data) VALUES (?, ?, ?, ?)",
                                      (task_id, at, kind, encode(data)))
            row = self.relay.db.execute("SELECT data FROM tasks WHERE id=?", (task_id,)).fetchone()
            stored = json.loads(row["data"])
            stored["state"] = "accepted"
            self.relay.db.execute("UPDATE tasks SET data=? WHERE id=?", (encode(stored), task_id))
        timing = self.relay.timings(self.config["id"], now=base + 999)
        row = timing["rows"][0]
        self.assertAlmostEqual(row["seconds"], 120)
        self.assertAlmostEqual(row["executor"], 60)
        self.assertAlmostEqual(row["review"], 30)
        self.assertAlmostEqual(timing["seconds"], 120)
        self.assertEqual(timing["tasks"], 1)
        self.assertEqual(timing["items"][0]["tasks"], 1)

    def test_prompts_enforce_convergence_and_invest(self):
        planner = protocol.planner_prompt("wf", "task", "做一个最小闭环")
        self.assertIn("INVEST", planner)
        self.assertIn("每次只下发一个任务", planner)
        self.assertIn("方案讨论最多 1 轮", planner)
        review = protocol.review_prompt("wf", "task", 3, "执行报告", 3)
        self.assertIn("禁止 REWORK", review)
        self.assertIn("验收标准", review)
        self.assertIn("10 MB 以内的 mp4", review)
        self.assertIn("10 MB 以内的 mp4", planner)
        executor = protocol.executor_prompt("wf", "task", 3, "只做一个任务")
        self.assertIn("只执行这一个任务", executor)
        self.assertIn("交付物写入", executor)

    def test_run_mode_switch_keeps_protocol_mode(self):
        task = self.relay.start(self.config, "目标", "planner")
        before = task["mode"]
        switched = self.relay.set_run_mode(task, self.config, "manual")
        self.assertEqual(switched["mode"], before)
        self.assertEqual(switched["config"]["run_mode"], "manual")
        self.assertFalse(switched["config"]["chatgpt_auto"])
        workflow = next(item for item in self.relay.workflows() if item["id"] == self.config["id"])
        self.assertEqual(workflow["run_mode"], "manual")

    def test_attention_does_not_change_protocol_mode(self):
        task = self.relay.start(self.config, "目标", "planner")
        held = self.relay.attention(task, "读取不到新回复")
        self.assertTrue(held["manual_attention"])
        self.assertEqual(held["mode"], task["mode"])
        cleared = self.relay.clear_attention(held, mode="auto", step_manual=False)
        self.assertFalse(cleared["manual_attention"])
        self.assertEqual(cleared["mode"], task["mode"])

    def test_board_creates_six_columns_and_keeps_workflow_out_of_columns(self):
        board = self.relay.board(None)
        self.assertEqual([column["key"] for column in board["columns"]],
                         ["backlog", "design", "ready", "running", "review", "done"])
        # 工作流是自动流程，只进顶部流程条，不占看板工作项列。
        self.assertEqual(board["count"], 0)
        self.assertEqual([flow["type"] for flow in board["flows"]], ["workflow"])

    def test_story_move_needs_evidence_for_model_and_approval_for_design(self):
        story = self.relay.save_item(self.config, {"title": "村庄入口可交互", "type": "story"})
        with self.assertRaises(ValueError):
            self.relay.move_item(story["id"], "design", actor="chatgpt")
        moved = self.relay.move_item(
            story["id"], "design", actor="chatgpt",
            evidence={"files": ["village.tscn"], "checks": "场景可加载"})
        self.assertEqual(moved["status"], "design")
        with self.assertRaises(ValueError):
            self.relay.move_item(story["id"], "ready", actor="chatgpt",
                                 evidence={"files": ["story.md"]})
        approved = self.relay.move_item(story["id"], "ready", actor="chatgpt", approved=True,
                                        evidence={"files": ["design.md"], "note": "人工已看方案"})
        self.assertEqual(approved["status"], "ready")
        with self.assertRaises(ValueError):
            self.relay.move_item(story["id"], "running", actor="chatgpt")
        running = self.relay.move_item(story["id"], "running", actor="chatgpt",
                                       evidence={"task": "执行切片已指派", "checks": "准备就绪"})
        self.assertEqual(running["status"], "running")

    def test_running_column_is_wip_limited_and_done_needs_human(self):
        first = self.relay.save_item(self.config, {"title": "第一张", "status": "ready"})
        second = self.relay.save_item(self.config, {"title": "第二张", "status": "ready"})
        self.relay.move_item(first["id"], "running", actor="system")
        with self.assertRaises(ValueError):
            self.relay.move_item(second["id"], "running", actor="system")
        self.relay.move_item(first["id"], "review", actor="system", evidence={"logs": "测试通过"})
        with self.assertRaises(ValueError):
            self.relay.move_item(first["id"], "done", actor="chatgpt", approved=True,
                                 evidence={"logs": "自证通过"})
        done = self.relay.move_item(first["id"], "done", actor="human", approved=True,
                                    note="人工签收")
        self.assertEqual(done["status"], "done")

    def test_blocked_item_must_be_unblocked_before_moving(self):
        story = self.relay.save_item(self.config, {"title": "需要确认的故事"})
        self.relay.block_item(story["id"], "缺少验收标准")
        with self.assertRaises(ValueError):
            self.relay.move_item(story["id"], "design", actor="human")
        self.relay.unblock_item(story["id"])
        moved = self.relay.move_item(story["id"], "design", actor="human")
        self.assertEqual(moved["status"], "design")

    def test_relay_result_moves_bound_card_to_review_and_rework(self):
        task_id = "task-" + "a" * 20
        card = self.relay.save_item(self.config, {
            "id": "SL-77", "type": "slice", "title": "绑定卡片", "status": "running",
            "task_id": task_id,
        })
        task = {"id": task_id, "round": 1}
        self.relay._mirror_item_action(task, "DONE", "executor", "执行完成", {"sha256": "abc"})
        self.assertEqual(self.relay.get_item(card["id"])["status"], "review")
        self.relay._mirror_item_action(task, "REWORK", "planner", "返工说明", {"sha256": "def"})
        self.assertEqual(self.relay.get_item(card["id"])["status"], "running")
        self.relay._mirror_item_action(task, "BLOCKED", "executor", "权限不足", {"sha256": "ghi"})
        blocked = self.relay.get_item(card["id"])
        self.assertTrue(blocked["blocked"])
        self.assertIn("权限不足", blocked["blocked_reason"])

    def test_planner_accept_lands_the_card_in_done(self):
        task_id = "task-" + "c" * 20
        card = self.relay.save_item(self.config, {
            "id": "SL-78", "type": "slice", "title": "自动验收卡", "status": "running",
            "task_id": task_id,
        })
        task = {"id": task_id, "round": 4}
        self.relay._mirror_item_action(task, "DONE", "executor", "执行完成", {"sha256": "abc"})
        self.assertEqual(self.relay.get_item(card["id"])["status"], "review")
        self.relay._mirror_item_action(task, "ACCEPT", "planner", "验收通过", {"sha256": "xyz"})
        accepted = self.relay.get_item(card["id"])
        self.assertEqual(accepted["status"], "done")
        self.assertFalse(accepted["blocked"])
        # 反悔要能回退：已完成可以人工退回待验收，并摘掉死任务。
        reopened = self.relay.move_item("SL-78", "review", actor="human")
        self.assertEqual(reopened["status"], "review")

    def test_accepted_task_shows_its_card_as_done(self):
        item = {"id": "SL-02", "type": "slice", "parent": "US-01",
                "status": "running", "task_id": "t2"}
        self.assertEqual(self.relay._item_status(item, {"id": "t2", "item_id": "SL-02",
                                                        "state": "accepted"}), "done")


    def test_log_lines_can_read_through_a_separate_connection(self):
        """日志页走独立连接读：桌面命令队列再忙，日志也不该是空白。"""
        import sqlite3
        task = self.relay.start(self.config, "开工", source="planner")
        self.assertIsNotNone(task)
        other = sqlite3.connect(self.relay.directory / "relay.sqlite3")
        other.row_factory = sqlite3.Row
        try:
            data = self.relay.log_lines(0, 50, connection=other)
        finally:
            other.close()
        self.assertTrue(data["lines"])
        self.assertEqual(data["lines"][-1]["workflow_name"], self.config["name"])
        self.assertGreater(data["cursor"], 0)


class HandoutTests(unittest.TestCase):
    def test_exports_attachments_to_one_folder_and_drops_stale_copies(self):
        from app import export_attachments
        with tempfile.TemporaryDirectory() as folder:
            root, folder = Path(folder), Path(folder) / "handout"
            sources = root / "store"
            sources.mkdir()
            body = b"grid"
            digest = hashlib.sha256(body).hexdigest()
            (sources / digest).mkdir()
            (sources / digest / "grid.png").write_bytes(body)
            files = [{"name": "grid.png", "sha256": digest, "size": len(body)}]
            self.assertEqual(export_attachments(folder, files, lambda item: sources / item["sha256"] / item["name"]),
                             ["grid.png"])
            self.assertEqual((folder / "grid.png").read_bytes(), body)
            (folder / "old.png").write_bytes(b"stale")
            (folder / "manifest.json").write_text(json.dumps({"files": ["grid.png", "old.png"]}), encoding="utf-8")
            self.assertEqual(export_attachments(folder, files, lambda item: sources / item["sha256"] / item["name"]),
                             ["grid.png"])
            self.assertFalse((folder / "old.png").exists())
            self.assertEqual(json.loads((folder / "manifest.json").read_text(encoding="utf-8"))["files"], ["grid.png"])


class WebSceneTests(unittest.TestCase):
    def test_web_layer_requires_key_and_mirrors_commands(self):
        import urllib.error
        import urllib.request
        from webui import RelayServer

        class Stub:
            seen = []

            def command(self, cmd, payload):
                Stub.seen.append((cmd, payload))
                return {"ok": True, "data": None, "state": {"state_text": "草稿待确认", "echo": cmd}}

            def web_file(self, sha, name):
                return Path("/definitely/missing")

        with tempfile.TemporaryDirectory() as folder:
            server = RelayServer(Stub(), folder, "127.0.0.1", 0)
            self.addCleanup(server.close)
            base = f"http://127.0.0.1:{server.port}"
            with self.assertRaises(urllib.error.HTTPError) as denied:
                urllib.request.urlopen(base + "/state")
            self.assertEqual(denied.exception.code, 403)
            page = urllib.request.urlopen(base + "/?k=" + server.token).read().decode("utf-8")
            self.assertIn("AI 协同中转", page)
            state = json.loads(urllib.request.urlopen(base + "/state?k=" + server.token).read())
            self.assertEqual(state["state"]["state_text"], "草稿待确认")
            request = urllib.request.Request(
                base + "/act?k=" + server.token,
                data=json.dumps({"cmd": "select", "payload": {"id": "abc"}}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            answer = json.loads(urllib.request.urlopen(request).read())
            self.assertTrue(answer["ok"])
            self.assertEqual(Stub.seen[-1], ("select", {"id": "abc"}))

    def test_command_without_result_still_answers(self):
        """命令本身没返回值时也要回一份 JSON；以前这里会掐断连接，前端只看到“卡住”。"""
        import urllib.request
        from webui import RelayServer

        class Stub:
            def command(self, cmd, payload):
                return None

            def web_file(self, sha, name):
                return Path("/definitely/missing")

        with tempfile.TemporaryDirectory() as folder:
            server = RelayServer(Stub(), folder, "127.0.0.1", 0)
            self.addCleanup(server.close)
            request = urllib.request.Request(
                f"http://127.0.0.1:{server.port}/act?k={server.token}",
                data=json.dumps({"cmd": "select", "payload": {}}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            self.assertIn("ok", json.loads(urllib.request.urlopen(request).read()))


class RoundFileTests(unittest.TestCase):
    """审阅草稿必须带实物附件：文字里的本地路径 ChatGPT 读不到。"""

    def setUp(self):
        self.workspace = tempfile.TemporaryDirectory()
        self.addCleanup(self.workspace.cleanup)
        root = Path(self.workspace.name)
        self.authorized = root / "authorized"
        self.authorized.mkdir()
        self.project = root / "project"
        self.relay = Relay(root / "store")
        self.addCleanup(self.relay.db.close)
        self.link = "https://chatgpt.com/c/9697c365-6f69-433d-ad20-2ba73cbfebf9"

    def workflow(self, cli):
        if cli:
            self.relay.save_workflow(None, "带交付", self.link, "豆包会话", [str(self.authorized)],
                                     "manual", 9, 20, 40,
                                     cli=dict(type="doubao", project=str(self.project),
                                              session="38457124768322306"))
        return next(config for config in self.relay.workflows() if config["name"] == "带交付")

    def deliver(self, folder, name, body=b"x"):
        target = self.project / ".ai-relay" / folder / "output"
        target.mkdir(parents=True, exist_ok=True)
        path = target / name
        path.write_bytes(body)
        return path

    def test_round_files_takes_newest_output_dir(self):
        self.deliver("run-a", "old.md", b"old")
        time.sleep(0.02)
        self.deliver("run-b", "audit.md", "新报告".encode("utf-8"))
        received = self.relay.round_files({"config": self.workflow(True), "draft": {"id": "gone"}}, None)
        self.assertEqual({item["name"] for item in received["files"]}, {"audit.md"})

    def test_gif_delivery_gets_a_six_panel_timeline_attached(self):
        import sys
        sys.path.insert(0, str(Path(__file__).with_name("_libs")))
        from PIL import Image
        target = self.project / ".ai-relay" / "run-gif" / "output"
        target.mkdir(parents=True)
        frames = [Image.new("RGB", (60, 40), (index * 20, 90, 120)) for index in range(10)]
        path = target / "草浪.gif"
        frames[0].save(path, save_all=True, append_images=frames[1:], duration=80, loop=0)
        received = self.relay.round_files({"config": self.workflow(True), "draft": {"id": "run-gif"}}, None)
        names = [item["name"] for item in received["files"]]
        self.assertIn("草浪.gif", names)
        timeline = [name for name in names if name.endswith("_时序.png")]
        self.assertEqual(len(timeline), 1)
        body = self.relay.file_path({"name": timeline[0],
                                     "sha256": next(item["sha256"] for item in received["files"]
                                                    if item["name"] == timeline[0])}).read_bytes()
        self.assertTrue(body.startswith(b"\x89PNG"))
        self.assertTrue(any("自动补一张 6 格时序图" in text for text in received["warnings"]))

    def test_round_files_keeps_existing_and_dedupes(self):
        path = self.deliver("run-c", "sheet.png")
        item = self.relay.cache_file(path, [path.parent])
        received = self.relay.round_files({"config": self.workflow(True), "draft": {"id": "run-c"}},
                                          {"files": [item], "warnings": []})
        self.assertEqual([entry["sha256"] for entry in received["files"]], [item["sha256"]])

    def test_reopen_after_stop_builds_review_with_files(self):
        self.deliver("run-d", "audit.md", "报告".encode("utf-8"))
        config = self.workflow(True)
        task = self.relay.start(config, "执行", source="executor")
        task = self.relay.control(task, "stopped")
        opened = self.relay.reopen(task, "豆包这一轮的完整报告，附件已写进 output。")
        self.assertEqual(opened["state"], "draft")
        self.assertEqual(opened["draft"]["target"], "planner")
        self.assertEqual([item["name"] for item in opened["draft"]["files"]], ["audit.md"])


class AbortTests(unittest.TestCase):
    """执行端“停下来”不等于“做完了”：额度提示、看不懂的回复都不能送去验收。"""

    def setUp(self):
        self.workspace = tempfile.TemporaryDirectory()
        self.addCleanup(self.workspace.cleanup)
        root = Path(self.workspace.name)
        authorized = root / "authorized"
        authorized.mkdir()
        self.relay = Relay(root / "store")
        self.addCleanup(self.relay.db.close)
        self.link = "https://chatgpt.com/c/9697c365-6f69-433d-ad20-2ba73cbfebf9"
        self.authorized = str(authorized)

    def workflow(self, mode):
        self.relay.save_workflow(None, f"测试-{mode}", self.link, "独立测试", [self.authorized], mode, 3, 20, 40)
        return next(c for c in self.relay.workflows() if c["name"] == f"测试-{mode}")

    def ids(self, task):
        return protocol.identifiers(task["config"]["id"], task["id"], task["round"])

    def executing(self, mode="guided"):
        """走到“工单已发给豆包、等它回话”的位置。"""
        setup = self.workflow(mode)
        task = self.relay.start(setup, "只处理测试文本")
        if mode == "guided":
            task = self.relay.resolve(self.relay.copy_ready(task), True)
            plan = (protocol.block("RELAY_CONTROL", f"ACTION=EXECUTE\n{self.ids(task)}\nAPPROVAL=NONE")
                    + "\n\n" + protocol.block("RELAY_PROMPT", "去改矿窑"))
        else:
            plan = "去改矿窑"
        task = self.relay.capture(self.relay.get_task(task["id"]), plan, "planner")
        return self.relay.resolve(self.relay.copy_ready(task), True)

    def test_quota_message_is_not_a_delivery(self):
        task = self.executing()
        self.assertEqual(task["state"], "executing")
        quota = "本月额度已用完，下个月恢复为你服务。升级到加强套餐畅享更多额度。\n\n升级到加强套餐\nhttps://www.doubao.com/x"
        after = self.relay.capture(self.relay.get_task(task["id"]), quota, "executor")
        self.assertEqual(after["state"], "paused")
        # 不能生成给 ChatGPT 的审阅草稿，而是把原班工单放回草稿等重发。
        self.assertEqual(after["draft"]["target"], "executor")
        self.assertIn("去改矿窑", after["draft"]["text"])
        self.assertEqual(after["round"], 1)
        self.assertIn("不算完成", after["reason"])

    def test_unparsable_executor_reply_never_becomes_review(self):
        task = self.executing()
        after = self.relay.capture(self.relay.get_task(task["id"]), "我把矿窑看了一遍，感觉还行。", "executor")
        self.assertEqual(after["state"], "paused")
        self.assertEqual(after["draft"]["target"], "executor")
        kinds = [e["kind"] for e in self.relay.events(after["id"])]
        self.assertNotIn("repair", kinds)

    def test_delivered_files_turn_abort_into_review(self):
        """豆包干完活、最后一句才被额度顶掉：该走审阅，不该让人重跑。"""
        self.relay.save_workflow(None, "带 CLI", self.link, "独立测试", [self.authorized], "manual", 3, 20, 40,
                                 cli={"project": self.authorized, "session": ""})
        setup = next(c for c in self.relay.workflows() if c["name"] == "带 CLI")
        task = self.relay.capture(self.relay.start(setup, ""), "去改矿窑", "planner")
        work = self.relay.copy_ready(task, cli=True)
        output = Path(self.authorized) / ".ai-relay" / work["draft"]["id"] / "output"
        output.mkdir(parents=True)
        (output / "SL-06-执行报告.md").write_text("# 报告\n卵石改成实体了。", encoding="utf-8")
        (output / "SL-06-对照.jpg").write_bytes(b"fake-jpg")
        quota = "本月额度已用完，升级到加强套餐"
        received = self.relay.cli_result(self.relay.get_task(work["id"]), "sess-1", quota, [], [])
        after = self.relay.capture(received, quota, "executor")
        self.assertEqual(after["state"], "draft")
        self.assertEqual(after["draft"]["target"], "planner")
        self.assertIn("卵石改成实体了", after["draft"]["text"])
        self.assertEqual(sorted(f["name"] for f in after["draft"]["files"]),
                         sorted(["SL-06-执行报告.md", "SL-06-对照.jpg"]))

    def test_identical_delivery_is_not_offered_as_a_new_round(self):
        """执行端原封不动交了上一轮的产物：不能当新交付去发审阅，只会撞“已发送”把链停死。"""
        self.relay.save_workflow(None, "带 CLI-重样", self.link, "独立测试", [self.authorized], "manual",
                                 3, 20, 40, cli={"project": self.authorized, "session": ""})
        setup = next(c for c in self.relay.workflows() if c["name"] == "带 CLI-重样")
        task = self.relay.capture(self.relay.start(setup, ""), "去改矿窑", "planner")
        work = self.relay.copy_ready(task, cli=True)
        report, shot = "# 报告\n卵石改成实体了。", b"fake-jpg"
        output = Path(self.authorized) / ".ai-relay" / work["draft"]["id"] / "output"
        output.mkdir(parents=True)
        (output / "SL-06-执行报告.md").write_text(report, encoding="utf-8")
        (output / "SL-06-对照.jpg").write_bytes(shot)
        quota = "本月额度已用完，升级到加强套餐"
        received = self.relay.cli_result(self.relay.get_task(work["id"]), "sess-9", quota, [], [])
        first = self.relay.resolve(
            self.relay.copy_ready(self.relay.capture(received, quota, "executor")), True)
        self.assertEqual(first["state"], "reviewing")

        again = self.relay.control(self.relay.get_task(first["id"]), "rerun")
        self.assertEqual(again["state"], "draft")
        self.assertEqual(again["draft"]["target"], "executor")
        self.assertNotEqual(again["draft"]["id"], work["draft"]["id"])
        second = self.relay.copy_ready(self.relay.get_task(again["id"]), cli=True)
        output = Path(self.authorized) / ".ai-relay" / second["draft"]["id"] / "output"
        output.mkdir(parents=True)
        (output / "SL-06-执行报告.md").write_text(report, encoding="utf-8")
        (output / "SL-06-对照.jpg").write_bytes(shot)
        received = self.relay.cli_result(self.relay.get_task(second["id"]), "sess-9", quota, [], [])
        after = self.relay.capture(received, quota, "executor")
        self.assertEqual(after["state"], "paused")
        self.assertEqual(after["draft"]["target"], "executor")
        self.assertIn("不算新产出", after["reason"])
        reviews = [event for event in self.relay.events(after["id"])
                   if event["kind"] == "sent" and event["data"].get("target") == "planner"]
        self.assertEqual(len(reviews), 1)

    def test_rerun_works_even_if_the_executor_never_answered(self):
        """执行端半路被掐、一条回执都没有：工单只落在 cli_started 上，重跑按钮也必须有东西可发。"""
        self.relay.save_workflow(None, "带 CLI-重跑", self.link, "独立测试", [self.authorized], "manual",
                                 3, 20, 40, cli={"project": self.authorized, "session": ""})
        setup = next(c for c in self.relay.workflows() if c["name"] == "带 CLI-重跑")
        task = self.relay.capture(self.relay.start(setup, ""), "去改矿窑", "planner")
        work = self.relay.copy_ready(task, cli=True)
        cut = self.relay.executor_aborted(self.relay.get_task(work["id"]), "agy 15 分钟没有输出")
        self.assertEqual(cut["state"], "paused")
        rerun = self.relay.control(cut, "rerun")
        self.assertEqual(rerun["state"], "draft")
        self.assertEqual(rerun["draft"]["target"], "executor")
        self.assertIn("去改矿窑", rerun["draft"]["text"])

    def test_duplicate_send_tells_you_to_rerun(self):
        """同一份内容想发第二遍：拒发可以，但必须明说下一步点哪里，不能只留一句报错。"""
        task = self.executing("guided")
        same = new_draft("planner", "review", "同一份报告，一字不改")
        sent = self.relay._change(task, "sent", dict(same, fingerprint=send_fingerprint(same)),
                                  state="reviewing")
        again = dict(same, id=uid())
        back = self.relay._change(sent, "draft", {}, state="draft", draft=again)
        paused = self.relay.copy_ready(back)
        self.assertEqual(paused["state"], "paused")
        self.assertIn("重跑本轮", paused["reason"])

    def test_repairs_expose_backend_fixes_as_buttons(self):
        """以前得开脚本收拾的动作，现在要能从界面点出来。"""
        self.relay.save_workflow(None, "带 CLI-修复", self.link, "独立测试", [self.authorized], "manual",
                                 3, 20, 40, cli={"project": self.authorized, "session": ""})
        setup = next(c for c in self.relay.workflows() if c["name"] == "带 CLI-修复")
        task = self.relay.capture(self.relay.start(setup, ""), "去改矿窑", "planner")
        work = self.relay.copy_ready(task, cli=True)
        quota = "本月额度已用完，升级到加强套餐"
        received = self.relay.cli_result(self.relay.get_task(work["id"]), "sess-2", quota, [], [])
        paused = self.relay.capture(received, quota, "executor")
        # 草稿被清空（老任务的常见残局）时，界面上要能一键把原工单放回去。
        paused = self.relay._change(paused, "cleared", {}, draft=None)
        self.assertIn("restore_work", [r["key"] for r in self.relay.repairs(paused)])
        restored = self.relay.apply_repair(paused, "restore_work")
        self.assertEqual(restored["state"], "draft")
        self.assertIn("去改矿窑", restored["draft"]["text"])

        output = Path(self.authorized) / ".ai-relay" / work["draft"]["id"] / "output"
        output.mkdir(parents=True, exist_ok=True)
        (output / "SL-06-执行报告.md").write_text("# 报告\n改完了", encoding="utf-8")
        self.assertIn("to_review", [r["key"] for r in self.relay.repairs(restored)])
        reviewed = self.relay.apply_repair(restored, "to_review")
        self.assertEqual(reviewed["state"], "draft")
        self.assertEqual(reviewed["draft"]["target"], "planner")
        self.assertIn("改完了", reviewed["draft"]["text"])

    def test_paused_round_can_be_resumed_with_an_auto_counter(self):
        """自动续跑要能把暂停的活接回草稿，并在任务上记次数（没有次数就会无限重试）。"""
        task = self.executing("guided")
        paused = self.relay.executor_aborted(task, "豆包 15 分钟没有输出")
        self.assertEqual(paused["state"], "paused")
        self.assertEqual(paused["resume"], "draft")
        resumed = self.relay.control(paused, "resume")
        self.assertEqual(resumed["state"], "draft")
        marked = self.relay._change(resumed, "auto_resumed", {"tries": 1}, auto_resume=1)
        self.assertEqual(marked["auto_resume"], 1)
        with self.assertRaises(ValueError):
            self.relay._change(resumed, "auto_resumed", {}, not_a_field=1)

    def test_manual_mode_still_recognises_accept(self):
        task = self.executing("manual")
        report = "我把矿窑改完了，报告在附件里。"
        task = self.relay.capture(self.relay.get_task(task["id"]), report, "executor")
        self.assertEqual(task["draft"]["target"], "planner")
        task = self.relay.resolve(self.relay.copy_ready(task), True)
        self.assertEqual(task["state"], "reviewing")
        # 模型把换行写成反斜杠时，ACCEPT 也要认得出来，不能当返工指令。
        accept = protocol.block("RELAY_CONTROL", f"ACTION=ACCEPT\n{self.ids(task)}").replace("\n", "\\\n")
        after = self.relay.capture(self.relay.get_task(task["id"]), accept, "planner")
        self.assertEqual(after["state"], "accepted")


class AutoChainTests(unittest.TestCase):
    """一张卡验收完，要能自己找到下一张卡，不用人一次一次点。"""

    def setUp(self):
        self.workspace = tempfile.TemporaryDirectory()
        self.addCleanup(self.workspace.cleanup)
        root = Path(self.workspace.name)
        authorized = root / "authorized"
        authorized.mkdir()
        self.relay = Relay(root / "store")
        self.addCleanup(self.relay.db.close)
        self.authorized = str(authorized)
        self.relay.save_workflow(None, "链路", "https://chatgpt.com/c/6b0d69df-e948-83e8-b941-2f5a08ac6be1",
                                "独立测试", [self.authorized], "guided", 3, 20, 40)
        self.config = next(c for c in self.relay.workflows() if c["name"] == "链路")

    def card(self, item_id, kind, title, parent="", status="design", position=1):
        self.relay.save_item(self.config["id"], {"id": item_id, "type": kind, "title": title,
                                                 "parent": parent, "status": status, "position": position})

    def accepted(self, goal, item_id=None):
        task = self.relay.start(self.config, goal, "planner", item_id)
        # 直接在库里标成验收通过：这里只关心“验收完会不会接下一张”。
        return self.relay._change(task, "accepted", {}, state="accepted")

    def test_moves_to_next_slice_then_next_story_without_clicking(self):
        self.card("US-01", "story", "故事一", status="backlog", position=1)
        self.card("SL-01", "slice", "实现 · 一", "US-01", status="done", position=101)
        self.card("SL-02", "slice", "实现 · 二", "US-01", position=102)
        self.card("US-02", "story", "故事二", status="backlog", position=2)
        self.card("SL-03", "slice", "实现 · 三", "US-02", position=103)

        self.accepted("做完第一片")
        nxt = self.relay.next_auto_item(self.config["id"])
        self.assertEqual(nxt["id"], "SL-02")
        ready = self.relay.promote_ready(nxt["id"])
        self.assertEqual(ready["status"], "ready")
        self.accepted("做完第二片", ready["id"])

        # 故事一做完，自己跨到故事二的第一片，不用人换故事。
        self.assertEqual(self.relay.next_auto_item(self.config["id"])["id"], "SL-03")
        self.card("SL-03", "slice", "实现 · 三", "US-02", status="done", position=103)
        self.assertIsNone(self.relay.next_auto_item(self.config["id"]))

    def test_waits_when_a_card_is_blocked_or_stopped(self):
        self.card("US-01", "story", "故事一", status="backlog", position=1)
        self.card("SL-01", "slice", "实现 · 一", "US-01", position=101)
        self.card("SL-02", "slice", "实现 · 二", "US-01", position=102)
        self.accepted("做完第一片")
        blocker = self.relay.get_item("SL-01")
        self.relay.block_item("SL-01", "等美术给素材")
        self.assertIsNone(self.relay.next_auto_item(self.config["id"]))
        self.relay.unblock_item("SL-01")
        self.assertEqual(self.relay.next_auto_item(self.config["id"])["id"], "SL-01")
        # 人工停掉的卡不自己复活。
        self.relay.promote_ready("SL-01")
        task = self.relay.start(self.config, "人工喊停的那种", "planner", "SL-01")
        self.relay._change(task, "stopped", {}, state="stopped")
        self.assertIsNone(self.relay.next_auto_item(self.config["id"]))
        self.assertIsNotNone(blocker)

    def test_accept_does_not_close_the_next_card_that_never_ran(self):
        """卡片被人工退回待执行（task_id 已清空）时，点验收通过不该把它关成 done。"""
        self.card("US-01", "story", "故事一", status="backlog", position=1)
        self.card("SL-01", "slice", "实现 · 一", "US-01", status="done", position=101)
        self.card("SL-02", "slice", "实现 · 二", "US-01", status="ready", position=102)
        task = self.relay.start(self.config, "跑第二片", "planner", "SL-02")
        # 人把这张卡退回待执行：真机上这一步会把 task_id 清掉。
        self.relay.save_item(self.config["id"],
                             dict(self.relay.get_item("SL-02"), status="ready", task_id=""),
                             event="item_sent_back")

        self.relay.control(self.relay.get_task(task["id"]), "accepted")

        back = self.relay.get_item("SL-02")
        self.assertEqual(back["status"], "ready")
        self.assertFalse(back.get("task_id"))


class VerifyWindowLivenessTests(unittest.TestCase):
    """验证窗口的存活判断必须在本机可信：判错一次，界面上的“关窗并重发”就永远不出现。"""

    def test_a_running_process_counts_as_alive(self):
        import chatgpt_web
        self.assertTrue(chatgpt_web.ChatGPTWeb._alive(os.getpid()))

    def test_a_missing_process_counts_as_dead(self):
        import chatgpt_web
        self.assertFalse(chatgpt_web.ChatGPTWeb._alive(999999))
        self.assertFalse(chatgpt_web.ChatGPTWeb._alive(None))

    def test_a_dead_window_handle_is_dropped_instead_of_blocking_dispatch(self):
        import chatgpt_web
        relay = Mock()
        relay.directory = Path(tempfile.mkdtemp())
        web = chatgpt_web.ChatGPTWeb(relay)
        folder = relay.directory / "web-reads" / "x"
        folder.mkdir(parents=True)
        (folder / "usable.json").write_text(json.dumps({"usable": False, "at": time.time() * 1000}))
        web.verify_file.write_text(json.dumps({"folder": str(folder), "pid": 999999, "at": time.time()}))
        self.assertIsNone(web.verify_open())
        self.assertFalse(web.verify_file.exists())


class QuotaTests(unittest.TestCase):
    """额度耗尽要走“等恢复”，不能当成进程丢了无限重跑。"""

    def setUp(self):
        self.directory = tempfile.mkdtemp()
        self.store = Path(self.directory) / "store"
        self.relay = Relay(self.store)
        self.authorized = Path(self.directory) / "project"
        self.authorized.mkdir()
        self.link = "https://chatgpt.com/c/6b0fe1a9-d4c8-83ed-88d9-ee5e77a0d976"

    def task(self, name="额度测试"):
        workflow = self.relay.save_workflow(
            None, name, self.link, "CLI 额度", [], "manual", 3, 20, 40,
            dict(project=str(self.authorized), session=""),
            executor_type="antigravity",
        )
        config = next(record for record in self.relay.workflows() if record["id"] == workflow)
        return self.relay.copy_ready(self.relay.capture(self.relay.start(config), "合成草稿", "planner"),
                                     cli=True)

    def test_quota_delay_reads_reset_hint(self):
        self.assertEqual(quota_delay("Individual quota reached. Resets in 25m6s."), 1506)
        self.assertEqual(quota_delay("RESOURCE_EXHAUSTED resets in 2h0m5s"), 7205)
        self.assertIsNone(quota_delay("Antigravity CLI 没有输出可确认的 JSON 回执"))
        self.assertEqual(quota_delay("RESOURCE_EXHAUSTED 没有给恢复时间"), 600)

    def test_quota_problem_waits_instead_of_unknown(self):
        running = self.task()
        waited = self.relay.cli_problem(
            running, "Antigravity CLI 退出码 3：Individual quota reached. Resets in 25m6s.")
        self.assertEqual(waited["state"], "paused")
        self.assertEqual(waited["resume"], "draft")
        self.assertGreater(waited["quota_until"], time.time() + 1400)
        self.assertFalse(waited.get("manual_attention"))

    def test_quota_problem_is_not_recorded_as_missing_process(self):
        running = self.task()
        waited = self.relay.cli_problem(running, "Antigravity CLI 退出码 3：Individual quota reached.")
        self.assertNotEqual(waited["state"], "cli_unknown")
        self.assertIn("quota_wait", [event["kind"] for event in self.relay.events(waited["id"])])

    def test_retry_now_reopens_cli_unknown(self):
        running = self.task()
        stuck = self.relay.cli_problem(running, "Antigravity CLI 没有输出可确认的 JSON 回执，请核对日志")
        self.assertEqual(stuck["state"], "cli_unknown")
        again = self.relay.retry_now(stuck)
        self.assertEqual(again["state"], "draft")
        self.assertEqual(again["draft"]["target"], "executor")
        self.assertNotEqual(again["draft"]["id"], stuck["draft"]["id"])


class CompactDesignTests(unittest.TestCase):
    """设计超长被压成两节时，已经写好的切片不能丢。"""

    stories = [{"id": "US-01", "title": "统一基准", "priority": "P0"},
               {"id": "US-02", "title": "质量检测", "priority": "P0"},
               {"id": "US-03", "title": "Foot IK", "priority": "P1"}]

    def test_compact_keeps_every_written_slice(self):
        text = "\n".join([
            "## 映射",
            "- US-01 | scripts/a.gd | godot --headless --path . --script tests/t.gd",
            "- US-02 | scripts/b.gd | godot --headless --path . --script tests/t.gd",
            "- US-03 | scripts/c.gd | godot --headless --path . --script tests/t.gd",
            "## 切片",
            "- SL-01 | US-01 | P0 | 基准 | scripts/a.gd | tests/t.gd | 无",
            "- SL-02 | US-02 | P0 | 检测一 | scripts/b.gd | tests/t.gd | SL-01",
            "- SL-03 | US-02 | P0 | 检测二 | scripts/b.gd | tests/t.gd | SL-02",
            "- SL-04 | US-03 | P1 | 实时 IK | scripts/c.gd | tests/t.gd | SL-03",
        ])
        small = setup_prompts.compact_design(text, self.stories)
        kept = setup_prompts.parse_design(small, self.stories)
        self.assertEqual([item["id"] for item in kept], ["SL-01", "SL-02", "SL-03", "SL-04"])
        self.assertEqual([item["parent"] for item in kept], ["US-01", "US-02", "US-02", "US-03"])

    def test_compact_fills_gap_for_p0_without_slice(self):
        text = "\n".join([
            "- US-01 | scripts/a.gd | godot --headless --path . --script tests/t.gd",
            "- US-02 | scripts/b.gd | godot --headless --path . --script tests/t.gd",
            "- SL-01 | US-01 | P0 | 基准 | scripts/a.gd | tests/t.gd | 无",
        ])
        small = setup_prompts.compact_design(text, self.stories)
        parents = [item["parent"] for item in setup_prompts.parse_design(small, self.stories)]
        self.assertIn("US-02", parents)
        self.assertNotIn("US-03", parents)


class WebLockTests(unittest.TestCase):
    """浏览器锁不能跟着一条已经停掉的任务一直攥着。"""

    def test_poll_idle_drops_lock_of_stopped_task(self):
        relay = Mock()
        relay.directory = Path(tempfile.mkdtemp())
        relay.get_task.return_value = {"id": "t-1", "state": "stopped"}
        web = ChatGPTWeb(relay)
        web.task_id = "t-1"
        web.lock = Mock()
        web.poll_idle()
        self.assertIsNone(web.task_id)
        self.assertIsNone(web.lock)

    def test_poll_idle_keeps_lock_while_task_is_running(self):
        relay = Mock()
        relay.directory = Path(tempfile.mkdtemp())
        relay.get_task.return_value = {"id": "t-1", "state": "web_running"}
        web = ChatGPTWeb(relay)
        web.task_id = "t-1"
        web.lock = Mock()
        web.poll_idle()
        self.assertEqual(web.task_id, "t-1")
        self.assertIsNotNone(web.lock)


class ReportTests(unittest.TestCase):
    """结项报告：项目全部验收后自动出一页，只写库里的事实。"""

    def setUp(self):
        self.directory = tempfile.mkdtemp()
        self.relay = Relay(Path(self.directory) / "store")
        self.project = Path(self.directory) / "project"
        self.project.mkdir()
        self.link = "https://chatgpt.com/c/6b0fe1a9-d4c8-83ed-88d9-ee5e77a0d976"
        self.workflow = self.relay.save_workflow(
            None, "接地系统", self.link, "执行端会话", [str(self.project)], "guided", 3, 20, 40,
            dict(project=str(self.project), session=""))

    def card(self, **fields):
        base = {"workflow": self.workflow, "status": "done"}
        return self.relay.save_item(self.workflow, dict(base, **fields))

    def test_finished_needs_every_slice_done(self):
        self.card(id="US-01", type="story", title="统一基准", position=1)
        self.card(id="SL-01", type="slice", title="实现 1", parent="US-01", position=101)
        self.card(id="SL-02", type="slice", title="实现 2", parent="US-01", position=102, status="ready")
        self.assertFalse(self.relay.workflow_finished(self.workflow))
        self.card(id="SL-02", type="slice", title="实现 2", parent="US-01", position=102)
        self.assertTrue(self.relay.workflow_finished(self.workflow))

    def test_report_keeps_archived_deliverables(self):
        self.card(id="US-01", type="story", title="统一基准", position=1)
        self.card(id="SL-01", type="slice", title="实现 1", parent="US-01", position=101,
                  status="design", archived=True)
        self.card(id="US-02", type="story", title="质量检测", position=2)
        self.card(id="SL-02", type="slice", title="实现 2", parent="US-02", position=102)
        text = self.relay.finish_report(self.workflow)["text"]
        self.assertIn("# 结项报告 · 接地系统", text)
        # 归档切片是并进父故事的旧细分：不计入分母，但要单独交代。
        self.assertIn("验收通过 1/1", text)
        self.assertIn("另有 1 条切片已并入父故事归档", text)
        self.assertIn("SL-01 实现 1", text)
        self.assertIn("| 归档 |", text)
        self.assertIn("过程账", text)

    def test_row_round_and_time_come_from_task(self):
        """切片自己不存 task_id，轮次/时间要从任务的 item_id 倒着找。"""
        self.card(id="US-01", type="story", title="统一基准", position=1)
        self.card(id="SL-01", type="slice", title="实现 1", parent="US-01", position=101)
        data = {"id": "t" * 32, "workflow": self.workflow, "item_id": "SL-01", "round": 3,
                "state": "accepted", "started": 1796000000.0, "finished": 1796003600.0}
        with self.relay.db:
            self.relay.db.execute(
                "INSERT INTO tasks (id, workflow, seq, revision, active, data) VALUES (?,?,?,?,?,?)",
                ("t" * 32, self.workflow, 1, 1, 1, json.dumps(data)))
        text = self.relay.finish_report(self.workflow)["text"]
        self.assertIn("| 3 | 已完成 |", text)
        self.assertTrue(self.relay.workflow_finished(self.workflow))

    def test_write_report_records_path_and_reads_back(self):
        self.card(id="US-01", type="story", title="统一基准", position=1)
        self.card(id="SL-01", type="slice", title="实现 1", parent="US-01", position=101)
        report = self.relay.write_report(self.workflow)
        self.assertTrue(Path(report["path"]).is_file())
        saved = self.relay.saved_report(self.workflow)
        self.assertEqual(saved["text"], report["text"])
        self.assertEqual(self.relay.get_workflow(self.workflow)["report"]["path"], report["path"])


class SettlementTests(unittest.TestCase):
    """结算界面：项目级的耗时/故事级拆分/历史汇总，都要能从库里算出来。"""

    def setUp(self):
        self.directory = tempfile.mkdtemp()
        self.relay = Relay(Path(self.directory) / "store")
        self.project = Path(self.directory) / "project"
        self.project.mkdir()
        self.workflow = self.relay.save_workflow(
            None, "接地系统", "https://chatgpt.com/c/6b0fe1a9-d4c8-83ed-88d9-ee5e77a0d976",
            "执行端会话", [str(self.project)], "guided", 3, 20, 40,
            dict(project=str(self.project), session=""))

    def card(self, **fields):
        base = {"workflow": self.workflow, "status": "done"}
        return self.relay.save_item(self.workflow, dict(base, **fields))

    def task(self, item, round_no=1, state="accepted", start=None):
        data = {"id": f"t{round_no:031d}", "workflow": self.workflow, "item_id": item,
                "round": round_no, "state": state, "started": start or 1796000000.0}
        with self.relay.db:
            self.relay.db.execute(
                "INSERT INTO tasks (id, workflow, seq, revision, active, data) VALUES (?,?,?,?,?,?)",
                (data["id"], self.workflow, round_no, 1, 1, json.dumps(data)))
        return data["id"]

    def event(self, task_id, at, kind, data="{}"):
        self._seq = getattr(self, "_seq", 1000) + 1
        with self.relay.db:
            self.relay.db.execute(
                "INSERT INTO events (task, seq, at, kind, data) VALUES (?,?,?,?,?)",
                (task_id, self._seq, at, kind, data))

    def test_settlement_splits_time_by_story(self):
        self.card(id="US-01", type="story", title="统一基准", position=1)
        self.card(id="SL-01", type="slice", title="实现 1", parent="US-01", position=101)
        task_id = self.task("SL-01", start=1796000000.0)
        self.event(task_id, 1796000000.0, "cli_started")
        self.event(task_id, 1796000600.0, "captured")
        self.event(task_id, 1796000600.0, "web_started", '{"target":"planner"}')
        self.event(task_id, 1796001200.0, "captured")
        self.event(task_id, 1796001800.0, "paused")
        result = self.relay.settlement(self.workflow, now=1796002000.0)
        self.assertEqual(result["name"], "接地系统")
        self.assertEqual(result["stories_done"], 1)
        self.assertEqual(result["stories_total"], 1)
        self.assertEqual(result["slices_done"], 1)
        self.assertEqual(result["executor"], 600)
        self.assertEqual(result["review"], 600)
        self.assertGreater(result["wait"], 0)
        self.assertEqual(result["stories"][0]["id"], "US-01")
        self.assertEqual(result["stories"][0]["done"], 1)
        self.assertEqual(result["executor_info"]["kind"], "doubao")
        self.assertEqual(result["executor_info"]["runs"], 1)
        self.assertGreater(result["executor_info"]["average"], 0)
        self.assertEqual(result["finished"], True)

    def test_settlements_lists_history_and_finished(self):
        self.card(id="US-01", type="story", title="统一基准", position=1)
        self.card(id="SL-01", type="slice", title="实现 1", parent="US-01", position=101)
        self.task("SL-01")
        summary = self.relay.settlements()
        row = next(item for item in summary["projects"] if item["id"] == self.workflow)
        self.assertTrue(row["finished"])
        self.assertEqual(summary["count"], 1)
        self.assertGreaterEqual(summary["seconds"], row["seconds"])
        self.assertEqual(summary["executors"][0]["kind"], "doubao")
        self.assertEqual(summary["executors"][0]["projects"], 1)

    def test_settlement_marks_archived_project(self):
        self.card(id="US-01", type="story", title="统一基准", position=1, archived=True)
        self.card(id="SL-01", type="slice", title="实现 1", parent="US-01", position=101,
                  status="design", archived=True)
        result = self.relay.settlement(self.workflow)
        self.assertTrue(result["archived"])
        summary = self.relay.settlements()
        row = next(item for item in summary["projects"] if item["id"] == self.workflow)
        self.assertTrue(row["archived"])
        self.assertTrue(row["finished"])


class QueueTests(unittest.TestCase):
    """队列顶上的故事没切片时要自动补一条，别让自动推进静默停在“待拆”。"""

    def setUp(self):
        self.directory = tempfile.mkdtemp()
        self.relay = Relay(Path(self.directory) / "store")
        self.project = Path(self.directory) / "project"
        self.project.mkdir()
        self.workflow = self.relay.save_workflow(
            None, "接地系统", "https://chatgpt.com/c/6b0fe1a9-d4c8-83ed-88d9-ee5e77a0d976",
            "执行端会话", [str(self.project)], "guided", 3, 20, 40,
            dict(project=str(self.project), session=""))

    def card(self, **fields):
        base = {"workflow": self.workflow}
        return self.relay.save_item(self.workflow, dict(base, **fields))

    def test_queue_fills_story_without_slices(self):
        self.card(id="US-01", type="story", title="统一基准（P0）", position=1, status="backlog")
        filled = self.relay.fill_queue(self.workflow)
        self.assertTrue(filled)
        self.assertEqual(filled["type"], "slice")
        self.assertEqual(filled["status"], "ready")
        self.assertEqual(filled["parent"], "US-01")
        self.assertIn("实现 · 统一基准", filled["title"])
        self.assertIn("自动拆出", filled["body"])
        self.assertEqual(self.relay.next_auto_item(self.workflow)["id"], filled["id"])

    def test_queue_waits_when_front_story_has_slices(self):
        self.card(id="US-01", type="story", title="统一基准", position=1)
        self.card(id="SL-01", type="slice", title="实现 1", parent="US-01", position=101,
                  status="ready")
        self.assertEqual(self.relay.fill_queue(self.workflow), None)
        self.assertEqual(len([i for i in self.relay.items(self.workflow) if i.get("type") == "slice"]), 1)

    def test_cancel_archives_leftovers_and_marks_workflow(self):
        self.card(id="US-01", type="story", title="统一基准", position=1)
        self.card(id="US-02", type="story", title="质量检测（P1）", position=2, status="backlog")
        result = self.relay.cancel_workflow(self.workflow, "不做了")
        self.assertEqual(result["closed"], 2)
        mine = [i for i in self.relay.items(self.workflow)
                if i.get("type") in {"story", "slice"} and not i.get("archived")]
        self.assertEqual(mine, [])
        data = self.relay.get_workflow(self.workflow)
        self.assertEqual(data["cancel_reason"], "不做了")
        flow = [f for f in self.relay.board(None)["flows"] if f["workflow"] == self.workflow][0]
        self.assertTrue(flow["cancelled"])


if __name__ == "__main__":
    unittest.main()



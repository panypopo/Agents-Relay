import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from zipfile import ZipFile

import doubao_cli
import relay_protocol as protocol
from chatgpt_web import ChatGPTWeb
from cli_dispatch import DoubaoDispatch
from relay import AttachmentOutsideRoots, Relay, valid_link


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
        self.assertEqual((task["state"], task["resume"]), ("paused", "planning"))
        self.assertEqual(self.relay.events(task["id"])[-1]["data"]["raw"], raw)
        task = self.relay.control(task, "resume")
        quoted = "普通回复中的引用\n" + self.plan(task, "EXECUTE", "正文")
        task = self.relay.capture(task, quoted, "planner")
        self.assertEqual(task["state"], "paused")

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
        with self.assertRaises(ValueError):
            restarted.control(recovered, "stopped")
        retried = restarted.resolve(recovered, False)
        self.assertEqual(retried["draft"]["id"], pending["draft"]["id"])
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
        self.assertEqual(self.relay.capture(snapshot, outbound, "planner")["state"], "paused")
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

    def test_repeat_timeout_and_human_required(self):
        task = self.plan_ready()
        task = self.send(self.relay.capture(task, self.plan(task, "EXECUTE", "先\r\n检查"), "planner"))
        blocked = self.relay.capture(task, self.result(task, "BLOCKED", "YES"), "executor")
        self.assertEqual(blocked["state"], "paused")
        task = self.relay.control(blocked, "resume")
        task = self.send(self.relay.capture(task, self.result(task), "executor"))
        task = self.relay.capture(task, self.plan(task, "REWORK", "先\n检查", 2), "planner")
        self.assertEqual(task["state"], "paused")
        self.assertIn("相同", task["reason"])
        task = self.relay.control(task, "resume")
        timeout = self.relay.expire(dict(task, round_at=0))
        self.assertEqual(timeout["state"], "paused")
        with self.assertRaises(ValueError):
            self.relay.control(timeout, "resume")
        task = self.relay.control(self.relay.extend(timeout, 10), "resume")
        self.assertEqual(task["state"], "reviewing")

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

    def test_cli_stage_scopes_inputs_and_recovers_completed_run(self):
        source = self.authorized / "trace.log"
        source.write_bytes(b"source")
        item = self.relay.cache_file(source, [self.authorized])
        task = self.cli_task("新 CLI 会话")
        task = self.relay.save_draft(task, task["draft"]["text"], [item])
        running = self.relay.copy_ready(task, cli=True)
        another = self.cli_task("第二个工作流")
        with self.assertRaisesRegex(ValueError, "另一条"):
            self.relay.copy_ready(another, cli=True)
        project, output, prompt = doubao_cli.stage(running["config"]["cli"]["project"], running["draft"]["id"],
                                                   [item], self.relay.file_path, running["draft"]["text"])
        self.assertEqual(project, self.authorized.resolve())
        self.assertIn(b"trace.log", prompt)
        self.assertNotIn(str(self.directory).encode("utf-8"), prompt)
        staged = output.parent / "input" / "1" / "trace.log"
        self.assertEqual(staged.read_bytes(), source.read_bytes())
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

    def test_cli_refused_tool_approval_is_not_success(self):
        running = self.relay.copy_ready(self.cli_task("CLI 审批", "session-approved"), cli=True)
        event = {"type": "user", "session_id": "session-approved", "message": {"content": [
            {"type": "tool_result", "is_error": True, "content": "approval_required"},
        ]}}
        self.cli_receipt(running, "session-approved", extra=event)
        paused = DoubaoDispatch(self.relay).poll(running)
        self.assertEqual(paused["state"], "cli_unknown")
        self.assertIn("需要人工确认", paused["reason"])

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


if __name__ == "__main__":
    unittest.main()

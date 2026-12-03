"""用户故事驱动的立项流水线（ProvisioningRun）。

正式工作流只在故事和设计都落盘后创建；失败的立项留在 setups 里，可继续。
"""

import hashlib
import json
import sqlite3
import time
from pathlib import Path

import project_scan
import setup_prompts
from chatgpt_web import ChatGPTWeb
from cli_dispatch import DoubaoDispatch
from relay import Relay, uid


STAGES = {
    "draft": "待扫描", "scanning": "扫描项目", "story_running": "执行端收故事",
    "story_answer": "等待回答", "story_ready": "故事待确认", "story_wait": "等执行端空闲",
    "design_running": "ChatGPT 做设计", "design_repair": "补设计", "design_wait": "等浏览器空闲",
    "design_ready": "设计待确认", "ready": "已创建", "failed": "失败",
    "cancelled": "已取消",
}
# 这些不是真失败：另一端正被别的任务占用，稍后自动重试即可。
TRANSIENT = ("专用 ChatGPT 浏览器正在使用", "另一个中转工具实例仍持有")
WAITING = {"story_wait", "design_wait"}


def transient(reason):
    return any(hint in str(reason or "") for hint in TRANSIENT)


def sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    temporary.replace(path)


def create(directory, name, goal, project, *, auto_continue=True, executor_type="doubao"):
    relay = Relay(directory)
    try:
        if not name.strip() or not goal.strip():
            raise ValueError("立项名称和用户诉求不能为空")
        if any(item["name"] == name.strip() for item in relay.workflows()):
            raise ValueError("已经有同名工作流，换一个名称")
        if any(item["name"] == name.strip() for item in relay.setups()):
            raise ValueError("已经有同名立项，换一个名称")
        kind = _executor_kind(executor_type)
        scan = project_scan.scan(project, name, goal)
        setup_id = uid()
        folder = relay.setup_dir(setup_id)
        profile = scan["profile_md"]
        _write(folder / "profile.md", profile)
        (folder / "brief.json").write_text(json.dumps({
            "name": name, "goal": goal, "project": scan["root"], "auto_continue": auto_continue,
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        setup = {
            "project": scan["root"], "goal": goal, "roots": [scan["root"]],
            "mode": "guided", "rounds": 5, "round_minutes": 120, "total_minutes": 480,
            "planner_type": "chatgpt", "executor_type": kind,
            "auto_continue": bool(auto_continue), "profile_path": str(folder / "profile.md"),
            "profile_sha256": sha(profile), "stack": scan["stack"], "commands": scan["commands"],
            "questions": [], "error": "", "workflow_id": "",
        }
        relay.save_setup(setup_id, name, "scanning", setup)
        return setup_id
    finally:
        relay.db.close()


def _executor_kind(value):
    """立项时选的执行端：只接受已启用的，缺省仍走豆包。"""
    import runtime
    kind = str(value or "").strip() or "doubao"
    entry = runtime.EXECUTORS.get(kind) or {}
    if not entry.get("enabled") or not entry.get("factory"):
        raise ValueError(f"这个执行端还没启用：{kind}")
    return kind


def _executor_for(relay, setup):
    import runtime
    entry = runtime.EXECUTORS.get(runtime.executor_kind(setup)) or {}
    factory = entry.get("factory")
    return factory(relay) if entry.get("enabled") and factory else DoubaoDispatch(relay)


def _append_event(relay, setup, kind, detail=""):
    folder = relay.setup_dir(setup["id"])
    with (folder / "events.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"at": time.time(), "kind": kind, "detail": detail,
                                 "state": setup.get("state")}, ensure_ascii=False) + "\n")


class Provisioner:
    def __init__(self, directory, setup_id, planner=None, executor=None):
        self.relay = Relay(directory)
        self.setup_id = setup_id
        self.folder = self.relay.setup_dir(setup_id)
        self.planner = planner or ChatGPTWeb(self.relay)
        # 立项时选了哪个执行端就用哪个：故事和方案都交给它，后面跑切片也接这同一个。
        self.executor = executor or _executor_for(self.relay, self.relay.get_setup(setup_id))
        self.busy = False

    def close(self):
        self.relay.db.close()

    def run(self):
        try:
            setup = self.relay.get_setup(self.setup_id)
            if setup["state"] in {"ready", "cancelled"}:
                return setup
            if setup.get("error") and setup["state"] not in {"failed", "cancelled"}:
                # 重试时把上一轮的报错清掉，别让卡片一边转一边挂旧红字。
                setup = self.relay.update_setup(self.setup_id, error="")
            if setup["state"] == "scanning":
                setup = self._scan(setup)
            for _ in range(4):
                setup = self.relay.get_setup(self.setup_id)
                state = setup["state"]
                if state in {"ready", "story_answer", "story_ready", "design_ready",
                             "failed", "cancelled"}:
                    return setup
                if state in WAITING:
                    return setup
                if state == "story_running":
                    if setup.get("wait_stage") == "story_answer" and setup.get("answers"):
                        setup = self.answer(setup["answers"])
                        return setup
                    setup = self._story(setup)
                    if self.busy:
                        return setup
                elif state == "design_running":
                    setup = self._design(setup)
                elif state == "design_repair":
                    setup = self._repair(setup)
                else:
                    raise ValueError(f"未知立项状态：{state}")
            return self.relay.get_setup(self.setup_id)
        except (OSError, ValueError, KeyError, sqlite3.Error) as error:
            return self._fail(str(error))
        finally:
            self.close()

    def _scan(self, setup):
        scan = project_scan.scan(setup["project"], setup["name"], setup["goal"])
        _write(self.folder / "profile.md", scan["profile_md"])
        setup = self.relay.update_setup(
            self.setup_id, state="story_running", profile_path=str(self.folder / "profile.md"),
            profile_sha256=sha(scan["profile_md"]), stack=scan["stack"], commands=scan["commands"])
        return self._story(setup)

    def _story(self, setup):
        profile = (self.folder / "profile.md").read_text(encoding="utf-8")
        prompt = setup_prompts.story_prompt(setup["name"], setup["goal"], profile)
        _append_event(self.relay, setup, "story_start",
                      "续写已有执行端会话" if (setup.get("doubao") or {}).get("session") else "新开执行端会话")
        session = str((setup.get("doubao") or {}).get("session") or "")
        result = self.executor.bootstrap(prompt, setup["project"], self.folder / "doubao", session=session)
        raw = str(result.get("text") or "")
        session = str(result.get("session") or session)
        doubao = dict(setup.get("doubao") or {}, session=session, status="story")
        if session or raw.strip():
            self.relay.update_setup(self.setup_id, doubao=doubao)
        if not raw.strip():
            raise ValueError("执行端没有返回故事正文")
        parsed = setup_prompts.parse_story(raw)
        version = int(setup.get("story_version") or 0) + 1
        path = self.folder / "story" / f"v{version}.md"
        _write(path, raw)
        questions = setup_prompts.parse_questions(raw)
        doubao["status"] = "done"
        changes = dict(story={"version": version, "path": str(path), "sha256": sha(raw),
                              "summary": parsed["summary"]},
                       story_version=version, doubao=doubao, questions=questions,
                       story_p0=parsed["p0"], blocking=parsed["blocking"])
        if questions and any(item["blocking"] for item in questions):
            return self.relay.update_setup(self.setup_id, state="story_answer", **changes)
        if not setup.get("auto_continue"):
            return self.relay.update_setup(self.setup_id, state="story_ready", **changes)
        return self.relay.update_setup(self.setup_id, state="design_running", **changes)

    def _design(self, setup):
        profile = (self.folder / "profile.md").read_text(encoding="utf-8")
        story = Path(setup["story"]["path"]).read_text(encoding="utf-8")
        prompt = setup_prompts.design_prompt(setup["name"], setup["goal"], story, profile)
        existing_url = (setup.get("chatgpt") or {}).get("url") or ""
        url = existing_url
        raw = self._read_design(existing_url, tries=3, delay=12) if existing_url else ""
        if raw.strip():
            _append_event(self.relay, setup, "design_read", "读回已有设计回复")
        else:
            _append_event(self.relay, setup, "design_start",
                          "续用 ChatGPT 对话" if existing_url else "新开 ChatGPT 对话")
            if existing_url:
                result = self.planner.ask(existing_url, prompt, self.folder / "chatgpt")
            else:
                result = self.planner.bootstrap(prompt, self.folder / "chatgpt")
            url = str(result.get("url") or existing_url or "")
            raw = str(result.get("text") or "")
            if url:
                self.relay.update_setup(self.setup_id, chatgpt={"url": url, "status": "design"})
            if not raw.strip() and url:
                # 新建对话时常见：消息发出去了但回复还没生成完，先等一会儿读回原文。
                raw = self._read_design(url, tries=4, delay=20)
            if not raw.strip() and url:
                raw = str(self.planner.ask(
                    url, "请继续并输出完整 DESIGN.md。", self.folder / "chatgpt").get("text") or "")
            if not raw.strip():
                raise ValueError("ChatGPT 没有返回设计正文")
        return self._accept_design(setup, raw, {"url": url, "status": "done"}, version=1)

    def _read_design(self, url, tries=1, delay=5):
        """从已有对话里读回设计回复，避免把同一条提示词重复发一遍。"""
        if not url:
            return ""
        read = getattr(self.planner, "read", None)
        if read is None:
            return ""
        for attempt in range(tries):
            if attempt:
                time.sleep(delay)
            try:
                got = read({"chatgpt": url}, expect_role="assistant")
            except (OSError, ValueError, sqlite3.Error):
                continue
            # ChatGPTWeb.read 返回 (text, meta)；其他实现可能返回 dict。
            if isinstance(got, (tuple, list)):
                text = str(got[0] if got else "")
            elif isinstance(got, dict):
                text = str(got.get("text") or "")
            else:
                text = str(got or "")
            if len(text.strip()) >= 200:
                return text
        return ""


    def _accept_design(self, setup, raw, chatgpt, version):
        stories = setup_prompts.parse_story(Path(setup["story"]["path"]).read_text(encoding="utf-8"))["stories"]
        check = setup_prompts.validate_design(raw, stories)
        compacted = False
        if not check["ok"]:
            # 模型写多长都不改流程：能抽出来的就抽成两行表，抽不出来才让模型补一次。
            small = setup_prompts.compact_design(raw, stories)
            again = setup_prompts.validate_design(small, stories) if small else {"ok": False}
            if again.get("ok"):
                _write(self.folder / "design" / f"v{version}-raw.md", raw)
                raw, check, compacted = small, again, True
        path = self.folder / "design" / f"v{version}.md"
        _write(path, raw)
        design = {"version": version, "path": str(path), "sha256": sha(raw),
                  "missing": check["missing"], "chars": check.get("chars", len(raw))}
        changes = dict(design=design, chatgpt=chatgpt, design_version=version)
        if not check["ok"] and version == 1:
            _append_event(self.relay, setup, "design_reject",
                          "；".join(check["missing"])[:400])
            return self.relay.update_setup(self.setup_id, state="design_repair", **changes)
        if compacted:
            design["warning"] = "原始设计过长，已自动压成映射 + 切片两节，原稿见同目录 -raw.md"
        if not check["ok"]:
            design["warning"] = "设计仍有缺口，实施前需人工复核"
        merged = dict(setup, **changes)
        if not setup.get("auto_continue"):
            return self.relay.update_setup(self.setup_id, state="design_ready", **changes)
        return self._finalize(merged, **changes)

    def _repair(self, setup):
        url = (setup.get("chatgpt") or {}).get("url") or ""
        if not url:
            raise ValueError("设计修复缺少 ChatGPT 对话地址")
        story = Path(setup["story"]["path"]).read_text(encoding="utf-8")
        stories = setup_prompts.parse_story(story)["stories"]
        check = setup_prompts.validate_design(
            Path(setup["design"]["path"]).read_text(encoding="utf-8"), stories)
        result = self.planner.ask(url, setup_prompts.repair_prompt(check["missing"]),
                                  self.folder / "chatgpt", )
        raw = str(result.get("text") or "")
        if not raw.strip():
            raise ValueError("ChatGPT 没有返回修复后的设计")
        return self._accept_design(setup, raw, setup.get("chatgpt") or {}, version=2)

    def _finalize(self, setup, **changes):
        story = Path(setup["story"]["path"]).read_text(encoding="utf-8")
        design = Path(setup["design"]["path"]).read_text(encoding="utf-8")
        url = (setup.get("chatgpt") or {}).get("url") or ""
        session = (setup.get("doubao") or {}).get("session") or ""
        brief = {
            "goal": setup["goal"], "profile": {"path": setup["profile_path"],
                                               "sha256": setup["profile_sha256"]},
            "story": setup["story"], "design": setup["design"], "setup_id": self.setup_id,
        }
        workflow_id = setup.get("workflow_id") or next(
            (item["id"] for item in self.relay.workflows() if item["name"] == setup["name"]), None)
        workflow_id = self.relay.save_workflow(
            workflow_id, setup["name"], url, setup["name"], [setup["project"]], "guided",
            int(setup.get("rounds", 5)), int(setup.get("round_minutes", 120)),
            int(setup.get("total_minutes", 480)),
            cli={"project": setup["project"], "session": session}, brief=brief,
            planner_type=setup.get("planner_type", "chatgpt"),
            executor_type=setup.get("executor_type", "doubao"),
        )
        items = self.relay.attach_story_items(workflow_id, story, design, brief)
        result = self.relay.update_setup(
            self.setup_id, state="ready", workflow_id=workflow_id, items=items,
            error="", wait_stage="", wait_reason="", **changes)
        _append_event(self.relay, result, "ready", workflow_id)
        return result

    def _fail(self, reason):
        try:
            setup = self.relay.get_setup(self.setup_id)
            stage = setup.get("state", "")
            if transient(reason):
                wait = "story_wait" if stage.startswith("story") or stage in {"scanning", "draft"} else "design_wait"
                _append_event(self.relay, setup, "waiting", reason)
                return self.relay.update_setup(
                    self.setup_id, state=wait, error=str(reason), wait_stage=stage,
                    wait_reason=str(reason), wait_count=int(setup.get("wait_count") or 0) + 1)
            _append_event(self.relay, setup, "failed", reason)
            return self.relay.update_setup(self.setup_id, state="failed",
                                           failed_stage=stage, error=reason)
        except (OSError, ValueError, sqlite3.Error):
            return {"id": self.setup_id, "state": "failed", "error": reason}

    def answer(self, answers):
        setup = self.relay.get_setup(self.setup_id)
        if setup["state"] not in {"story_answer", "story_running"}:
            raise ValueError("当前没有等待回答的立项问题")
        self.relay.update_setup(self.setup_id, answers=answers)
        profile = (self.folder / "profile.md").read_text(encoding="utf-8")
        prompt = setup_prompts.answer_prompt(answers)
        session = (setup.get("doubao") or {}).get("session") or ""
        try:
            result = self.executor.bootstrap(prompt, setup["project"], self.folder / "doubao",
                                             session=session)
        except (OSError, ValueError) as error:
            if not transient(error):
                raise
            self._fail(str(error))
            return self.relay.get_setup(self.setup_id)
        raw = str(result.get("text") or "")
        if not raw.strip():
            raise ValueError("执行端没有返回更新后的故事")
        parsed = setup_prompts.parse_story(raw)
        version = int(setup.get("story_version") or 1) + 1
        path = self.folder / "story" / f"v{version}.md"
        _write(path, raw)
        questions = setup_prompts.parse_questions(raw)
        doubao = dict(setup.get("doubao") or {}, session=str(result.get("session") or session),
                      status="done")
        changes = dict(story={"version": version, "path": str(path), "sha256": sha(raw),
                              "summary": parsed["summary"]}, story_version=version,
                       doubao=doubao, questions=questions, story_p0=parsed["p0"],
                       blocking=parsed["blocking"], answers=answers)
        if questions and any(item["blocking"] for item in questions):
            return self.relay.update_setup(self.setup_id, state="story_answer", **changes)
        return self.relay.update_setup(self.setup_id, state="design_running", **changes)

    def retry(self):
        setup = self.relay.get_setup(self.setup_id)
        if setup["state"] not in {"failed", "story_ready", "design_ready", "story_wait", "design_wait"}:
            raise ValueError("当前状态不能继续")
        if setup.get("state") == "story_ready":
            return self.relay.update_setup(self.setup_id, state="design_running")
        if setup.get("state") == "design_ready":
            return self._finalize(setup)
        if setup.get("state") == "story_wait":
            return self.relay.update_setup(self.setup_id, state="story_running")
        if setup.get("state") == "design_wait":
            return self.relay.update_setup(self.setup_id, state="design_running")
        if setup.get("story") and not setup.get("design"):
            return self.relay.update_setup(self.setup_id, state="design_running")
        if setup.get("design"):
            # 设计存在不等于合格：先机器压一遍，压不出来才让模型补。
            try:
                design_md = Path(setup["design"]["path"]).read_text(encoding="utf-8")
                stories = setup_prompts.parse_story(
                    Path(setup["story"]["path"]).read_text(encoding="utf-8"))["stories"]
                check = setup_prompts.validate_design(design_md, stories)
            except (OSError, ValueError, KeyError, sqlite3.Error):
                return self.relay.update_setup(self.setup_id, state="design_repair")
            if not check["ok"]:
                salvaged = self._salvage(setup, stories)
                if salvaged is None:
                    return self.relay.update_setup(self.setup_id, state="design_repair")
                setup = salvaged
                if not setup.get("auto_continue"):
                    return self.relay.update_setup(self.setup_id, state="design_ready")
            return self._finalize(setup)
        return self.relay.update_setup(self.setup_id, state="story_running")

    def _salvage(self, setup, stories):
        """把已落盘的超长设计就地压成映射+切片两节，压不出合格结果就返回 None。"""
        try:
            raw = Path(setup["design"]["path"]).read_text(encoding="utf-8")
        except OSError:
            return None
        small = setup_prompts.compact_design(raw, stories)
        if not small or not setup_prompts.validate_design(small, stories)["ok"]:
            return None
        version = int(setup.get("design_version") or 1) + 1
        path = self.folder / "design" / f"v{version}.md"
        _write(self.folder / "design" / f"v{version}-raw.md", raw)
        _write(path, small)
        design = {"version": version, "path": str(path), "sha256": sha(small),
                  "missing": [], "chars": len(small),
                  "warning": "原设计过长，已自动压成映射 + 切片两节，原稿见同目录 -raw.md"}
        _append_event(self.relay, setup, "design_compacted", f"{len(raw)} -> {len(small)} 字符")
        return self.relay.update_setup(self.setup_id, design=design, design_version=version)

    def cancel(self):
        return self.relay.update_setup(self.setup_id, state="cancelled")

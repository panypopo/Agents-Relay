import json
import subprocess
from pathlib import Path

import doubao_cli


class DoubaoDispatch:
    def __init__(self, relay):
        self.relay = relay
        self.processes = {}
        self.claims = {}

    def dispatch(self, task):
        argv = doubao_cli.command()
        queued = self.relay.copy_ready(task, cli=True)
        if queued["state"] != "cli_running":
            return queued
        binding, draft = queued["config"]["cli"], queued["draft"]
        logs = self.relay.cli_logs(queued)
        claim = None
        try:
            claim = doubao_cli.claim(logs)
            current = self.relay.get_task(queued["id"])
            if current["revision"] != queued["revision"]:
                claim.close()
                return current
            project, _, payload = doubao_cli.stage(binding["project"], draft["id"], draft["files"],
                                                   self.relay.file_path, draft["text"])
            process = doubao_cli.start(argv, project, binding["session"], payload, logs)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            if claim is not None:
                claim.close()
            return self.relay.cli_problem(queued, f"豆包 CLI 启动未确认：{error}")
        self.processes[queued["id"]] = process
        self.claims[queued["id"]] = claim
        return queued

    def cancel(self, task, reason):
        process = self.processes.get(task["id"])
        if process is None:
            raise ValueError("当前程序未持有该进程，请先到豆包核对")
        doubao_cli.stop(process)
        del self.processes[task["id"]]
        with self.claims.pop(task["id"]):
            return self.relay.cli_problem(task, reason + "。请核对远端状态")

    def takeover(self, task):
        try:
            claim = doubao_cli.claim(self.relay.cli_logs(task))
        except OSError as error:
            raise ValueError("另一个中转工具实例仍持有该 CLI 任务，请在原实例中处理") from error
        with claim:
            return self.relay.cli_takeover(task)

    def poll(self, task):
        if task["state"] != "cli_running":
            return task
        log_dir = self.relay.cli_logs(task)
        receipt = log_dir / "exit.json"
        process = self.processes.get(task["id"])
        if process is not None:
            code = process.poll()
            if code is None:
                reason = self.relay.timeout(task)
                return self.cancel(task, reason) if reason else task
            temporary = receipt.with_suffix(".tmp")
            temporary.write_text(json.dumps({"exit_code": code}), encoding="utf-8")
            temporary.replace(receipt)
            del self.processes[task["id"]]
            with self.claims.pop(task["id"]):
                return self.complete(task, log_dir, receipt)
        if not receipt.is_file():
            return task
        try:
            claim = doubao_cli.claim(log_dir)
        except OSError:
            return task
        with claim:
            return self.complete(task, log_dir, receipt)

    def complete(self, task, log_dir, receipt):
        current = self.relay.get_task(task["id"])
        if current["revision"] != task["revision"]:
            return current
        try:
            binding = task["config"]["cli"]
            code = json.loads(receipt.read_text(encoding="utf-8"))["exit_code"]
            session, raw = doubao_cli.terminal(log_dir / "stdout.jsonl", code, binding["session"])
            output = Path(binding["project"]) / ".ai-relay" / task["draft"]["id"] / "output"
            files, warnings = self.relay.cli_files(output)
            received = self.relay.cli_result(task, session, raw, files, warnings)
        except (KeyError, OSError, ValueError) as error:
            return self.relay.cli_problem(task, str(error))
        return self.relay.capture(received, raw, "executor")

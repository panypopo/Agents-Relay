"""对话端与执行端的扩展接口。

具体厂商适配只依赖这两个基类；状态机、附件、轮次和协议不感知厂商差异。
"""


class AdapterError(ValueError):
    pass


class PlannerAdapter:
    kind = "base"

    def read(self, config, expect_role=None):
        raise AdapterError(f"{self.kind} 尚未实现 read")

    def send(self, task, force=False):
        raise AdapterError(f"{self.kind} 尚未实现 send")

    def fill(self, task):
        raise AdapterError(f"{self.kind} 尚未实现 fill")

    def poll(self, task):
        raise AdapterError(f"{self.kind} 尚未实现 poll")

    def cancel(self, task, reason):
        raise AdapterError(f"{self.kind} 尚未实现 cancel")

    def open(self, url=""):
        raise AdapterError(f"{self.kind} 尚未实现 open")

    def bootstrap(self, prompt, workdir, files=None):
        raise AdapterError(f"{self.kind} 尚未实现 bootstrap")

    def poll_setup(self):
        return None

    def poll_idle(self):
        return None

    def shutdown(self):
        return None

    def close_setup(self):
        return None

    def busy(self):
        return False

    def owns(self, task):
        return getattr(self, "task_id", None) == (task or {}).get("id")


class ExecutorAdapter:
    """执行端的固定接口面。新增方法必须先写进这里，调用方不许靠 getattr 猜。"""

    kind = "base"

    def dispatch(self, task):
        raise AdapterError(f"{self.kind} 尚未实现 dispatch")

    def poll(self, task):
        raise AdapterError(f"{self.kind} 尚未实现 poll")

    def cancel(self, task, reason):
        raise AdapterError(f"{self.kind} 尚未实现 cancel")

    def takeover(self, task):
        raise AdapterError(f"{self.kind} 尚未实现 takeover")

    def supplement(self, task, text):
        raise AdapterError(f"{self.kind} 尚未实现 supplement")

    def recover(self, task):
        """按任务身份补收一轮结果；只有能反查会话的执行端才实现。"""
        raise AdapterError(f"{self.kind} 尚未实现 recover")

    def bootstrap(self, prompt, project, workdir, session=""):
        raise AdapterError(f"{self.kind} 尚未实现 bootstrap")

    def owns(self, task):
        return (task or {}).get("id") in getattr(self, "processes", {})

    def busy(self):
        return False

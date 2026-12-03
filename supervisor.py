# -*- coding: utf-8 -*-
"""看住后台：app.py 非正常退出就重启，退出码和时刻写进 crash.log。

界面只有网页端，进程一挂就是“连接断开”；与其等人发现，不如自己起来。
"""
import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
LOG = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "AIRelay" / "crash.log"


def note(text):
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("a", encoding="utf-8") as handle:
        handle.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {text}\n")


def main():
    args = sys.argv[1:]
    if "--once" in args:
        args.remove("--once")
        return subprocess.call([sys.executable, str(HERE / "app.py"), *args], cwd=str(HERE))
    while True:
        code = subprocess.call([sys.executable, str(HERE / "app.py"), *args], cwd=str(HERE))
        note(f"app 退出 code={code}，{'按正常退出收工' if code == 0 else '3 秒后自动拉起'}")
        if code == 0:
            return 0
        time.sleep(3)


if __name__ == "__main__":
    sys.exit(main())

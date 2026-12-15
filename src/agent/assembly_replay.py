"""Read task-bound recordings and start an isolated, local-only verification worker."""
from datetime import datetime
import os
import re
import secrets
import subprocess
import sys
import threading

from .assembly_plc import read
from .assembly_run import sources
from .config import PROJECT_ROOT

_TAKE = re.compile(r"simulation_[a-z0-9]{1,32}")
_FILES = re.compile(r"(?:(?:playback|geometry|verdict|execution|trace|frames)\.json|(?:mesh_\d{1,6}|poses)\.bin)")


class AssemblyReplays:
    def __init__(self, jobs):
        self.jobs = jobs
        self.lock = threading.Lock()
        self.active = None
        self.messages = {}

    def describe(self, task):
        folder = self.jobs.folder(task)
        state, _, hashes = sources(folder)
        marker = folder / "playback.json"
        replay = read(marker) if marker.is_file() else {}
        if replay and (replay["hashes"] != hashes or replay["task"] != task):
            raise ValueError("录制后的任务文件有变化，已停止加载旧结果")
        with self.lock:
            return dict(task=task, request=state["request"], scene=state["scene"], take=replay.get("take"),
                        passed=replay.get("passed"), busy=self.active == task, occupied=bool(self.active),
                        message=self.messages.get(task, ""),
                        created=datetime.fromtimestamp((folder / "web.json").stat().st_mtime).strftime("%m-%d %H:%M"))

    def listing(self):
        rows = []
        for f in self.jobs.root.glob("assembly_*/web.json"):
            try:
                if read(f)["status"] == "ready":
                    rows.append((f.stat().st_mtime, self.describe(f.parent.name)))
            except (KeyError, OSError, TypeError, ValueError):
                continue
        return [row for _, row in sorted(rows, key=lambda item: item[0], reverse=True)]

    def file(self, task, take, name):
        if not _TAKE.fullmatch(take) or not _FILES.fullmatch(name):
            raise ValueError("无效的仿真文件")
        folder = self.jobs.folder(task)
        index = read(folder / "playback.json")
        if index["task"] != task or index["take"] != take:
            raise ValueError("当前仿真记录已更新，请刷新")
        if name in ("playback.json", "geometry.json", "verdict.json"):
            self.describe(task)
        path = (folder / take / name).resolve()
        if path.parent != folder.resolve() / take or not path.is_file():
            raise ValueError("找不到该任务的回放文件")
        return path.read_bytes()

    def start(self, payload):
        task = payload.get("task")
        folder = self.jobs.folder(task)
        state, _, hashes = sources(folder)
        if payload.get("confirm") is not True or state["scene"] != payload.get("scene"):
            raise ValueError("请确认在本机临时容器运行所选装配程序")
        with self.lock:
            if self.active or self.jobs.current:
                raise ValueError("请等待当前程序生成或仿真结束")
            self.active = task
            self.messages[task] = "正在准备隔离仿真"
        output = folder / ("simulation_" + secrets.token_hex(8))

        def worker():
            result = "仿真未完成，请检查本机 Docker 和 OpenPLC 镜像"
            try:
                if sources(folder)[2] != hashes:
                    raise ValueError("程序已改变，请重新选择")
                env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8", "OPENBLAS_NUM_THREADS": "1"}
                with subprocess.Popen([sys.executable, "-u", "-m", "src.agent.assembly_run", str(folder), str(output)],
                                      cwd=PROJECT_ROOT, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                      stderr=subprocess.STDOUT, encoding="utf-8", errors="replace",
                                      creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as proc:
                    last = ""
                    for line in proc.stdout:
                        if line.strip():
                            last = line.strip()
                        if line.startswith(("核对", "载入", "在本机", "根据关节")):
                            with self.lock:
                                self.messages[task] = last
                    if proc.wait() == 0 and read(folder / "playback.json")["take"] == output.name:
                        result = ""
                    elif last.startswith(("ValueError:", "AssertionError:", "RuntimeError:")):
                        result = "本次运行失败。" + last.partition(":")[2].strip()[:250]
            except (OSError, ValueError, KeyError):
                result = "运行失败，请检查程序、场景与本机仿真环境。"
            finally:
                with self.lock:
                    self.active = None
                    self.messages[task] = result

        self.jobs.app.executor.submit(worker)
        return self.describe(task)

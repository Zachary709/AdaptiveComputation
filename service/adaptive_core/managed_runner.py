from __future__ import annotations

import base64
import ctypes
import json
import os
import signal
import subprocess
import sys
import threading
import time


_LAUNCHER_SOURCE = """
import base64
import json
import os
import subprocess
import sys

request = json.load(sys.stdin)
content = request.get("stdin")
result = subprocess.run(request["argv"], input=base64.b64decode(content, validate=True) if content is not None else None)
if result.returncode < 0:
    os.kill(os.getpid(), -result.returncode)
raise SystemExit(result.returncode)
"""


def _enable_reaper() -> None:
    if sys.platform == "linux":
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(36, 1, 0, 0, 0) != 0:
            raise OSError(ctypes.get_errno(), "无法启用采集进程回收")


def _reap() -> None:
    if sys.platform != "linux":
        return
    while True:
        try:
            pid, _ = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return
        if pid == 0:
            return


def _check_groups(groups: list) -> None:
    active = []
    for value in groups:
        group = int(value)
        if group <= 1:
            raise ValueError("采集进程组标识无效")
        try:
            os.killpg(group, 0)
        except ProcessLookupError:
            continue
        active.append(group)
    print(json.dumps({"cleaned": not active, "groups": active}), flush=True)


def main() -> None:
    if sys.argv[1:2] == ["--check"]:
        _check_groups(sys.argv[2:])
        return
    _enable_reaper()
    print(json.dumps({"ready": True}), flush=True)
    line = sys.stdin.buffer.readline()
    if not line:
        return
    request = json.loads(line)
    argv = request["argv"]
    if not isinstance(argv, list) or not argv or not all(isinstance(arg, str) for arg in argv):
        raise ValueError("采集命令必须是非空字符串列表")
    timeout = float(request["timeout"])
    if timeout <= 0:
        raise ValueError("采集超时必须大于零")
    cancelled = threading.Event()
    finished = threading.Event()
    permission = threading.Event()
    granted = threading.Event()
    lock = threading.RLock()
    proc = None

    def kill_group() -> None:
        if proc is None:
            return
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def cancel(*_args: object) -> None:
        with lock:
            if finished.is_set():
                return
            cancelled.set()
            permission.set()
            kill_group()

    for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(sig, cancel)

    def watch_connection() -> None:
        # 控制器记录进程组后才允许执行；断连时取消已拥有的进程组。
        if os.read(sys.stdin.fileno(), 1) != b"G":
            cancel()
            return
        granted.set()
        permission.set()
        while os.read(sys.stdin.fileno(), 8192):
            pass
        cancel()

    status = "ok"
    stdout = stderr = b""
    with lock:
        if cancelled.is_set():
            status = "cancelled"
        else:
            proc = subprocess.Popen(
                [sys.executable, "-u", "-c", _LAUNCHER_SOURCE],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                start_new_session=True,
            )
    if proc is not None:
        deadline = time.monotonic() + timeout
        try:
            print(json.dumps({"started": True, "pgid": proc.pid}), flush=True)
            threading.Thread(target=watch_connection, daemon=True).start()
            if not permission.wait(timeout):
                status = "timeout"
                kill_group()
            elif cancelled.is_set() or not granted.is_set():
                status = "cancelled"
                kill_group()
            content = json.dumps(request).encode("utf-8") if status == "ok" else None
            try:
                stdout, stderr = proc.communicate(content, timeout=max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                status = "timeout"
                with lock:
                    kill_group()
                stdout, stderr = proc.communicate()
        finally:
            with lock:
                kill_group()
            proc.wait()
            while True:
                _reap()
                try:
                    os.killpg(proc.pid, 0)
                except ProcessLookupError:
                    break
                kill_group()
                time.sleep(0.05)
            _reap()
    finished.set()
    if cancelled.is_set() and status == "ok":
        status = "cancelled"
    print(json.dumps({"status": status, "cleaned": True,
                      "returncode": proc.returncode if proc is not None else None,
                      "stdout": base64.b64encode(stdout).decode("ascii"),
                      "stderr": base64.b64encode(stderr).decode("ascii")}), flush=True)


if __name__ == "__main__":
    main()

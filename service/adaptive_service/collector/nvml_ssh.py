from __future__ import annotations

import asyncio
import json
from typing import Any

from adaptive_core.processes import wait_managed_target


class SSHNVMLSession:
    def __init__(self, timeout_s: float) -> None:
        self._timeout_s = timeout_s
        self._lock = asyncio.Lock()
        self._target: str | None = None
        self._proc: asyncio.subprocess.Process | None = None
        self._stderr: asyncio.Task[bytes] | None = None
        self._closed = False

    async def sample(self, target: str, command: list[str]) -> dict[str, Any]:
        async with self._lock:
            if self._closed:
                raise RuntimeError(f"{target} 的 NVML 采样连接已关闭")
            await wait_managed_target(f"ssh:{target}")
            if self._target != target or (self._proc is not None and self._proc.returncode is not None):
                await self._disconnect()
            if self._proc is None:
                self._proc = await asyncio.create_subprocess_exec(
                    *command, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE, start_new_session=True,
                )
                self._target = target
                assert self._proc.stderr is not None
                self._stderr = asyncio.create_task(self._proc.stderr.read())
            try:
                reply = await self._read_sample(self._proc)
            except (asyncio.CancelledError, OSError, RuntimeError, ValueError):
                await self._disconnect()
                raise
            if "error" in reply:
                raise RuntimeError(reply["error"])
            return reply["sample"]

    async def _read_sample(self, proc: asyncio.subprocess.Process) -> dict[str, Any]:
        assert proc.stdin is not None and proc.stdout is not None and self._stderr is not None

        async def exchange() -> dict[str, Any]:
            proc.stdin.write(b"sample\n")
            await proc.stdin.drain()
            line = await proc.stdout.readline()
            if not line:
                detail = (await self._stderr).decode("utf-8", errors="replace").strip()
                raise RuntimeError(detail or "远端 NVML 采样连接提前关闭")
            payload = json.loads(line)
            if isinstance(payload, dict):
                sample = payload.get("sample")
                if isinstance(sample, dict) and isinstance(sample.get("devices"), list):
                    return payload
                if isinstance(payload.get("error"), str):
                    return payload
            raise RuntimeError("远端 NVML 采样返回格式错误")

        task = asyncio.create_task(exchange())
        try:
            done, _ = await asyncio.wait([task], timeout=self._timeout_s)
            if not done:
                raise RuntimeError(f"远端 NVML 采样在 {self._timeout_s} 秒内没有返回")
            return task.result()
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def _disconnect(self) -> None:
        proc, stderr = self._proc, self._stderr
        self._proc = self._stderr = self._target = None
        if proc is None:
            return
        assert proc.stdin is not None and proc.stdout is not None and stderr is not None
        proc.stdin.close()
        completion = asyncio.gather(proc.wait(), proc.stdout.read(), stderr, return_exceptions=True)

        def kill() -> None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass

        try:
            done, _ = await asyncio.wait([completion], timeout=self._timeout_s)
            if not done:
                kill()
                await asyncio.shield(completion)
        except asyncio.CancelledError:
            kill()
            await asyncio.shield(completion)
            raise

    async def close(self) -> None:
        async with self._lock:
            self._closed = True
            await self._disconnect()

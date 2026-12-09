from __future__ import annotations

import asyncio
import logging
import re
import shlex
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any, Awaitable, Callable, Deque, Dict, Iterable, Mapping, Optional, Set

from adaptive_core.processes import RUNNER_SOURCE, run_managed

from .nvml_sampler import NVMLSampler
from .nvml_ssh import SSHNVMLSession
from .probe import is_ignored_alias

_ALIAS_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_GPU_IDLE = "idle"
_GPU_OCCUPIED = "occupied"
_TIMEOUT_S = 45
_REFRESH_S = 5.0
_LOCAL_RETRY_MAX_S = 60.0
_SYNC_S = 15.0
_HISTORY_S = 5 * 60.0

logger = logging.getLogger(__name__)

_LOCATE_SCRIPT = r"""
NVITOP=$(command -v nvitop 2>/dev/null || true)
if [ -z "$NVITOP" ]; then
  for candidate in "$HOME/miniconda3/bin/nvitop" "$HOME/anaconda3/bin/nvitop" "$HOME/.local/bin/nvitop" /usr/local/bin/nvitop /usr/bin/nvitop; do
    if [ -x "$candidate" ]; then
      NVITOP="$candidate"
      break
    fi
  done
fi
if [ -z "$NVITOP" ]; then
  echo "nvitop is not installed on this node" >&2
  exit 127
fi
PYTHON="$(dirname "$NVITOP")/python"
if [ ! -x "$PYTHON" ]; then
  PYTHON="$(dirname "$NVITOP")/python3"
fi
if [ ! -x "$PYTHON" ]; then
  IFS= read -r SHEBANG < "$NVITOP" || true
  CANDIDATE="${SHEBANG:2}"
  CANDIDATE="${CANDIDATE%% *}"
  if [ "$CANDIDATE" != "/usr/bin/env" ] && [ -x "$CANDIDATE" ]; then
    PYTHON="$CANDIDATE"
  fi
fi
if [ ! -x "$PYTHON" ]; then
  echo "python interpreter for nvitop not found" >&2
  exit 127
fi
"""

_TEXT_SCRIPT = _LOCATE_SCRIPT + '\nCOLUMNS=160 "$NVITOP" --once\n'
_SAMPLER_SOURCE = Path(__file__).with_name("nvml_sampler.py").read_text(encoding="utf-8")
_NVML_COMMAND = shlex.join([
    "bash", "-lc",
    _LOCATE_SCRIPT + '\nexec "$PYTHON" -u -c '
    + shlex.join([_SAMPLER_SOURCE, str(_TIMEOUT_S), str(_TIMEOUT_S + _LOCAL_RETRY_MAX_S)]),
])


def _target_alias(node: Mapping[str, Any]) -> str:
    return str((node.get("connection") or {}).get("alias") or node["alias"])


def is_local(node: Mapping[str, Any]) -> bool:
    connection = node.get("connection") or {}
    return node.get("channel") == "local" or connection.get("channel") == "local"


def _monitorable(node: Mapping[str, Any]) -> bool:
    alias = str(node.get("alias") or "")
    return (
        bool(node.get("reachable"))
        and not node.get("stale")
        and _ALIAS_PATTERN.fullmatch(alias) is not None
        and not is_ignored_alias(alias)
    )


def _pollable(node: Mapping[str, Any]) -> bool:
    return not is_local(node) and _monitorable(node)


class NvitopManager:
    def __init__(self, state_dir: Path, refresh_s: float = _REFRESH_S) -> None:
        self._state_dir = Path(state_dir)
        self._refresh_s = refresh_s
        self._control_dir = self._state_dir / "ssh"
        self._cache: Dict[str, Dict[str, Any]] = {}
        self._history: Dict[str, Deque[Dict[str, Any]]] = {}
        self._errors: Dict[str, str] = {}
        self._remote_sessions: Dict[str, SSHNVMLSession] = {}
        self._local_cache: Optional[Dict[str, Any]] = None
        self._local_history: Deque[Dict[str, Any]] = deque()
        self._local_lock: Optional[asyncio.Lock] = None
        self._local_sampler = NVMLSampler()
        self._local_worker: Optional[ThreadPoolExecutor] = None
        self._local_task: Optional[asyncio.Task[None]] = None
        self._local_error: Optional[str] = None
        self._local_recovered: Optional[asyncio.Future[None]] = None
        self._local_enabled = False
        self._stopping = False
        self._tasks: Dict[str, asyncio.Task[None]] = {}
        self._nodes: Dict[str, Dict[str, Any]] = {}
        self._local_aliases: Set[str] = set()
        self._on_sample: Optional[Callable[[str, Dict[str, Any]], Awaitable[Any]]] = None
        self._supervisor: Optional[asyncio.Task[None]] = None

    def cached(self, alias: str, *, local: bool = False) -> Optional[Dict[str, Any]]:
        if local:
            if self._local_cache is None:
                return None
            return {**self._local_cache, "alias": alias, "samples": list(self._local_history)}
        payload = self._cache.get(alias)
        if payload is None:
            return None
        return {**payload, "samples": list(self._history.get(alias, ()))}

    def _local_query_lock(self) -> asyncio.Lock:
        if self._local_lock is None:
            self._local_lock = asyncio.Lock()
        return self._local_lock

    def error(self, alias: str, *, local: bool = False) -> Optional[str]:
        return self._local_error if local else self._errors.get(alias)

    async def gpu_states(
        self,
        node: Mapping[str, Any],
        *,
        window_s: int,
        max_memory_mib: int,
    ) -> Dict[str, Any]:
        alias = str(node["alias"])
        if not is_local(node):
            return self.states(alias, window_s=window_s, max_memory_mib=max_memory_mib)
        payload = await self.sample_local(node, only_if_empty=True)
        # 只判定最近一次采集确实读到的 GPU。
        result = self._states_from_history(
            alias,
            payload["samples"],
            window_s=window_s,
            max_memory_mib=max_memory_mib,
            latest_indices={device["index"] for device in payload["devices"]},
        )
        return {**result, "sampling": payload["sampling"]}

    def states(
        self, alias: str, *, window_s: int, max_memory_mib: int,
    ) -> Dict[str, Any]:
        if alias in self._errors:
            raise RuntimeError(self._errors[alias])
        return self._states_from_history(
            alias, self._history.get(alias), window_s=window_s, max_memory_mib=max_memory_mib,
        )

    @staticmethod
    def _states_from_history(
        alias: str,
        history: Optional[Iterable[Dict[str, Any]]],
        *,
        window_s: int,
        max_memory_mib: int,
        latest_indices: Optional[Set[int]] = None,
    ) -> Dict[str, Any]:
        if not history or (latest_indices is not None and not latest_indices):
            raise RuntimeError(f"{alias} has no nvitop GPU samples")
        now = datetime.now().astimezone()
        cutoff = now.timestamp() - float(window_s)
        parsed = []
        for sample in history:
            try:
                observed = datetime.fromisoformat(str(sample.get("generated_at") or ""))
            except ValueError:
                continue
            if observed.tzinfo is None:
                observed = observed.replace(tzinfo=now.tzinfo)
            parsed.append((observed, sample))
        if not parsed:
            raise RuntimeError(f"{alias} has no nvitop samples")
        samples = [
            (observed, sample)
            for observed, sample in parsed
            if observed.timestamp() >= cutoff
        ]
        if not samples and latest_indices is None:
            samples = [max(parsed, key=lambda item: item[0])]
        used_by_index: Dict[int, float] = {}
        for _, sample in samples:
            try:
                index = int(sample.get("gpu_index"))
            except (TypeError, ValueError):
                continue
            if latest_indices is not None and index not in latest_indices:
                continue
            used = sample.get("memory_used_mib")
            if used is None:
                total = float(sample.get("memory_total_mib") or 0)
                free = float(sample.get("memory_free_mib") or 0)
                used = max(0.0, total - free)
            used_by_index[index] = max(used_by_index.get(index, 0.0), float(used))
        if not used_by_index:
            raise RuntimeError(f"{alias} has no GPU samples in the last {window_s}s")
        return {
            "alias": alias,
            "observed_at": now.isoformat(),
            "window_s": int(window_s),
            "max_memory_mib": int(max_memory_mib),
            "gpus": [
                {
                    "index": index,
                    "state": _GPU_IDLE
                    if used <= float(max_memory_mib)
                    else _GPU_OCCUPIED,
                }
                for index, used in sorted(used_by_index.items())
            ],
        }

    async def start(
        self,
        database: Any,
        *,
        on_sample: Optional[Callable[[str, Dict[str, Any]], Awaitable[Any]]] = None,
    ) -> None:
        self._control_dir.mkdir(parents=True, exist_ok=True)
        self._stopping = False
        self._on_sample = on_sample
        self._supervisor = asyncio.create_task(self._supervise(database))

    async def stop(self) -> None:
        self._stopping = True
        self._on_sample = None
        self._local_aliases.clear()
        pending = [*self._tasks.values(), *(task for task in (self._local_task, self._supervisor) if task is not None)]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._tasks.clear()
        self._supervisor = self._local_task = None
        self._local_enabled = False
        try:
            await asyncio.gather(*(self._close_remote(alias) for alias in list(self._remote_sessions)))
        finally:
            await self._close_local()

    async def _close_local(self) -> None:
        try:
            if self._local_worker is not None:
                # 取消协程不会中断已开始的 NVML 调用，在线程中排队关闭以等待它结束。
                await asyncio.get_running_loop().run_in_executor(self._local_worker, self._local_sampler.close)
        finally:
            if self._local_worker is not None:
                self._local_worker.shutdown(wait=True)
                self._local_worker = None
            self._local_cache = self._local_error = None
            self._local_history.clear()
            self._local_lock = None
            self._local_sampler = NVMLSampler()

    async def _close_remote(self, alias: str) -> None:
        session = self._remote_sessions.get(alias)
        if session is not None:
            await session.close()
            self._remote_sessions.pop(alias, None)
        self._cache.pop(alias, None)
        self._history.pop(alias, None)
        self._errors.pop(alias, None)

    async def _notify_sample(self, alias: str, payload: Dict[str, Any]) -> None:
        callback = self._on_sample
        if callback is None or self._stopping:
            return
        await callback(alias, payload)

    async def _supervise(self, database: Any) -> None:
        while True:
            payload = database.latest_snapshot()
            candidates = [node for node in (payload or {}).get("nodes") or [] if _monitorable(node)]
            self._local_aliases = {str(node["alias"]) for node in candidates if is_local(node)}
            self._local_enabled = bool(self._local_aliases)
            if self._local_enabled and (self._local_task is None or self._local_task.done()):
                self._local_task = asyncio.create_task(self._loop_local())
            if self._local_cache is not None:
                for alias in list(self._local_aliases):
                    await self._notify_sample(alias, self._local_cache)
            online = {str(node["alias"]): node for node in candidates if not is_local(node)}
            offline = self._tasks.keys() - online.keys()
            if offline:
                removed = []
                for alias in offline:
                    task = self._tasks.pop(alias)
                    self._nodes.pop(alias, None)
                    task.cancel()
                    removed.append(task)
                await asyncio.gather(*removed, return_exceptions=True)
                await asyncio.gather(*(self._close_remote(alias) for alias in offline))
            for node in online.values():
                self.ensure(node)
                cached = self._cache.get(str(node["alias"]))
                if cached is not None:
                    await self._notify_sample(str(node["alias"]), cached)
            await asyncio.sleep(_SYNC_S)

    def ensure(self, node: Dict[str, Any]) -> None:
        if self._stopping or not _pollable(node):
            return
        alias = str(node["alias"])
        self._nodes[alias] = node
        if alias not in self._remote_sessions:
            self._remote_sessions[alias] = SSHNVMLSession(_TIMEOUT_S)
        current = self._tasks.get(alias)
        if current is not None and not current.done():
            return
        self._tasks[alias] = asyncio.create_task(self._loop(alias))

    async def _loop_local(self) -> None:
        retry_s = self._refresh_s
        while True:
            if self._local_enabled:
                try:
                    await self._refresh_local()
                except RuntimeError:
                    recovered = asyncio.get_running_loop().create_future()
                    self._local_recovered = recovered
                    try:
                        done, _ = await asyncio.wait([recovered], timeout=retry_s)
                    finally:
                        self._local_recovered = None
                        recovered.cancel()
                    if not done:
                        retry_s = min(retry_s * 2, _LOCAL_RETRY_MAX_S)
                        continue
                retry_s = self._refresh_s
            await asyncio.sleep(self._refresh_s)

    async def _refresh_local(self, *, only_if_empty: bool = False) -> None:
        async with self._local_query_lock():
            if self._stopping:
                raise RuntimeError("本机 NVML 采样已停止")
            if only_if_empty and self._local_cache is not None:
                return
            if self._local_worker is None:
                self._local_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="adaptive-nvml")
            try:
                payload = await asyncio.get_running_loop().run_in_executor(self._local_worker, self._local_sampler.sample)
            except RuntimeError as exc:
                self._local_cache = None
                self._local_history.clear()
                error = f"本机 {exc}"
                if error != self._local_error:
                    logger.warning("%s", error)
                self._local_error = error
                raise RuntimeError(error) from exc
            self._append_history(self._local_history, payload)
            self._local_cache = payload
            self._local_error = None
            if self._local_recovered is not None and not self._local_recovered.done():
                self._local_recovered.set_result(None)
        for alias in list(self._local_aliases):
            await self._notify_sample(alias, payload)

    async def sample_local(self, node: Mapping[str, Any], *, only_if_empty: bool = False) -> Dict[str, Any]:
        alias = str(node["alias"])
        if not is_local(node) or is_ignored_alias(alias):
            raise ValueError(f"{alias} 不是可采样的本机节点")
        await self._refresh_local(only_if_empty=only_if_empty)
        payload = self.cached(alias, local=True)
        assert payload is not None
        return payload

    async def retry(self, node: Dict[str, Any]) -> Dict[str, Any]:
        if is_local(node):
            return await self.sample_local(node)
        self.ensure(node)
        return await self._refresh_remote(node)

    async def _refresh_remote(self, node: Dict[str, Any]) -> Dict[str, Any]:
        alias = str(node["alias"])
        try:
            payload = await self._fetch(node)
        except (OSError, RuntimeError, ValueError) as exc:
            error = str(exc)
            self._cache.pop(alias, None)
            self._history.pop(alias, None)
            if self._errors.get(alias) != error:
                logger.warning("%s: %s", alias, error)
            self._errors[alias] = error
            raise
        self._cache[alias] = payload
        history = self._history.setdefault(alias, deque())
        self._append_history(history, payload)
        self._errors.pop(alias, None)
        await self._notify_sample(alias, payload)
        return {**payload, "samples": list(history)}

    async def run_text(self, node: Dict[str, Any]) -> str:
        return await self._run(_target_alias(node), _TEXT_SCRIPT, is_local(node))

    async def run_script(
        self, node: Dict[str, Any], script: str, timeout_s: float = _TIMEOUT_S
    ) -> str:
        return await self._run(_target_alias(node), script, is_local(node), timeout_s=timeout_s)

    async def _loop(self, alias: str) -> None:
        while True:
            node = self._nodes.get(alias)
            if node is None or not _pollable(node):
                return
            try:
                await self._refresh_remote(node)
            except (OSError, RuntimeError, ValueError):
                # 错误由 _refresh_remote 记录并提供给客户端。
                pass
            await asyncio.sleep(self._refresh_s)

    @staticmethod
    def _append_history(history: Deque[Dict[str, Any]], payload: Dict[str, Any]) -> None:
        node_observed = str(payload.get("observed_at") or "")
        received = datetime.now().astimezone()
        if history and history[-1].get("node_observed_at") == node_observed:
            return
        for device in payload.get("devices") or []:
            total = float(device.get("memory_total_mib") or 0)
            used = float(device.get("memory_used_mib") or 0)
            history.append(
                {
                    "generated_at": received.isoformat(),
                    "node_observed_at": node_observed,
                    "gpu_index": device.get("index"),
                    "name": device.get("name"),
                    "memory_total_mib": total,
                    "memory_used_mib": used,
                    "memory_free_mib": device.get("memory_free_mib", max(0.0, total - used)),
                    "utilization_percent": float(device.get("utilization_percent") or 0),
                }
            )
        latest = received
        while history:
            try:
                oldest = datetime.fromisoformat(str(history[0].get("generated_at")))
            except ValueError:
                history.popleft()
                continue
            if (latest - oldest).total_seconds() <= _HISTORY_S:
                break
            history.popleft()

    async def _fetch(self, node: Mapping[str, Any]) -> Dict[str, Any]:
        alias = str(node["alias"])
        session = self._remote_sessions.get(alias)
        if self._stopping or not _pollable(node) or session is None:
            raise RuntimeError(f"设备不能使用远端 NVML 采样：{alias}")
        target = _target_alias(node)
        payload = await session.sample(target, self._ssh_command(target, _NVML_COMMAND))
        return {"alias": alias, **payload}

    def _ssh_command(self, alias: str, command: str) -> list[str]:
        return [
            "ssh", "-T",
            "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=8",
            "-o", "ControlMaster=auto",
            "-o", f"ControlPath={self._control_dir / 'cm-%C'}",
            "-o", "ControlPersist=600",
            "-o", "ServerAliveInterval=5",
            "-o", "ServerAliveCountMax=2",
            "--", alias, command,
        ]

    async def _run(
        self, alias: str, script: str, local: bool, timeout_s: float = _TIMEOUT_S
    ) -> str:
        command = None if local else self._ssh_command(alias, shlex.join(["python3", "-u", "-c", RUNNER_SOURCE]))
        try:
            rc, stdout, stderr = await run_managed(["bash", "-lc", script], timeout_s=timeout_s,
                                                  target="local" if local else f"ssh:{alias}", transport=command)
        except asyncio.TimeoutError as exc:
            raise RuntimeError(f"命令在 {timeout_s} 秒内没有返回，进程已清理") from exc
        if rc != 0:
            raise RuntimeError(stderr.strip() or f"命令退出码 {rc}")
        return stdout

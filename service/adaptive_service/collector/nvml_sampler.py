from __future__ import annotations

import json
import logging
import select
import signal
import sys
from datetime import datetime
from time import perf_counter_ns
from typing import Any

import psutil
import pynvml


_MIB = 1024 ** 2
_SESSION_ERRORS = frozenset({
    pynvml.NVML_ERROR_UNINITIALIZED,
    pynvml.NVML_ERROR_DRIVER_NOT_LOADED,
    pynvml.NVML_ERROR_LIBRARY_NOT_FOUND,
    pynvml.NVML_ERROR_GPU_IS_LOST,
    pynvml.NVML_ERROR_NOT_FOUND,
    getattr(pynvml, "NVML_ERROR_GPU_NOT_FOUND", pynvml.NVML_ERROR_NOT_FOUND),
    pynvml.NVML_ERROR_RESET_REQUIRED,
    pynvml.NVML_ERROR_INVALID_ARGUMENT,
    pynvml.NVML_ERROR_OPERATING_SYSTEM,
    pynvml.NVML_ERROR_LIB_RM_VERSION_MISMATCH,
})

logger = logging.getLogger(__name__)


def _decode_nvml_text(value: Any) -> str:
    return value.decode("utf-8") if isinstance(value, bytes) else str(value)


class NVMLSampler:
    def __init__(self) -> None:
        self._initialized = False
        self._driver_version: str | None = None
        self._devices: list[tuple[int, Any, str, str]] = []

    def _initialize(self) -> None:
        try:
            # psutil 的非阻塞 CPU 读数以当前线程内的上一次读取为基准。
            psutil.cpu_percent(interval=None)
            pynvml.nvmlInit()
            self._initialized = True
            for index in range(pynvml.nvmlDeviceGetCount()):
                handle = pynvml.nvmlDeviceGetHandleByIndex(index)
                name = _decode_nvml_text(pynvml.nvmlDeviceGetName(handle))
                uuid = _decode_nvml_text(pynvml.nvmlDeviceGetUUID(handle))
                self._devices.append((index, handle, name, uuid))
            if not self._devices:
                raise RuntimeError("未发现 NVIDIA GPU")
            self._driver_version = _decode_nvml_text(pynvml.nvmlSystemGetDriverVersion())
        except Exception:
            self._close_after_failure()
            raise

    def sample(self) -> dict[str, Any]:
        try:
            if not self._initialized:
                self._initialize()
            started = perf_counter_ns()
            readings = [
                (
                    index, name, uuid,
                    pynvml.nvmlDeviceGetUtilizationRates(handle).gpu,
                    pynvml.nvmlDeviceGetMemoryInfo(handle, version=pynvml.nvmlMemory_v2),
                    pynvml.nvmlDeviceGetTemperature(handle, pynvml.NVML_TEMPERATURE_GPU),
                    pynvml.nvmlDeviceGetPowerUsage(handle),
                )
                for index, handle, name, uuid in self._devices
            ]
            elapsed_ms = (perf_counter_ns() - started) / 1_000_000
            devices = []
            for index, name, uuid, utilization, memory, temperature, power_mw in readings:
                if memory.total <= 0 or not (0 <= memory.used <= memory.total and 0 <= memory.free <= memory.total):
                    raise RuntimeError(f"GPU{index} NVML v2 显存读数无效")
                devices.append({
                    "index": index,
                    "uuid": uuid,
                    "name": name,
                    "utilization_percent": utilization,
                    "memory_total_mib": round(memory.total / _MIB, 2),
                    "memory_used_mib": round(memory.used / _MIB, 2),
                    "memory_free_mib": round(memory.free / _MIB, 2),
                    "temperature": temperature,
                    "power_w": round(power_mw / 1000, 1),
                    "processes": [],
                })
            cpu_percent = psutil.cpu_percent(interval=None)
            memory = psutil.virtual_memory()
            return {
                "observed_at": datetime.now().astimezone().isoformat(),
                "sampling": "nvml",
                "driver_version": self._driver_version,
                "nvml_read_ms": round(elapsed_ms, 3),
                "cpu_percent": cpu_percent,
                "memory_total_mib": round(memory.total / _MIB, 2),
                "memory_used_mib": round((memory.total - memory.available) / _MIB, 2),
                "devices": devices,
            }
        except (pynvml.NVMLError, psutil.Error, OSError, RuntimeError, ValueError) as exc:
            if self._initialized and isinstance(exc, pynvml.NVMLError) and exc.value in _SESSION_ERRORS:
                self._close_after_failure()
            raise RuntimeError(f"NVML 采样失败：{exc}") from exc

    def _close_after_failure(self) -> None:
        try:
            self.close()
        except Exception:
            # 关停异常不覆盖当前初始化或采样失败的原因。
            logger.debug("NVML 失败后关闭会话时出错", exc_info=True)

    def close(self) -> None:
        self._devices.clear()
        self._driver_version = None
        if self._initialized:
            self._initialized = False
            try:
                pynvml.nvmlShutdown()
            except pynvml.NVMLError_Uninitialized:
                # 驱动已释放会话。
                pass


def _serve(timeout_s: float, idle_s: float) -> None:
    sampler = NVMLSampler()
    try:
        # 每次请求只读取一行，断开 SSH 或空闲到期即退出。
        while select.select([sys.stdin], [], [], idle_s)[0]:
            request = sys.stdin.buffer.readline()
            if not request:
                return
            if request != b"sample\n":
                raise ValueError("无效的 NVML 采样请求")
            signal.setitimer(signal.ITIMER_REAL, timeout_s)
            try:
                try:
                    reply = {"sample": sampler.sample()}
                except RuntimeError as exc:
                    reply = {"error": str(exc)}
                print(json.dumps(reply, ensure_ascii=False), flush=True)
            finally:
                signal.setitimer(signal.ITIMER_REAL, 0)
    finally:
        sampler.close()


if __name__ == "__main__":
    _serve(*map(float, sys.argv[1:]))

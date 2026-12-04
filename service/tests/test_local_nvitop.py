from __future__ import annotations

import asyncio
import getpass
import os
import socket
import sys
import threading
import time
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

import psutil
import pynvml
import pytest
from fastapi.testclient import TestClient

from adaptive_core.models import NodeConfig
from adaptive_service.app import create_app
from adaptive_service.collector.nvitop import _REFRESH_S
from adaptive_service.collector.nvml_sampler import NVMLSampler
from adaptive_service.collector.probe import collect_inventory
from adaptive_service.collector.service import CollectorSettings


@pytest.fixture(scope="module")
def local_inventory():
    node = NodeConfig(alias=socket.gethostname(), address="127.0.0.1", user=getpass.getuser())
    inventory = asyncio.run(collect_inventory([node], collect_gpu=False))
    observed = inventory["nodes"][0]
    assert observed["reachable"] and observed["channel"] == "local", observed["errors"]
    assert observed["connection"]["channel"] == "local"
    return inventory


def _app(tmp_path: Path, inventory: dict):
    settings = CollectorSettings(state_dir=tmp_path, interval_s=0)
    app = create_app(settings, auto_refresh_on_start=False)
    app.state.db.save_snapshot(inventory)
    return app


@pytest.mark.parametrize("channel_field", ["node", "connection"])
def test_local_passive_reads_do_not_start_sampling_or_process_details(
    tmp_path: Path, local_inventory: dict, channel_field: str,
):
    node = dict(local_inventory["nodes"][0])
    node.pop("connection" if channel_field == "node" else "channel")
    app = _app(tmp_path, {**local_inventory, "nodes": [node]})
    alias = node["alias"]
    endpoint = f"/api/v1/nodes/{alias}/nvitop"
    # 不启动 lifespan，验证普通 GET 在缓存未就绪时的行为。
    client = TestClient(app)
    for path in (endpoint, endpoint + "?retry=1"):
        response = client.get(path)
        assert response.status_code == 503 and "尚未就绪" in response.text
    response = client.get(endpoint + "/text")
    assert response.status_code == 503 and "?refresh=1" in response.text
    page = client.get(f"/nvitop/{alias}")
    assert page.status_code == 200 and "完整进程详情 · 按需刷新" in page.text
    assert app.state.nvitop._local_worker is None


def _wait_for_sample(
    client: TestClient, endpoint: str, previous: str = "", *, pending_error: str = "尚未就绪",
) -> dict:
    deadline = time.monotonic() + 2 * _REFRESH_S
    while time.monotonic() < deadline:
        response = client.get(endpoint)
        if response.status_code == 200 and response.json()["observed_at"] != previous:
            return response.json()
        assert response.status_code == 200 or (response.status_code == 503 and pending_error in response.text), response.text
        time.sleep(0.1)
    pytest.fail(f"没有收到新的本机 NVML 样本：{response.text}")


@pytest.mark.skipif(os.environ.get("ADAPTIVE_TEST_REAL_GPU") != "1", reason="需要真实 NVIDIA GPU 和 nvitop")
def test_resident_nvml_updates_cache_and_reuses_it_for_gpu_state_and_claim(
    tmp_path: Path, local_inventory: dict,
):
    app = _app(tmp_path, local_inventory)
    alias = local_inventory["nodes"][0]["alias"]
    node_path = f"/api/v1/nodes/{alias}"
    endpoint = node_path + "/nvitop"
    calls = Counter()

    def record_nvml(frame, event, arg):
        if event == "call" and frame.f_globals.get("__name__") == "pynvml":
            calls[frame.f_code.co_name] += 1

    previous_profile = getattr(threading, "getprofile", lambda: None)()
    threading.setprofile(record_nvml)
    try:
        with TestClient(app) as client:
            first = _wait_for_sample(client, endpoint)
            recent = _wait_for_sample(client, endpoint, first["observed_at"])
            assert len(recent["samples"]) > len(first["samples"])
            response = client.get(endpoint + "?refresh=1")
            assert response.status_code == 200, response.text
            fresh = response.json()
            assert fresh["observed_at"] > recent["observed_at"]
            assert fresh["sampling"] == "nvml" and fresh["devices"]
            assert 0 <= fresh["cpu_percent"] <= 100
            assert fresh["memory_total_mib"] == round(psutil.virtual_memory().total / 1024**2, 2)
            assert 0 < fresh["memory_used_mib"] <= fresh["memory_total_mib"]
            assert all(device["processes"] == [] for device in fresh["devices"])
            assert all(device["memory_used_mib"] + device["memory_free_mib"] <= device["memory_total_mib"] + 0.01
                       for device in fresh["devices"])

            response = client.get(node_path + "/gpu-state")
            assert response.status_code == 200, response.text
            state = response.json()
            assert state["sampling"] == "nvml"
            cutoff = datetime.fromisoformat(state["observed_at"]) - timedelta(seconds=state["window_s"])
            used = {
                device["index"]: max(
                    item["memory_used_mib"]
                    for item in fresh["samples"]
                    if item["gpu_index"] == device["index"] and datetime.fromisoformat(item["generated_at"]) >= cutoff
                )
                for device in fresh["devices"]
            }
            assert {gpu["index"]: gpu["state"] for gpu in state["gpus"]} == {
                index: "idle" if mib <= state["max_memory_mib"] else "occupied"
                for index, mib in used.items()
            }

            response = client.post("/api/v1/plans", json={
                "name": "核对本机 NVML 样本",
                "devices": [{"alias": alias, "gpu_index": index} for index in sorted(used)],
            })
            assert response.status_code == 200, response.text
            claim = client.post(f"/api/v1/plans/{response.json()['plan_id']}/claim", json={"target": getpass.getuser()})
            assert client.get(endpoint).json() == fresh
            if all(mib <= state["max_memory_mib"] for mib in used.values()):
                assert claim.status_code == 200, claim.text
            else:
                assert claim.status_code == 409, claim.text
                assert {item["reason"] for item in claim.json()["detail"]["conflicts"]} == {"occupied"}
            response = client.get(endpoint + "/text?refresh=1")
            assert response.status_code == 200, response.text
            assert "Driver Version" in response.text
            assert not app.state.nvitop._tasks
    finally:
        threading.setprofile(previous_profile)
    assert calls["nvmlInit"] == calls["nvmlShutdown"] == 1
    assert calls["nvmlDeviceGetCount"] == 1
    assert calls["nvmlDeviceGetHandleByIndex"] == len(fresh["devices"])
    assert not any("RunningProcesses" in name for name in calls)
    assert app.state.nvitop.cached(alias, local=True) is None


@pytest.mark.skipif(os.environ.get("ADAPTIVE_TEST_REAL_GPU") != "1", reason="需要真实 NVIDIA GPU")
def test_nvml_initialization_clears_the_session_if_device_discovery_fails():
    sampler = NVMLSampler()
    interrupted = False

    def interrupt_device_discovery(frame, event, arg):
        nonlocal interrupted
        if (event == "call" and frame.f_globals.get("__name__") == "pynvml"
                and frame.f_code.co_name == "nvmlDeviceGetName" and not interrupted):
            interrupted = True
            pynvml.nvmlShutdown()

    previous_profile = sys.getprofile()
    try:
        sys.setprofile(interrupt_device_discovery)
        with pytest.raises(pynvml.NVMLError_Uninitialized):
            sampler._initialize()
        sys.setprofile(previous_profile)
        assert interrupted
        assert not sampler._initialized and not sampler._devices
        assert sampler.sample()["devices"]
    finally:
        sys.setprofile(previous_profile)
        sampler.close()


@pytest.mark.skipif(os.environ.get("ADAPTIVE_TEST_REAL_GPU") != "1", reason="需要真实 NVIDIA GPU")
def test_resident_nvml_recovers_with_refresh_and_background_retry(tmp_path: Path, local_inventory: dict):
    app = _app(tmp_path, local_inventory)
    manager = app.state.nvitop
    alias = local_inventory["nodes"][0]["alias"]
    endpoint = f"/api/v1/nodes/{alias}/nvitop"
    recovery_endpoint = f"{endpoint}?refresh=1"
    with TestClient(app) as client:
        first = _wait_for_sample(client, endpoint)
        # 只关闭当前测试进程的 NVML 会话，由真实驱动返回失效错误。
        pynvml.nvmlShutdown()
        failed = client.get(recovery_endpoint)
        assert failed.status_code == 503 and "Uninitialized" in failed.json()["error"]
        passive = client.get(endpoint)
        assert passive.status_code == 503 and passive.json() == failed.json()
        assert manager.cached(alias, local=True) is None and not manager._local_history
        assert not manager._local_sampler._initialized and not manager._local_sampler._devices

        recovered = client.get(recovery_endpoint)
        assert recovered.status_code == 200, recovered.text
        payload = recovered.json()
        assert payload["observed_at"] > first["observed_at"]
        assert {sample["node_observed_at"] for sample in payload["samples"]} == {payload["observed_at"]}
        assert manager.error(alias, local=True) is None

        pynvml.nvmlShutdown()
        deadline = time.monotonic() + 2 * _REFRESH_S
        while time.monotonic() < deadline:
            passive = client.get(endpoint)
            if passive.status_code == 503:
                break
            assert passive.status_code == 200, passive.text
            time.sleep(0.1)
        assert passive.status_code == 503 and passive.json() == failed.json()
        assert manager.cached(alias, local=True) is None and not manager._local_history
        automatic = _wait_for_sample(client, endpoint, payload["observed_at"], pending_error="Uninitialized")
        assert automatic["observed_at"] > payload["observed_at"]
        assert {sample["node_observed_at"] for sample in automatic["samples"]} == {automatic["observed_at"]}
        assert manager.error(alias, local=True) is None
        assert all(device["processes"] == [] for device in automatic["devices"])

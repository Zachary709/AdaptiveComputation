from __future__ import annotations

import asyncio
import getpass
import os
import socket
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from adaptive_core.models import NodeConfig
from adaptive_service.app import create_app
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
def test_local_node_is_excluded_from_polling_even_with_legacy_requests(
    tmp_path: Path, local_inventory: dict, channel_field: str,
):
    node = dict(local_inventory["nodes"][0])
    node.pop("connection" if channel_field == "node" else "channel")
    app = _app(tmp_path, {**local_inventory, "nodes": [node]})
    alias = node["alias"]
    endpoint = f"/api/v1/nodes/{alias}/nvitop"
    with TestClient(app) as client:
        for path in (endpoint, endpoint + "?retry=1", endpoint + "/text"):
            response = client.get(path)
            assert response.status_code == 503, response.text
            assert "?refresh=1" in response.text
        page = client.get(f"/nvitop/{alias}")
        assert page.status_code == 200
        assert "本机仅按需刷新" in page.text
        assert not app.state.nvitop._tasks
        assert app.state.nvitop.cached(alias, local=True) is None


@pytest.mark.skipif(os.environ.get("ADAPTIVE_TEST_REAL_GPU") != "1", reason="需要真实 NVIDIA GPU 和 nvitop")
def test_local_queries_and_claim_sample_real_gpus_without_starting_polling(
    tmp_path: Path, local_inventory: dict,
):
    app = _app(tmp_path, local_inventory)
    alias = local_inventory["nodes"][0]["alias"]
    node_path = f"/api/v1/nodes/{alias}"
    endpoint = node_path + "/nvitop"
    with TestClient(app) as client:
        response = client.get(endpoint + "?refresh=1")
        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["sampling"] == "on-demand"
        assert payload["devices"]
        assert client.get(endpoint).json() == payload

        response = client.get(node_path + "/gpu-state")
        assert response.status_code == 200, response.text
        state = response.json()
        assert state["sampling"] == "on-demand"
        fresh = client.get(endpoint).json()
        assert datetime.fromisoformat(fresh["observed_at"]) > datetime.fromisoformat(payload["observed_at"])
        observed = datetime.fromisoformat(state["observed_at"])
        cutoff = observed - timedelta(seconds=state["window_s"])
        used = {
            device["index"]: max(
                item["memory_total_mib"] - item["memory_free_mib"]
                for item in fresh["samples"]
                if item["gpu_index"] == device["index"] and datetime.fromisoformat(item["generated_at"]) >= cutoff
            )
            for device in fresh["devices"]
        }
        assert {gpu["index"]: gpu["state"] for gpu in state["gpus"]} == {
            index: "idle" if mib <= state["max_memory_mib"] else "occupied"
            for index, mib in used.items()
        }

        response = client.get(endpoint + "/text?refresh=1")
        assert response.status_code == 200, response.text
        assert "Driver Version" in response.text

        response = client.post("/api/v1/plans", json={
            "name": "本机按需检测",
            "devices": [{"alias": alias, "gpu_index": index} for index in sorted(used)],
        })
        assert response.status_code == 200, response.text
        claim = client.post(f"/api/v1/plans/{response.json()['plan_id']}/claim", json={"target": getpass.getuser()})
        checked = client.get(endpoint).json()
        assert datetime.fromisoformat(checked["observed_at"]) > datetime.fromisoformat(fresh["observed_at"])
        assert len({item["node_observed_at"] for item in checked["samples"]}) == 3
        assert claim.status_code in (200, 409), claim.text
        if claim.status_code == 200:
            assert len(claim.json()["devices"]) == len(used)
        else:
            assert {item["reason"] for item in claim.json()["detail"]["conflicts"]} == {"occupied"}
        assert not app.state.nvitop._tasks

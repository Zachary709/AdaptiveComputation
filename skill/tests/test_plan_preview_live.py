from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
from urllib.parse import quote

import pytest

from opensmi import cli
from opensmi.client import ServiceClient


_REQUIRED_ENV = (
    "ADAPTIVE_PREVIEW_TEST_SERVER",
    "ADAPTIVE_PREVIEW_TEST_MANIFEST",
    "ADAPTIVE_PREVIEW_TEST_PLAN_IDS",
)


@pytest.mark.skipif(
    not all(os.environ.get(name) for name in _REQUIRED_ENV),
    reason="需要真实服务、任务清单和至少两个可预览的登记计划",
)
def test_preview_queries_only_current_registered_plan_devices():
    server = os.environ["ADAPTIVE_PREVIEW_TEST_SERVER"]
    manifest = Path(os.environ["ADAPTIVE_PREVIEW_TEST_MANIFEST"]).resolve()
    plan_ids = json.loads(os.environ["ADAPTIVE_PREVIEW_TEST_PLAN_IDS"])
    assert len(set(plan_ids)) >= 2
    project = manifest.parent.parent if manifest.parent.name == ".adaptive-computation" else manifest.parent
    root = Path(__file__).resolve().parents[2]
    intermediate = root / ".work" / "plan-preview"
    intermediate.mkdir(parents=True, exist_ok=True)
    state = Path(tempfile.mkdtemp(prefix="live-", dir=intermediate))
    client = ServiceClient.from_environment(server=server)
    previous_directory = Path.cwd()
    previous_profile = sys.getprofile()
    requests = []

    # 记录真实 HTTP 调用，不替换客户端或返回数据。
    def record_request(frame, event, arg):
        if event == "call" and frame.f_code is ServiceClient._request.__code__:
            requests.append((frame.f_locals["method"], frame.f_locals["path"]))

    try:
        os.chdir(project)
        for plan_id in plan_ids:
            registered = client.plan(plan_id)
            devices = registered["devices"]
            assert devices
            requests.clear()
            sys.setprofile(record_request)
            try:
                code = cli.main([
                    "--server", server,
                    "--state-dir", str(state),
                    "submit", str(manifest),
                    "--plan-id", plan_id,
                    "--dry-run", "--json",
                ])
            finally:
                sys.setprofile(previous_profile)
            (state / f"{plan_id}-requests.json").write_text(
                json.dumps(requests, indent=2) + "\n", encoding="utf-8"
            )
            assert code == 0
            assert requests
            assert all(method == "GET" for method, path in requests)
            assert ("GET", f"/api/v1/plans/{quote(plan_id, safe='')}") in requests
            assert ("GET", "/api/v1/plans") not in requests
            expected_aliases = {device["alias"] for device in devices}
            assert {path for method, path in requests if path.endswith("/gpu-state")} == {
                f"/api/v1/nodes/{quote(alias, safe='')}/gpu-state"
                for alias in expected_aliases
            }
            previews = list((state / "plans").glob("*.preview.json"))
            assert len(previews) == 1
            plan = json.loads(previews[0].read_text(encoding="utf-8"))
            assert plan["preview_plan_id"] == plan_id
            assert "server_plan_id" not in plan
            assert set(plan["nodes"]) == expected_aliases
            expected_devices = {(device["alias"], device["gpu_index"]) for device in devices}
            assert set(cli._plan_gpus(plan)) <= expected_devices
            assert not (state / "plan-cache.json").exists()
            assert list((state / "plans").glob("*.json")) == previews
            results = list(state.glob("preview-*.json"))
            assert len(results) == 1
            result = json.loads(results[0].read_text(encoding="utf-8"))
            assert result["ok"]
            assert all(task["status"] == "dry-run" for task in result["tasks"])
    finally:
        sys.setprofile(previous_profile)
        os.chdir(previous_directory)
    print(f"真实服务预览与 HTTP 请求记录：{state}")

import asyncio
import getpass
import json
import os
import shlex
import signal
import socket
import sys
from pathlib import Path

import httpx
import psutil
import pytest
from fastapi import FastAPI

from adaptive_core import processes
from adaptive_core.managed_runner import _enable_reaper
from adaptive_core.processes import ProcessCleanupError, run_managed
from adaptive_service.api import inventory
from adaptive_service.collector.service import CollectorSettings, InventoryCollector
from adaptive_service.store.db import Database


def test_manual_recheck_only_runs_after_owned_processes_exit(tmp_path: Path):
    async def scenario():
        _enable_reaper()
        config = tmp_path / "ssh_config"
        alias = socket.gethostname()
        config.write_text(f"Host {alias}\n  HostName 127.0.0.1\n  User {getpass.getuser()}\n", encoding="utf-8")
        settings = CollectorSettings(state_dir=tmp_path, ssh_config=config, interval_s=0)
        database = Database(settings.database_path)
        database.init_schema()
        collector = InventoryCollector(database, settings)
        healthy = await collector.refresh(actor="verification")
        observed = database.latest_snapshot()
        assert observed["nodes"] and all(node["reachable"] for node in observed["nodes"])

        marker = tmp_path / "owned-command.pid"
        script = f"printf '%s' \"$$\" > {shlex.quote(str(marker))}; exec sleep 120"
        operation = asyncio.create_task(run_managed(["bash", "-c", script], timeout_s=2))
        child = launcher = supervisor = None
        try:
            deadline = asyncio.get_running_loop().time() + 10
            while not marker.exists() or not marker.read_text():
                assert asyncio.get_running_loop().time() < deadline
                if operation.done():
                    await operation
                await asyncio.sleep(0.02)
            child = psutil.Process(int(marker.read_text()))
            launcher = psutil.Process(os.getpgid(child.pid))
            supervisor = launcher.parent()
            assert supervisor is not None
            supervisor.suspend()
            with pytest.raises(ProcessCleanupError):
                await operation
            assert child.is_running()
            failed = await collector.refresh(actor="verification")
            disconnected = database.latest_snapshot()
            assert failed["snapshot_id"] != healthy["snapshot_id"]
            assert all(not node["reachable"] and node["stale"] for node in disconnected["nodes"])
            skipped = await collector.refresh(actor="verification", mode="online")
            assert skipped["checked"] == 0
            assert skipped["snapshot_id"] == failed["snapshot_id"]

            app = FastAPI()
            app.state.db = database
            app.state.collector = collector
            app.include_router(inventory.router, prefix="/api/v1")
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
                async def wait_job(ident):
                    deadline = asyncio.get_running_loop().time() + settings.timeout_s * 3
                    while True:
                        response = await client.get(f"/api/v1/jobs/{ident}")
                        response.raise_for_status()
                        job = response.json()
                        if job["status"] != "running":
                            return job
                        assert asyncio.get_running_loop().time() < deadline
                        await asyncio.sleep(0.02)

                async with collector._get_lock():
                    first = await client.post("/api/v1/inventory/recheck-disconnected")
                    repeated = await client.post("/api/v1/inventory/recheck-disconnected")
                    first.raise_for_status()
                    repeated.raise_for_status()
                    assert first.json()["id"] == repeated.json()["id"]
                refused = await wait_job(first.json()["id"])
                assert refused["status"] == "succeeded"
                assert refused["checked"] == 1 and refused["recovered"] == 0
                assert child.is_running()

                os.killpg(launcher.pid, signal.SIGKILL)
                _, alive = psutil.wait_procs([launcher, child], timeout=10)
                assert not alive
                result = await client.post("/api/v1/inventory/recheck-disconnected")
                result.raise_for_status()
                recovered = await wait_job(result.json()["id"])
                assert recovered["status"] == "succeeded"
                assert recovered["checked"] == 1 and recovered["recovered"] == 1
                assert "local" not in processes._BLOCKED
                snapshot = await client.get("/api/v1/snapshot")
                snapshot.raise_for_status()
                assert all(node["reachable"] and not node["stale"] for node in snapshot.json()["nodes"])
                unchanged = snapshot.json()
                result = await client.post("/api/v1/inventory/recheck-disconnected")
                result.raise_for_status()
                empty = await wait_job(result.json()["id"])
                assert empty["checked"] == 0
                assert database.latest_snapshot() == unchanged
        finally:
            if supervisor is not None and supervisor.is_running():
                supervisor.resume()
            if not operation.done():
                operation.cancel()
                await asyncio.gather(operation, return_exceptions=True)
            if launcher is not None and launcher.is_running():
                os.killpg(launcher.pid, signal.SIGKILL)
            psutil.wait_procs([value for value in (launcher, child) if value is not None], timeout=10)
            await collector.stop()
    asyncio.run(scenario())


def test_command_is_not_started_without_controller_permission(tmp_path: Path):
    async def scenario():
        marker = tmp_path / "command.pid"
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-u", "-c", processes.RUNNER_SOURCE,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        try:
            assert json.loads(await proc.stdout.readline()) == {"ready": True}
            request = {"argv": ["bash", "-c", f"printf '%s' \"$$\" > {shlex.quote(str(marker))}"], "timeout": 20}
            proc.stdin.write((json.dumps(request) + "\n").encode())
            await proc.stdin.drain()
            started = json.loads(await proc.stdout.readline())
            assert started["started"] and started["pgid"] > 1
            proc.stdin.close()
            result = json.loads(await proc.stdout.read())
            await proc.wait()
            assert proc.returncode == 0, (await proc.stderr.read()).decode()
            assert result["status"] == "cancelled" and result["cleaned"]
            assert not marker.exists()
            with pytest.raises(ProcessLookupError):
                os.killpg(started["pgid"], 0)
        finally:
            proc.stdin.close()
            if proc.returncode is None:
                proc.kill()
            await proc.wait()
    asyncio.run(scenario())

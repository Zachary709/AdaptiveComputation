from __future__ import annotations

import asyncio
import getpass
import os
import socket
from pathlib import Path

from adaptive_core.models import NodeConfig
from adaptive_service.collector.probe import collect_inventory
from adaptive_service.store.db import AUDIT_HISTORY_LIMIT, SNAPSHOT_HISTORY_LIMIT, Database


async def _local_inventory(previous=None, *, collect_gpu=False):
    node = NodeConfig(alias=socket.gethostname(), address="127.0.0.1", user=getpass.getuser())
    inventory = await collect_inventory([node], previous=previous, collect_gpu=collect_gpu)
    assert inventory["nodes"][0]["reachable"], inventory["nodes"][0]["errors"]
    return inventory


def test_telemetry_updates_same_snapshot_with_latest_payload(tmp_path: Path):
    async def observe():
        first = await _local_inventory()
        await asyncio.sleep(1)
        return first, await _local_inventory(first)

    first, latest = asyncio.run(observe())
    assert first["generated_at"] != latest["generated_at"]
    assert first["nodes"][0]["observed_at"] != latest["nodes"][0]["observed_at"]
    database = Database(tmp_path / "service.db")
    database.init_schema()
    first_id = database.save_snapshot(first)["snapshot_id"]
    assert database.save_snapshot(latest) == {"snapshot_id": first_id, "inserted": False}
    assert database.latest_snapshot() == database.snapshot(first_id) == {**latest, "snapshot_id": first_id}
    assert database.latest_snapshot_revision() == {"snapshot_id": first_id, "generated_at": latest["generated_at"]}
    assert len(database.snapshot_history()) == 1


def test_history_is_bounded_without_pruning_live_configuration_or_gpu_series(tmp_path: Path):
    gpu_enabled = os.environ.get("ADAPTIVE_TEST_REAL_GPU") == "1"
    inventory = asyncio.run(_local_inventory(collect_gpu=gpu_enabled))
    node = inventory["nodes"][0]
    alias = node["alias"]
    database = Database(tmp_path / "service.db")
    database.init_schema()
    database.sync_nodes(inventory["nodes"])
    registration = [tmp_path / "first", tmp_path / "second"]
    for directory in registration:
        directory.mkdir()
    original_id = database.save_snapshot(inventory)["snapshot_id"]
    initial_series = database.gpu_series(alias)
    assert bool(initial_series) == gpu_enabled
    if initial_series:
        assert {item["generated_at"] for item in initial_series} == {node["gpu_observed_at"]}
    for index in range(AUDIT_HISTORY_LIMIT + 1):
        path = str(registration[index % len(registration)])
        database.upsert_work_path(alias, path, getpass.getuser())
        database.add_audit(getpass.getuser(), "node.work_path.register", alias, {"path": path})
        if index <= SNAPSHOT_HISTORY_LIMIT:
            version = database.save_snapshot({**inventory, "nodes": [{**node, "work_path": path}]})
            assert version["inserted"]
    database.reclaim_history_space()
    with database.connect() as connection:
        assert connection.execute("PRAGMA auto_vacuum").fetchone()[0] == 2
        assert connection.execute("SELECT count(*) FROM node_states").fetchone()[0] == 0
    assert database.snapshot(original_id) is None
    assert len(database.snapshot_history(SNAPSHOT_HISTORY_LIMIT + 1)) == SNAPSHOT_HISTORY_LIMIT
    assert len(database.list_audit(AUDIT_HISTORY_LIMIT + 1)) == AUDIT_HISTORY_LIMIT
    assert database.get_work_path(alias)["path"] == path
    assert {record["alias"] for record in database.known_nodes()} == {alias}
    assert database.gpu_series(alias) == initial_series

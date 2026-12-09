from __future__ import annotations

import asyncio
import getpass
import json
import logging
import os
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

from adaptive_core.models import NodeConfig
from adaptive_core.sshutil import is_local_node
from adaptive_core.state import get_state_dir, now_kst_iso

from ..config import load_all_clusters
from ..store.db import Database
from .probe import (
    _document_aliases,
    collect_inventory,
    collect_node_inventory,
    discover_ssh_nodes,
    is_ignored_alias,
    node_config_from_inventory_node,
)


logger = logging.getLogger(__name__)


def _next_gpu_inventory(now: datetime) -> datetime:
    scheduled = now.replace(hour=3, minute=0, second=0, microsecond=0)
    return scheduled if now < scheduled else scheduled + timedelta(days=1)


def _csv_env(name: str) -> List[str]:
    raw = os.environ.get(name, "")
    return [item.strip() for item in raw.split(",") if item.strip()]


@dataclass
class CollectorSettings:
    state_dir: Path = field(default_factory=lambda: get_state_dir())
    ssh_config: Path = field(
        default_factory=lambda: Path(os.environ.get("ADAPTIVE_SSH_CONFIG", "~/.ssh/config")).expanduser()
    )
    config_path: Optional[Path] = None
    from_ssh_config: bool = True
    storage_paths: List[str] = field(default_factory=lambda: _csv_env("ADAPTIVE_STORAGE_PATHS"))
    environment_paths: List[str] = field(default_factory=lambda: _csv_env("ADAPTIVE_ENVIRONMENT_PATHS"))
    interval_s: int = field(default_factory=lambda: int(os.environ.get("ADAPTIVE_COLLECT_INTERVAL", "60")))
    timeout_s: int = field(default_factory=lambda: int(os.environ.get("ADAPTIVE_COLLECT_TIMEOUT", "20")))
    benchmark: bool = field(default_factory=lambda: os.environ.get("ADAPTIVE_BENCHMARK", "") == "1")
    gpu_idle_window_s: int = field(
        default_factory=lambda: int(os.environ.get("ADAPTIVE_GPU_IDLE_WINDOW", "30"))
    )
    gpu_idle_max_memory_mib: int = field(
        default_factory=lambda: int(os.environ.get("ADAPTIVE_GPU_IDLE_MAX_MEMORY_MIB", "1024"))
    )

    @property
    def database_path(self) -> Path:
        return self.state_dir / "service.db"

    @property
    def resolved_config_path(self) -> Path:
        if self.config_path:
            return Path(self.config_path).expanduser().resolve()
        return Path(os.environ.get("ADAPTIVE_CONFIG", self.state_dir / "adaptive.json")).expanduser().resolve()


def _default_local_node(nodes: Sequence[NodeConfig]) -> List[NodeConfig]:
    selected = list(nodes)
    local_nodes = [node for node in selected if is_local_node(node)]
    if local_nodes:
        preferred = next((node for node in local_nodes if not node.alias.endswith("-frp")), local_nodes[0])
        local_aliases = {node.alias.removesuffix("-frp") for node in local_nodes}
        return [node for node in selected if node is preferred or (
            node not in local_nodes and node.alias.removesuffix("-frp") not in local_aliases
        )]
    aliases = {node.alias for node in selected}
    alias = "local"
    suffix = 2
    while alias in aliases:
        alias = f"local-{suffix}"
        suffix += 1
    selected.insert(0, NodeConfig(alias=alias, address="127.0.0.1", user=getpass.getuser()))
    return selected


def _dedupe_node_configs(nodes: Sequence[NodeConfig], preferred_aliases: set) -> List[NodeConfig]:
    selected: Dict[str, NodeConfig] = {}
    for node in nodes:
        settings = asdict(node)
        settings.pop("alias")
        key = json.dumps(settings, sort_keys=True)
        current = selected.get(key)
        if current is None or node.alias in preferred_aliases and current.alias not in preferred_aliases:
            selected[key] = node
    return list(selected.values())


def _merge_refreshed_nodes(
    configured: Sequence[NodeConfig], old_nodes: Sequence[Dict[str, Any]], fresh_nodes: Sequence[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    pending = list(fresh_nodes)
    merged = []
    configured_aliases = {node.alias for node in configured}
    for old in old_nodes:
        aliases = _document_aliases(old)
        replacement = next((node for node in fresh_nodes if aliases & _document_aliases(node)
                            or old.get("mac") and old.get("mac") == node.get("mac")), None)
        if replacement is not None:
            if replacement in pending:
                merged.append(replacement)
                pending.remove(replacement)
        elif aliases & configured_aliases:
            merged.append(old)
    return merged + pending


def attach_environment_records(
    nodes: Sequence[Mapping[str, Any]],
    records: Sequence[Mapping[str, Any]],
) -> List[Dict[str, Any]]:
    by_alias = {str(record.get("alias") or ""): record for record in records}
    attached: List[Dict[str, Any]] = []
    for raw_node in nodes:
        node = dict(raw_node)
        alias = str(node.get("alias") or "")
        record = by_alias.get(alias)
        software = dict(node.get("software") or {}) if isinstance(node.get("software"), Mapping) else {}
        environments = [
            dict(item)
            for item in software.get("environments", [])
            if isinstance(item, Mapping)
        ] if isinstance(software.get("environments"), list) else []
        if record is not None:
            manager = str(record.get("manager") or "").strip()
            environment_path = str(record.get("path") or "").strip()
            environments = [
                item
                for item in environments
                if not (
                    str(item.get("manager") or "").strip().lower() == manager.lower()
                    and (
                        manager.lower() in {"uv", "uv-managed"}
                        or str(item.get("path") or "").strip() == environment_path
                    )
                )
            ]
            if str(record.get("status") or "") in {"recorded", "reported"}:
                environments.append(
                    {
                        "manager": manager,
                        "path": environment_path,
                        "name": environment_path,
                        "version": str(record.get("version") or ""),
                        "project": str(record.get("project_path") or "") or None,
                        "source": str(record.get("source") or "skill"),
                        "status": str(record.get("status") or "reported"),
                    }
                )
        software["environments"] = environments
        node["software"] = software
        node["environment_record"] = dict(record) if record is not None else None
        node["environment_status"] = str(record.get("status") or "") if record is not None else None
        attached.append(node)
    return attached


def _disconnected(node: Mapping[str, Any]) -> bool:
    return node.get("reachable") is False or bool(node.get("stale"))


def _is_local_node_document(node: Mapping[str, Any]) -> bool:
    connection = node.get("connection") or {}
    return node.get("channel") == "local" or connection.get("channel") == "local"


def _gpu_static_signature(devices: Sequence[Mapping[str, Any]]) -> List[tuple[int, str, int]]:
    return sorted(
        (
            int(device["index"]),
            str(device.get("name") or ""),
            int(round(float(device.get("memory_total_mib") or 0))),
        )
        for device in devices
        if isinstance(device, Mapping) and device.get("index") is not None
    )


def _needs_nvml_gpu_backfill(node: Mapping[str, Any], payload: Mapping[str, Any]) -> bool:
    if not node.get("reachable") or node.get("stale"):
        return False
    nvml_devices = [
        device
        for device in (payload.get("devices") or [])
        if isinstance(device, Mapping) and device.get("index") is not None
    ]
    if not nvml_devices:
        return False
    hardware = node.get("hardware") if isinstance(node.get("hardware"), Mapping) else {}
    gpu = hardware.get("gpu") if isinstance(hardware.get("gpu"), Mapping) else {}
    existing = [device for device in (gpu.get("devices") or []) if isinstance(device, Mapping)]
    software = node.get("software") if isinstance(node.get("software"), Mapping) else {}
    if not existing or _gpu_static_signature(existing) != _gpu_static_signature(nvml_devices):
        return True
    return bool(payload.get("driver_version")) and not software.get("driver_version")


def _apply_nvml_gpu_inventory(
    node: Dict[str, Any], payload: Mapping[str, Any], *, idle_max_memory_mib: int,
) -> bool:
    if not _needs_nvml_gpu_backfill(node, payload):
        return False
    nvml_devices = [
        device
        for device in (payload.get("devices") or [])
        if isinstance(device, Mapping) and device.get("index") is not None
    ]
    hardware = dict(node.get("hardware") or {})
    old_gpu = hardware.get("gpu") if isinstance(hardware.get("gpu"), Mapping) else {}
    existing = [device for device in (old_gpu.get("devices") or []) if isinstance(device, Mapping)]
    software = dict(node.get("software") or {})
    driver = str(payload.get("driver_version") or "").strip() or None
    if driver and not software.get("driver_version"):
        software["driver_version"] = driver
    node["software"] = software

    if existing and _gpu_static_signature(existing) == _gpu_static_signature(nvml_devices):
        if driver:
            updated = [
                {**device, "driver_version": device.get("driver_version") or driver}
                for device in existing
            ]
            hardware["gpu"] = {**old_gpu, "devices": updated}
            node["hardware"] = hardware
        return True

    existing_by_index = {
        int(device["index"]): device
        for device in existing
        if device.get("index") is not None
    }
    devices: List[Dict[str, Any]] = []
    for raw in sorted(nvml_devices, key=lambda item: int(item["index"])):
        index = int(raw["index"])
        prev = existing_by_index.get(index, {})
        total = int(round(float(raw.get("memory_total_mib") or 0)))
        used = int(round(float(raw.get("memory_used_mib") or 0)))
        free = (
            int(round(float(raw["memory_free_mib"])))
            if raw.get("memory_free_mib") is not None
            else max(0, total - used)
        )
        util = (
            int(round(float(raw["utilization_percent"])))
            if raw.get("utilization_percent") is not None
            else None
        )
        temp = int(round(float(raw["temperature"]))) if raw.get("temperature") is not None else None
        power = float(raw["power_w"]) if raw.get("power_w") is not None else None
        available = used <= idle_max_memory_mib
        devices.append(
            {
                "index": index,
                "uuid": str(raw.get("uuid") or prev.get("uuid") or ""),
                "name": str(raw.get("name") or prev.get("name") or ""),
                "memory_total_mib": total,
                "memory_used_mib": used,
                "memory_free_mib": free,
                "utilization_gpu_percent": util,
                "utilization_memory_percent": prev.get("utilization_memory_percent"),
                "temperature_c": temp,
                "power_draw_w": power,
                "compute_capability": prev.get("compute_capability"),
                "sm_clock_mhz": prev.get("sm_clock_mhz"),
                "max_sm_clock_mhz": prev.get("max_sm_clock_mhz"),
                "power_limit_w": prev.get("power_limit_w"),
                "driver_version": driver or prev.get("driver_version"),
                "process_count": 0,
                "processes": [],
                "available": available,
                "availability_reason": None if available else "memory_in_use",
                "compute_efficiency": {
                    "observed_utilization_percent": util,
                    "benchmark_score": (prev.get("compute_efficiency") or {}).get("benchmark_score"),
                    "sm_clock_ratio_percent": (prev.get("compute_efficiency") or {}).get("sm_clock_ratio_percent"),
                },
            }
        )
    avg_utils = [float(item["utilization_gpu_percent"]) for item in devices if item.get("utilization_gpu_percent") is not None]
    available_indices = [int(item["index"]) for item in devices if item.get("available")]
    hardware["gpu"] = {
        "count": len(devices),
        "models": sorted({str(item["name"]) for item in devices if item.get("name")}),
        "devices": devices,
        "available_count": len(available_indices),
        "available_indices": available_indices,
        "compute_efficiency": {
            "definition": "observed utilization; benchmark_score is optional",
            "average_utilization_percent": (sum(avg_utils) / len(avg_utils)) if avg_utils else None,
            "benchmark_scores": dict((old_gpu.get("compute_efficiency") or {}).get("benchmark_scores") or {}),
        },
    }
    node["hardware"] = hardware
    availability = dict(node.get("availability") or {})
    availability["gpu_indices"] = available_indices
    node["availability"] = availability
    # 仅回填缺失或发生硬件变化的 GPU 清单；不改变常规 observed_at 以免频繁生成快照。
    node["gpu_observed_at"] = str(payload.get("observed_at") or node.get("observed_at") or now_kst_iso())
    return True


class InventoryCollector:
    def __init__(self, db: Database, settings: CollectorSettings):
        self.db = db
        self.settings = settings
        self._jobs: Dict[str, Dict[str, Any]] = {}
        self._refresh_tasks: set = set()
        self._lock: Optional[asyncio.Lock] = None
        self._scheduler: Optional[asyncio.Task] = None
        self._gpu_scheduler: Optional[asyncio.Task] = None
        self._nvitop: Optional[Any] = None
        self._stopping = False

    def attach_nvitop(self, nvitop: Any) -> None:
        self._nvitop = nvitop

    def _get_lock(self) -> asyncio.Lock:
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    def _nodes(self) -> List[NodeConfig]:
        config_path = self.settings.resolved_config_path
        if config_path.is_file():
            clusters = load_all_clusters(config_path)
            selected = list(clusters[0].nodes)
        else:
            selected = (
                discover_ssh_nodes(self.settings.ssh_config)
                if self.settings.ssh_config.is_file()
                else []
            )
        selected = _dedupe_node_configs(
            _default_local_node([node for node in selected if not is_ignored_alias(node.alias)]),
            set(self.db.list_work_paths()),
        )
        for node in selected:
            if not node.storage_paths:
                node.storage_paths = list(self.settings.storage_paths)
            if not node.environment_paths:
                node.environment_paths = list(self.settings.environment_paths)
        return selected

    def nodes_from_snapshot(self, payload: Mapping[str, Any]) -> Dict[str, NodeConfig]:
        result: Dict[str, NodeConfig] = {}
        for raw in payload.get("nodes", []):
            if not isinstance(raw, Mapping) or not raw.get("alias"):
                continue
            node = node_config_from_inventory_node(dict(raw))
            if node.address:
                result[node.alias] = node
        return result

    def start_refresh(
        self, actor: str = "service", *, disconnected_only: bool = False, collect_gpu: bool = True,
    ) -> Dict[str, Any]:
        kind = "inventory_recheck_disconnected" if disconnected_only else "inventory_refresh"
        if disconnected_only:
            for current in self._jobs.values():
                if current["kind"] == kind and current["status"] == "running":
                    return dict(current)
        job_id = uuid.uuid4().hex[:12]
        job = {
            "id": job_id,
            "kind": kind,
            "status": "running",
            "started_at": now_kst_iso(),
            "finished_at": None,
            "snapshot_id": None,
            "error": None,
            "actor": actor,
        }
        self._jobs[job_id] = job
        task = asyncio.create_task(self._run_refresh(job, collect_gpu=collect_gpu))
        self._refresh_tasks.add(task)
        task.add_done_callback(self._refresh_tasks.discard)
        return dict(job)

    async def _run_refresh(self, job: Dict[str, Any], *, collect_gpu: bool) -> None:
        try:
            async with self._get_lock():
                actor = str(job.get("actor") or "service")
                if job["kind"] == "inventory_recheck_disconnected":
                    snapshot = await self.refresh(actor=actor, mode="disconnected", collect_gpu=False)
                    job["checked"] = snapshot["checked"]
                    job["recovered"] = snapshot["recovered"]
                elif collect_gpu:
                    snapshot = await self.refresh(actor=actor)
                else:
                    snapshot = await self.refresh(actor=actor, collect_gpu=False)
            job["status"] = "succeeded"
            job["snapshot_id"] = snapshot.get("snapshot_id")
        except Exception as exc:
            job["status"] = "failed"
            job["error"] = str(exc)
        finally:
            job["finished_at"] = now_kst_iso()

    def job(self, job_id: str) -> Optional[Dict[str, Any]]:
        job = self._jobs.get(str(job_id))
        return dict(job) if job is not None else None

    async def refresh(
        self, actor: str = "service", *, mode: str = "all", collect_gpu: bool = True,
    ) -> Dict[str, Any]:
        if mode not in {"all", "online", "disconnected"}:
            raise ValueError(f"未知采集模式：{mode}")
        configured = self._nodes()
        previous = self.db.latest_snapshot()
        old_nodes = list((previous or {}).get("nodes") or [])
        by_alias = {alias: node for node in old_nodes for alias in _document_aliases(node)}
        if mode == "disconnected":
            nodes = [node for node in configured if node.alias in by_alias and _disconnected(by_alias[node.alias])]
        elif mode == "online":
            nodes = [node for node in configured if node.alias not in by_alias or not _disconnected(by_alias[node.alias])]
        else:
            nodes = configured
        if not nodes and previous is not None:
            return {"snapshot_id": previous["snapshot_id"], "inserted": False, "checked": 0, "recovered": 0}
        known_aliases: Dict[str, str] = {}
        known_macs: Dict[str, str] = {}
        work_aliases = set(self.db.list_work_paths())
        for item in self.db.known_nodes():
            alias = str(item.get("alias") or "")
            mac = str(item.get("mac") or "").strip().lower()
            if not alias or not mac:
                continue
            for candidate_alias in _document_aliases(item):
                known_macs[candidate_alias] = mac
            current = known_aliases.get(mac)
            if current is None:
                known_aliases[mac] = alias
            elif current.endswith("-frp") and not alias.endswith("-frp"):
                known_aliases[mac] = alias
            elif (
                alias in work_aliases
                and current not in work_aliases
                and not alias.endswith("-frp")
            ):
                known_aliases[mac] = alias
        document = await collect_inventory(
            nodes,
            timeout_s=self.settings.timeout_s,
            previous=previous,
            ssh_config=str(self.settings.ssh_config),
            benchmark=self.settings.benchmark,
            known_aliases=known_aliases,
            known_macs=known_macs,
            work_aliases=work_aliases,
            recover=mode == "disconnected",
            collect_gpu=collect_gpu,
        )
        fresh_nodes = list(document.get("nodes") or [])
        checked = len(fresh_nodes)
        recovered = sum(not _disconnected(node) for node in fresh_nodes)
        if mode != "all":
            document["nodes"] = _merge_refreshed_nodes(configured, old_nodes, fresh_nodes)
        if not collect_gpu and self._nvitop is not None:
            for node in document.get("nodes", []):
                alias = str(node.get("alias") or "")
                if not alias or not node.get("reachable") or node.get("stale"):
                    continue
                cached = self._nvitop.cached(alias, local=_is_local_node_document(node))
                if cached is not None:
                    _apply_nvml_gpu_inventory(
                        node, cached, idle_max_memory_mib=self.settings.gpu_idle_max_memory_mib,
                    )
        self.db.sync_nodes(document.get("nodes", []))
        records = self.db.list_environments()
        nodes = self._attach_paths(
            attach_environment_records(document.get("nodes", []), records)
        )
        payload = {
            "schema_version": document.get("schema_version", 1),
            "generated_at": document.get("generated_at") or now_kst_iso(),
            "collector": document.get("collector") or {},
            "nodes": nodes,
            "environment_records": records,
            "allocations": self.db.list_allocations(),
            "policy": load_policy(self.settings),
        }
        saved = self.db.save_snapshot(payload)
        self.db.add_audit(
            actor,
            "inventory.recheck_disconnected" if mode == "disconnected" else "inventory.refresh",
            "cluster",
            {
                "snapshot_id": saved["snapshot_id"],
                "inserted": saved["inserted"],
                "node_count": len(payload["nodes"]),
                "collect_gpu": collect_gpu,
            },
        )
        return {"snapshot_id": saved["snapshot_id"], "inserted": saved["inserted"],
                "checked": checked, "recovered": recovered}

    def _attach_paths(
        self, nodes: Sequence[Mapping[str, Any]]
    ) -> List[Dict[str, Any]]:
        registered = self.db.list_paths()
        attached: List[Dict[str, Any]] = []
        for raw_node in nodes:
            node = dict(raw_node)
            kinds = registered.get(str(node.get("alias") or ""), {})
            for kind in ("work", "data", "model"):
                record = kinds.get(kind)
                if record is not None:
                    node[f"{kind}_path"] = record["path"]
                    node[f"{kind}_path_registered_at"] = record["registered_at"]
                else:
                    node.pop(f"{kind}_path", None)
                    node.pop(f"{kind}_path_registered_at", None)
            attached.append(node)
        return attached

    async def sync_gpu_from_nvitop(
        self, alias: str, payload: Mapping[str, Any], actor: str = "nvitop",
    ) -> Optional[Dict[str, Any]]:
        latest = self.db.latest_snapshot()
        if latest is None:
            return None
        candidate = next(
            (node for node in (latest.get("nodes") or []) if str(node.get("alias") or "") == alias),
            None,
        )
        if candidate is None or not _needs_nvml_gpu_backfill(candidate, payload):
            return None
        lock = self._get_lock()
        if lock.locked():
            return None
        async with lock:
            latest = self.db.latest_snapshot()
            if latest is None:
                return None
            nodes = [dict(node) for node in (latest.get("nodes") or [])]
            target = next((node for node in nodes if str(node.get("alias") or "") == alias), None)
            if target is None or not _apply_nvml_gpu_inventory(
                target, payload, idle_max_memory_mib=self.settings.gpu_idle_max_memory_mib,
            ):
                return None
            self.db.sync_nodes(nodes)
            records = self.db.list_environments()
            snapshot_payload = dict(latest)
            snapshot_payload.pop("snapshot_id", None)
            snapshot_payload["generated_at"] = now_kst_iso()
            snapshot_payload["nodes"] = self._attach_paths(attach_environment_records(nodes, records))
            snapshot_payload["environment_records"] = records
            snapshot_payload["allocations"] = self.db.list_allocations()
            snapshot_payload["policy"] = load_policy(self.settings)
            saved = self.db.save_snapshot(snapshot_payload)
            self.db.add_audit(
                actor,
                "inventory.gpu_backfill",
                alias,
                {"snapshot_id": saved["snapshot_id"], "gpu_count": target["hardware"]["gpu"]["count"]},
            )
            return {"snapshot_id": saved["snapshot_id"], "inserted": saved["inserted"]}

    def publish_environment(self, alias: str, actor: str = "skill") -> Dict[str, Any]:
        latest = self.db.latest_snapshot()
        if latest is None:
            raise ValueError("no snapshot available; refresh inventory first")
        records = self.db.list_environments()
        payload = dict(latest)
        payload.pop("snapshot_id", None)
        payload["generated_at"] = now_kst_iso()
        payload["nodes"] = self._attach_paths(
            attach_environment_records(latest.get("nodes", []), records)
        )
        payload["environment_records"] = records
        payload["allocations"] = self.db.list_allocations()
        saved = self.db.save_snapshot(payload)
        self.db.add_audit(actor, "environment.publish", alias, {"snapshot_id": saved["snapshot_id"]})
        return {"snapshot_id": saved["snapshot_id"], "inserted": saved["inserted"]}

    def publish_path(self, alias: str, kind: str, actor: str = "skill") -> Dict[str, Any]:
        latest = self.db.latest_snapshot()
        if latest is None:
            raise ValueError("no snapshot available; refresh inventory first")
        records = self.db.list_environments()
        payload = dict(latest)
        payload.pop("snapshot_id", None)
        payload["generated_at"] = now_kst_iso()
        payload["nodes"] = self._attach_paths(
            attach_environment_records(latest.get("nodes", []), records)
        )
        payload["environment_records"] = records
        payload["allocations"] = self.db.list_allocations()
        saved = self.db.save_snapshot(payload)
        self.db.add_audit(
            actor, f"path.{kind}.publish", alias, {"snapshot_id": saved["snapshot_id"]}
        )
        return {"snapshot_id": saved["snapshot_id"], "inserted": saved["inserted"]}

    def publish_work_path(self, alias: str, actor: str = "skill") -> Dict[str, Any]:
        return self.publish_path(alias, "work", actor)

    def publish_allocations(self, actor: str = "service") -> Dict[str, Any]:
        latest = self.db.latest_snapshot()
        if latest is None:
            raise ValueError("no snapshot available; refresh inventory first")
        records = self.db.list_environments()
        payload = dict(latest)
        payload.pop("snapshot_id", None)
        payload["generated_at"] = now_kst_iso()
        payload["nodes"] = self._attach_paths(
            attach_environment_records(latest.get("nodes", []), records)
        )
        payload["environment_records"] = records
        payload["allocations"] = self.db.list_allocations()
        payload["policy"] = load_policy(self.settings)
        saved = self.db.save_snapshot(payload)
        self.db.add_audit(actor, "allocation.publish", "cluster", {"snapshot_id": saved["snapshot_id"]})
        return {"snapshot_id": saved["snapshot_id"], "inserted": saved["inserted"]}

    async def verify_environment(self, alias: str) -> Dict[str, Any]:
        latest = self.db.latest_snapshot()
        record = self.db.get_environment(alias)
        if latest is None or record is None:
            return {"alias": alias, "status": "skipped", "reason": "no snapshot or record"}
        nodes = self.nodes_from_snapshot(latest)
        node = nodes.get(alias)
        if node is None:
            return {"alias": alias, "status": "skipped", "reason": "node is not in inventory"}
        observed = await collect_node_inventory(
            node,
            timeout_s=self.settings.timeout_s,
            collect_gpu=False,
        )
        if not observed.get("reachable"):
            return {"alias": alias, "status": "pending", "reason": "node is unreachable"}
        conflict = _environment_conflict(record, observed)
        if conflict:
            self.db.mark_environment_conflict(alias, conflict)
            self.db.add_audit("service", "environment.conflict", alias, conflict)
            self.publish_environment(alias, actor="service")
            return {"alias": alias, "status": "conflict", "detail": conflict}
        self.db.mark_environment_verified(alias)
        self.db.add_audit("service", "environment.verified", alias, {"manager": record.get("manager")})
        self.publish_environment(alias, actor="service")
        return {"alias": alias, "status": "verified"}

    def start_scheduler(self) -> None:
        if self.settings.interval_s <= 0 or self._scheduler is not None:
            return
        self._scheduler = asyncio.create_task(self._scheduler_loop())
        self._gpu_scheduler = asyncio.create_task(self._gpu_scheduler_loop())

    async def _scheduler_loop(self) -> None:
        while not self._stopping:
            try:
                await asyncio.sleep(self.settings.interval_s)
            except asyncio.CancelledError:
                return
            try:
                lock = self._get_lock()
                if lock.locked():
                    continue
                async with lock:
                    await self.refresh(actor="scheduler", mode="online", collect_gpu=False)
                    self.db.reclaim_history_space()
            except Exception:
                logger.exception("资源采集失败，本轮未生成新快照")

    async def _gpu_scheduler_loop(self) -> None:
        while not self._stopping:
            # 使用服务器本地日历时间，避免按 24 小时累计运行偏差。
            scheduled = _next_gpu_inventory(datetime.now())
            logger.info("下次 GPU 完整采集：%s（服务器本地时间）", scheduled.isoformat(sep=" "))
            while (delay := scheduled.timestamp() - time.time()) > 0:
                await asyncio.sleep(delay)
            try:
                async with self._get_lock():
                    await self.refresh(actor="gpu-scheduler", mode="online", collect_gpu=True)
            except Exception:
                logger.exception("GPU 完整采集失败，本轮未生成新快照")

    async def stop(self) -> None:
        self._stopping = True
        pending = [*self._refresh_tasks, *(task for task in (self._scheduler, self._gpu_scheduler) if task is not None)]
        self._scheduler = self._gpu_scheduler = None
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._refresh_tasks.clear()


def load_policy(settings: CollectorSettings) -> Dict[str, Any]:
    config_path = settings.resolved_config_path
    policy: Dict[str, Any] = {"require_allocation": True, "all_users_token": "*"}
    if config_path.is_file():
        try:
            clusters = load_all_clusters(config_path)
        except (OSError, ValueError):
            return policy
        if clusters:
            policy.update(dict(clusters[0].policy))
    return policy


def _environment_conflict(record: Mapping[str, Any], observed: Mapping[str, Any]) -> Dict[str, Any]:
    manager = str(record.get("manager") or "").strip().lower()
    expected_version = str(record.get("version") or "").strip()
    software = observed.get("software") if isinstance(observed.get("software"), Mapping) else {}
    if manager in {"uv", "uv-managed"}:
        uv = software.get("uv") if isinstance(software.get("uv"), Mapping) else {}
        if not uv.get("installed"):
            return {"field": "uv.installed", "expected": True, "observed": False}
        observed_version = str(uv.get("version") or "").strip()
        if expected_version and observed_version and expected_version != observed_version:
            return {
                "field": "uv.version",
                "expected": expected_version,
                "observed": observed_version,
            }
        return {}
    expected_path = str(record.get("path") or "").strip()
    environments = software.get("environments") if isinstance(software.get("environments"), list) else []
    for item in environments:
        if not isinstance(item, Mapping):
            continue
        if str(item.get("manager") or "").strip().lower() != manager:
            continue
        item_path = str(item.get("path") or "").strip()
        if expected_path and item_path and expected_path != item_path:
            continue
        item_version = str(item.get("version") or "").strip()
        if expected_version and item_version and expected_version != item_version:
            return {
                "field": "environment.version",
                "expected": expected_version,
                "observed": item_version,
            }
        return {}
    return {"field": "environment.path", "expected": expected_path, "observed": []}

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

from adaptive_service.collector.probe import (
    _needs_preferred_recovery,
    collect_inventory,
    collect_node_inventory,
    discover_ssh_nodes,
    node_channel,
)


SNAPSHOT = os.environ.get("ADAPTIVE_ROUTE_RECOVERY_SNAPSHOT", "")
ALIAS = os.environ.get("ADAPTIVE_ROUTE_RECOVERY_ALIAS", "")
pytestmark = pytest.mark.skipif(not SNAPSHOT or not ALIAS, reason="需要真实 FRP 在线设备快照及明确的 SSH 别名")


def test_online_frp_device_checks_and_restores_its_tailscale_route():
    previous = json.loads(Path(SNAPSHOT).read_text(encoding="utf-8"))
    observed = next(node for node in previous["nodes"] if node["alias"] == ALIAS)
    assert observed["reachable"] and not observed.get("stale")
    assert observed["connection"]["channel"] == "frp"
    config = Path(os.environ.get("ADAPTIVE_SSH_CONFIG", "~/.ssh/config")).expanduser()
    configured = {node.alias: node for node in discover_ssh_nodes(config)}
    primary = configured[ALIAS]
    fallback = configured[observed["connection"]["alias"]]
    assert node_channel(primary) == "tailscale"
    assert node_channel(fallback) == "frp"
    assert _needs_preferred_recovery(primary, observed)
    assert not _needs_preferred_recovery(fallback, observed)
    calls = {}

    def profile(frame, event, _arg):
        if event == "call" and frame.f_code is collect_node_inventory.__code__:
            calls[frame.f_locals["node"].alias] = frame.f_locals["recover"]

    async def scenario():
        # 记录真实函数收到的恢复标志，不替换采集或 SSH 实现。
        previous_profile = sys.getprofile()
        sys.setprofile(profile)
        try:
            return await collect_inventory(
                [primary, fallback], previous=previous, ssh_config=str(config),
                known_aliases={observed["mac"]: ALIAS},
                known_macs={alias: observed["mac"] for alias in (primary.alias, fallback.alias)},
            )
        finally:
            sys.setprofile(previous_profile)

    document = asyncio.run(scenario())
    assert calls == {primary.alias: True, fallback.alias: False}
    assert len(document["nodes"]) == 1
    restored = document["nodes"][0]
    assert restored["alias"] == ALIAS
    assert restored["reachable"] and not restored["stale"], restored["errors"]
    assert restored["channel"] == "tailscale", restored["candidates"]
    assert restored["connection"]["alias"] == primary.alias

import asyncio
import getpass
import socket

from adaptive_core.models import NodeConfig
from adaptive_service.collector.probe import collect_inventory, is_ignored_alias


_HELPERS = ("mac", "zdw-macbook", "aliyun-cd", "derp-cd", "zdw-derp-server", "zwt-derp-server")


def test_helper_aliases_are_ignored_with_their_frp_variants():
    for alias in _HELPERS:
        assert is_ignored_alias(alias), alias
        assert is_ignored_alias(f"{alias}-frp"), alias
    assert is_ignored_alias("aliyun-kr")
    assert not is_ignored_alias("lab-6003-3090-tower2")
    assert not is_ignored_alias("lab-6003-3090-tower2-frp")
    assert not is_ignored_alias("lab-6011-4090-tower7")


def test_collection_skips_ignored_aliases():
    host = socket.gethostname()
    nodes = [NodeConfig(alias=alias, address="127.0.0.1", user=getpass.getuser()) for alias in _HELPERS]
    nodes.append(NodeConfig(alias=host, address="127.0.0.1", user=getpass.getuser()))
    document = asyncio.run(collect_inventory(nodes, timeout_s=20))
    aliases = {node["alias"] for node in document["nodes"]}
    assert aliases == {host}, aliases

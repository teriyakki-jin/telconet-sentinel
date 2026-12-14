"""Render the optional Neutron variant of the local Containerlab topology."""

import argparse
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import yaml

from .yaml_loader import load_yaml

_BRIDGE = "br-telconet"
_CUSTOMER_A = {"access1:eth3", "client-a:eth1"}


def _bridge_link(node: str, interface: str, bridge_port: str) -> dict[str, Any]:
    return {
        "type": "veth",
        "endpoints": [
            {"node": node, "interface": interface},
            {"node": _BRIDGE, "interface": bridge_port},
        ],
        "mtu": 1500,
    }


def build_neutron_topology(baseline_path: Path) -> dict[str, Any]:
    definition = load_yaml(baseline_path)
    if not isinstance(definition, dict) or definition.get("name") != "telconet-sentinel":
        raise ValueError("expected the TelcoNet Sentinel baseline lab")
    topology = definition.get("topology")
    if not isinstance(topology, dict):
        raise ValueError("baseline topology is missing")
    nodes = topology.get("nodes")
    links = topology.get("links")
    if not isinstance(nodes, dict) or not isinstance(links, list):
        raise ValueError("baseline topology requires nodes and links")
    if _BRIDGE in nodes:
        raise ValueError(f"baseline already contains {_BRIDGE}")
    if not {"access1", "client-a"} <= nodes.keys():
        raise ValueError("Customer A requires access1 and client-a")

    customer_links: list[int] = []
    for index, link in enumerate(links):
        endpoints = link.get("endpoints") if isinstance(link, dict) else None
        if (
            not isinstance(endpoints, list)
            or len(endpoints) != 2
            or not all(isinstance(endpoint, str) for endpoint in endpoints)
        ):
            raise ValueError("expected brief point-to-point links in the baseline")
        if _CUSTOMER_A.intersection(endpoints):
            if set(endpoints) != _CUSTOMER_A or set(link) != {"endpoints"}:
                raise ValueError("unexpected Customer A endpoint or link attributes")
            customer_links.append(index)
    if len(customer_links) != 1:
        raise ValueError("expected exactly one Customer A attachment link")

    index = customer_links[0]
    nodes[_BRIDGE] = {"kind": "ovs-bridge"}
    links[index : index + 1] = [
        _bridge_link("access1", "eth3", "ts-ac1"),
        _bridge_link("client-a", "eth1", "ts-cli1"),
    ]
    return definition


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, default=Path("lab/telconet.clab.yml"))
    args = parser.parse_args(argv)
    try:
        definition = build_neutron_topology(args.baseline)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        parser.error(str(exc))
    print(yaml.safe_dump(definition, sort_keys=False), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

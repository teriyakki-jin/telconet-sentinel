from pathlib import Path

import pytest
import yaml

from telconet_sentinel.neutron_lab import build_neutron_topology, main

ROOT = Path(__file__).parents[2]
BASELINE = ROOT / "lab" / "telconet.clab.yml"
CUSTOMER_LINK = {"endpoints": ["client-a:eth1", "access1:eth3"]}


def test_neutron_variant_changes_only_the_customer_a_attachment() -> None:
    original = BASELINE.read_bytes()
    expected = yaml.safe_load(original)
    topology = expected["topology"]
    topology["nodes"]["br-telconet"] = {"kind": "ovs-bridge"}
    index = topology["links"].index(CUSTOMER_LINK)
    topology["links"][index : index + 1] = [
        {
            "type": "veth",
            "endpoints": [
                {"node": "access1", "interface": "eth3"},
                {"node": "br-telconet", "interface": "ts-ac1"},
            ],
            "mtu": 1500,
        },
        {
            "type": "veth",
            "endpoints": [
                {"node": "client-a", "interface": "eth1"},
                {"node": "br-telconet", "interface": "ts-cli1"},
            ],
            "mtu": 1500,
        },
    ]

    assert build_neutron_topology(BASELINE) == expected
    assert BASELINE.read_bytes() == original


@pytest.mark.parametrize("change", ["missing", "contested", "already-patched", "attributes"])
def test_neutron_variant_rejects_conflicting_baseline_wiring(tmp_path: Path, change: str) -> None:
    definition = yaml.safe_load(BASELINE.read_bytes())
    topology = definition["topology"]
    links = topology["links"]
    index = links.index(CUSTOMER_LINK)
    if change == "missing":
        del links[index]
    elif change == "contested":
        links.append({"endpoints": ["access1:eth3", "client-b:eth4"]})
    elif change == "already-patched":
        topology["nodes"]["br-telconet"] = {"kind": "ovs-bridge"}
    else:
        links[index]["mtu"] = 1400
    baseline = tmp_path / BASELINE.name
    baseline.write_text(yaml.safe_dump(definition), encoding="utf-8")

    with pytest.raises(ValueError, match="Customer A|br-telconet"):
        build_neutron_topology(baseline)


def test_cli_emits_topology_yaml_and_keeps_diagnostics_off_stdout(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    assert main(["--baseline", str(BASELINE)]) == 0
    rendered = capsys.readouterr()
    assert yaml.safe_load(rendered.out) == build_neutron_topology(BASELINE)
    assert not rendered.err

    with pytest.raises(SystemExit, match="2"):
        main(["--baseline", str(tmp_path / "missing.yml")])
    failure = capsys.readouterr()
    assert not failure.out
    assert "missing.yml" in failure.err

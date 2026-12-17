import json
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest

from telconet_sentinel import neutron_isolation
from telconet_sentinel.neutron_failover import ExperimentError
from telconet_sentinel.neutron_isolation import (
    IsolationLab,
    Observation,
    _control_ping,
    diagnose,
    run_matrix,
)

HEALTHY = Observation(
    port_admin_up=True, port_status="ACTIVE", eth1_up=True, eth3_up=True, cost=30,
    guest_route=True, gateway_ok=True, service_ok=True, control_ok=True,
)
SAMPLES = {
    "healthy": HEALTHY,
    "transit": replace(HEALTHY, eth1_up=False, cost=140),
    "access": replace(
        HEALTHY, eth3_up=False, gateway_ok=False, service_ok=False, control_ok=False,
    ),
    "port": replace(HEALTHY, port_admin_up=False, gateway_ok=False, service_ok=False),
    "route": replace(HEALTHY, guest_route=False, service_ok=False),
}


def test_classification_uses_observations_including_an_independent_client() -> None:
    for expected, observation in SAMPLES.items():
        assert diagnose(observation) == expected
    assert diagnose(replace(SAMPLES["port"], port_status="DOWN")) == "port"
    assert diagnose(replace(SAMPLES["access"], control_ok=True)) == "inconclusive"
    assert diagnose(replace(HEALTHY, port_status="DOWN")) == "inconclusive"
    assert diagnose(replace(HEALTHY, service_ok=False)) == "inconclusive"
    assert diagnose(replace(SAMPLES["transit"], eth3_up=False)) == "inconclusive"


class SimulatedLab:
    def __init__(self) -> None:
        self.state = "healthy"
        self.changes: list[tuple[str, bool]] = []
        self.fail_during = ""
        self.fail_restore = False

    def preflight(self, evidence: Path) -> None:
        assert evidence.is_dir()

    def guard(self, fault: str) -> None:
        assert self.state == "healthy"

    def change(self, fault: str, enabled: bool) -> None:
        self.changes.append((fault, enabled))
        if not enabled and self.fail_restore:
            raise ExperimentError("injected restoration error")
        self.state = fault if enabled else "healthy"
        if enabled and self.fail_during == fault:
            raise KeyboardInterrupt

    def observe(self, path: Path, *, omit_route: bool) -> Observation:
        assert path.is_dir()
        return SAMPLES["route" if omit_route else self.state]


def test_matrix_samples_all_faults_and_verifies_each_restoration(tmp_path: Path) -> None:
    lab = SimulatedLab()
    run_matrix(lab, tmp_path, timeout=0)
    summary = json.loads((tmp_path / "summary.json").read_text())
    assert summary["status"] == "passed"
    assert [obs["diagnosis"] for obs in summary["observations"]] == [
        "healthy", "transit", "healthy", "access", "healthy", "port", "healthy", "route", "healthy",
    ]
    assert lab.changes == [
        (fault, enabled) for fault in ("transit", "access", "port") for enabled in (True, False)
    ]
    assert (tmp_path / "grafana-dashboard.json").is_file()


@pytest.mark.parametrize("fault", ["transit", "access", "port"])
def test_interrupted_mutation_restores_and_saves_failed_run(tmp_path: Path, fault: str) -> None:
    lab = SimulatedLab()
    lab.fail_during = fault
    with pytest.raises(KeyboardInterrupt):
        run_matrix(lab, tmp_path, timeout=0)
    assert lab.state == "healthy"
    assert lab.changes[-1] == (fault, False)
    summary = json.loads((tmp_path / "summary.json").read_text())
    assert summary["status"] == "failed"
    assert summary["observations"][-1]["phase"] == f"restored-{fault}"
    assert not (tmp_path / "grafana-dashboard.json").exists()


def test_inconsistent_baseline_never_triggers_a_fault(tmp_path: Path) -> None:
    lab = SimulatedLab()
    lab.state = "access"
    with pytest.raises(ExperimentError, match="baseline"):
        run_matrix(lab, tmp_path, timeout=0)
    assert not lab.changes


def test_failed_rollback_stops_all_remaining_scenarios(tmp_path: Path) -> None:
    lab = SimulatedLab()
    lab.fail_restore = True
    with pytest.raises(ExperimentError, match="restore"):
        run_matrix(lab, tmp_path, timeout=0)
    assert lab.changes == [("transit", True)] + [("transit", False)] * 3
    assert not (tmp_path / "grafana-dashboard.json").exists()


def test_preexisting_port_fault_is_not_reenabled(tmp_path: Path) -> None:
    class ReboundPort(SimulatedLab):
        def guard(self, fault: str) -> None:
            if fault == "port":
                raise ExperimentError("port binding changed")

    lab = ReboundPort()
    with pytest.raises(ExperimentError, match="binding changed"):
        run_matrix(lab, tmp_path, timeout=0)
    assert all(fault != "port" for fault, enabled in lab.changes)


def test_control_ping_requires_complete_statistics() -> None:
    assert _control_ping("2 packets transmitted, 1 packets received, 50% packet loss")
    assert not _control_ping("2 packets transmitted, 0 packets received, 100% packet loss")
    with pytest.raises(ExperimentError):
        _control_ping("ping: command not found")


@pytest.mark.parametrize("fault", ["transit", "access"])
def test_link_guard_does_not_touch_an_existing_outage(
    monkeypatch: pytest.MonkeyPatch, fault: str,
) -> None:
    lab = IsolationLab(False)
    docker = Mock(return_value='[{"flags": ["BROADCAST"]}]')
    monkeypatch.setattr(lab, "_docker", docker)
    with pytest.raises(ExperimentError, match="already down"):
        lab.guard(fault)
    assert docker.call_count == 1
    assert "set" not in docker.call_args.args


def test_rollback_does_not_reenable_a_reassigned_port(monkeypatch: pytest.MonkeyPatch) -> None:
    lab = IsolationLab(False)
    lab.port = "6a77e04c-a764-47c8-8671-edc94dc76531"
    info = {
        "id": lab.port, "device_id": lab.server, "name": "telconet-diag-a",
        "fixed_ips": [{"ip_address": "10.10.1.21"}], "admin_state_up": True,
    }
    command = Mock()
    monkeypatch.setattr(lab, "_show", Mock(return_value=info))
    monkeypatch.setattr(neutron_isolation, "_command", command)
    lab.guard("port")
    lab.change("port", True)
    command.assert_called_once_with("openstack", "port", "set", "--disable", "--", lab.port)
    info["device_id"] = "another-server"
    with pytest.raises(ExperimentError, match="binding"):
        lab.change("port", False)
    assert command.call_count == 1


def test_observation_requires_both_guest_and_control_results(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    lab = IsolationLab(False)
    lab.client = "client-a"
    monkeypatch.setattr(lab, "_port_state", lambda: {"admin_state_up": True, "status": "ACTIVE"})
    raw = json.dumps({"10.20.0.0/24": [{
        "protocol": "ospf", "selected": True, "installed": True, "metric": 30,
        "nexthops": [
            {"active": True, "fib": True, "interfaceName": "eth1", "ip": "10.0.1.1"},
        ],
    }]})
    monkeypatch.setattr(lab, "route", lambda: raw)
    links = json.dumps([{"ifname": key, "flags": ["UP"]} for key in ("eth1", "eth3")])
    control = "2 packets transmitted, 2 packets received, 0% packet loss"
    monkeypatch.setattr(lab, "_docker", Mock(side_effect=[links, control, links]))
    monkeypatch.setattr(
        neutron_isolation, "probe_console", Mock(side_effect=[
            "TELCONET_RESULT 12345678abcdef01 absent ok fail present",
            "TELCONET_RESULT 12345678abcdef02 absent ok fail absent",
        ]),
    )
    assert lab.observe(tmp_path, omit_route=True) == SAMPLES["route"]
    assert (tmp_path / "control.log").read_text() == control
    with pytest.raises(ExperimentError, match="did not confirm"):
        lab.observe(tmp_path, omit_route=True)

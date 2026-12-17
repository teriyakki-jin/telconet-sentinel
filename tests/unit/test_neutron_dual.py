import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from telconet_sentinel import neutron_console, neutron_dual
from telconet_sentinel.neutron_failover import ExperimentError

TOKEN = "ab1023456789abcd"
RESULT = f"TELCONET_DUAL_RESULT {TOKEN} 10 1 0 1 B B 0 0 1 200 10.10.3.23 1 1"
LOG = f'10.10.3.23 - - [date] "GET /healthz?probe={TOKEN} HTTP/1.1" 200 -\n'


def test_guest_route_and_server_peer_must_agree() -> None:
    sample = neutron_dual.parse_sample(RESULT, LOG)
    assert sample.path == "B" and sample.peer == "10.10.3.23"
    assert sample.matches(False, True, "B")
    assert not sample.matches(True, True, "A")
    for text in ("", LOG.replace(TOKEN, "0123456789abcdef"), LOG.replace(".3.", ".1.")):
        with pytest.raises(ExperimentError, match="server"):
            neutron_dual.parse_sample(RESULT, text)


def test_conflicting_or_transitional_data_cannot_pass() -> None:
    for line in (
        RESULT.replace(" B B ", " A B "),
        RESULT.replace(" B B ", " B A "),
        RESULT[:-1] + "2",
        RESULT.replace(" 200 ", " 503 "),
    ):
        assert not neutron_dual.parse_sample(line, LOG).matches(False, True, "B")
    wrong_path = neutron_dual.parse_sample(RESULT.replace(".3.", ".1."), LOG.replace(".3.", ".1."))
    assert not wrong_path.matches(False, True, "B")
    with pytest.raises(ExperimentError):
        neutron_dual.parse_sample("unrelated console line", "")


def test_control_requires_explicit_loss_on_both_paths() -> None:
    outage = f"TELCONET_DUAL_RESULT {TOKEN} 13 1 0 0 B B 1 28 0 000  0 1"
    sample = neutron_dual.parse_sample(outage, "")
    assert sample.matches(False, False, None)
    assert not sample.matches(False, True, "B")
    assert not sample.http_ok
    assert not neutron_dual.parse_sample(outage, LOG).matches(False, False, None)
    with pytest.raises(ExperimentError, match="inconsistent"):
        neutron_dual.parse_sample(outage.replace(" 000  0 ", " 000  1 "), "")


def test_port_guard_checks_real_binding_and_original_state(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    lab = neutron_dual.DualLab(False)
    lab.evidence = tmp_path
    lab.mutations = 0
    lab.ports = {"B": "pinned-id"}
    record = {
        "name": "telconet-dual-b", "id": "pinned-id", "fixed_ips": [{"ip_address": "10.10.3.23"}],
        "binding_host_id": "compute", "device_id": lab.server, "status": "ACTIVE",
        "admin_state_up": True,
    }
    monkeypatch.setattr(neutron_dual.socket, "gethostname", lambda: "compute")
    monkeypatch.setattr(lab, "_show", Mock(return_value=record))
    command = Mock()
    monkeypatch.setattr(neutron_dual, "_command", command)
    lab.guard("B")
    record["admin_state_up"] = False
    with pytest.raises(ExperimentError, match="healthy"):
        lab.guard("B")
    record["device_id"] = "reassigned"
    with pytest.raises(ExperimentError, match="binding"):
        lab.change("B", False)
    command.assert_not_called()
    record["device_id"] = lab.server
    record["admin_state_up"] = True
    lab.change("B", False)
    command.assert_called_once_with("openstack", "port", "set", "--enable", "--", "pinned-id")
    assert json.loads((tmp_path / "change-01-B.json").read_text())["admin_state_up"]


def test_serial_driver_requests_only_dual_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(neutron_console.secrets, "token_hex", lambda count: TOKEN)
    monkeypatch.setattr(neutron_console, "_wait_for_raw_input", Mock())
    monkeypatch.setattr(neutron_console.select, "select", lambda *args: ([7], [], []))
    tty = Mock()
    tty.read.side_effect = [
        b"Escape character is ^]\n",
        (RESULT.replace(TOKEN, "0123456789abcdef") + "\n").encode(),
        (RESULT + "\n").encode(),
    ]
    tty.write.side_effect = lambda fd, data: len(data)
    monkeypatch.setattr(neutron_console, "os", tty)
    assert neutron_console._exchange(7, False, dual=True) == RESULT
    tty.write.assert_called_once_with(7, f"TELCONET_DUAL {TOKEN}\n".encode())


class FakeLab:
    def __init__(self) -> None:
        self.down: set[str] = set()
        self.history: list[tuple[str, bool]] = []
        self.interrupt = False
        self.fail_guard = False
        self.bad_source = False
        self.sequence = 0
        self.switches = 0
        self.path = "A"

    def preflight(self, evidence: Path) -> None:
        assert evidence.is_dir()

    def guard(self, target: str) -> None:
        if self.fail_guard:
            raise ExperimentError("binding mismatch")
        assert target not in self.down

    def change(self, target: str, down: bool) -> None:
        self.history.append((target, down))
        if down:
            self.down.add(target)
            if self.interrupt and len(self.down) == 2:
                raise KeyboardInterrupt
        else:
            self.down.remove(target)

    def control(self, path: Path) -> bool:
        return "access1" not in self.down

    def dual_sample(self, path: Path) -> neutron_dual.Sample:
        assert path.is_dir()
        self.sequence += 1
        a = not self.down.intersection(("A", "access1"))
        b = "B" not in self.down
        new_path = "A" if a else "B" if b else self.path
        if self.path != new_path:
            self.switches += 1
            self.path = new_path
        source = "10.10.1.23" if self.path == "A" else "10.10.3.23"
        if self.bad_source and not a:
            source = "10.10.1.23"
        reply = f"0 0 1 200 {source} 1" if a or b else "1 28 0 000  0"
        record = (
            f"TELCONET_DUAL_RESULT {TOKEN} {self.sequence} {self.switches} "
            f"{int(a)} {int(b)} {self.path} {self.path} {reply} {self.switches}"
        )
        log = LOG.replace("10.10.3.23", source) if a or b else ""
        return neutron_dual.parse_sample(record, log)


def test_dual_experiment_measures_failback_and_negative_control(tmp_path: Path) -> None:
    lab = FakeLab()
    neutron_dual.run_experiment(lab, tmp_path, timeout=0)
    summary = json.loads((tmp_path / "summary.json").read_text())
    assert summary["status"] == "passed"
    assert [r["peer"] for r in summary["observations"]] == [
        "10.10.1.23", "10.10.1.23", "10.10.1.23", "10.10.3.23", None,
        "10.10.3.23", "10.10.1.23", "10.10.3.23", "10.10.1.23",
    ]
    assert lab.down == set()
    dashboard = json.loads((tmp_path / "grafana-dashboard.json").read_text())
    assert dashboard["uid"] == "telconet-neutron-dual"
    assert "10.10.3.23" in json.dumps(dashboard)


@pytest.mark.parametrize("failure", ["interrupt", "fail_guard", "bad_source"])
def test_failure_restores_only_armed_targets(tmp_path: Path, failure: str) -> None:
    lab = FakeLab()
    setattr(lab, failure, True)
    with pytest.raises(KeyboardInterrupt if failure == "interrupt" else ExperimentError):
        neutron_dual.run_experiment(lab, tmp_path, timeout=0)
    assert lab.down == set()
    if failure == "interrupt":
        assert lab.history[-2:] == [("B", False), ("A", False)]
    if failure == "fail_guard":
        assert not lab.history
    assert json.loads((tmp_path / "summary.json").read_text())["status"] == "failed"
    assert not (tmp_path / "grafana-dashboard.json").exists()

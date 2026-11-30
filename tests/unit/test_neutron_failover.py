import json
import signal
from datetime import datetime
from pathlib import Path

import pytest

from telconet_sentinel import neutron_failover


class SimulatedLab:
    def __init__(self) -> None:
        self.changes: list[str] = []
        self.read_count = 0
        self.stale_backup_reply = False
        self.down_error = False
        self.recovery_error = False
        self.bad_backup_hop = False
        self.bad_series = False
        self.ready = True

    def preflight(self, evidence: Path) -> None:
        if not self.ready:
            raise neutron_failover.ExperimentError("the test port is unbound")

    def change_link(self, state: str) -> None:
        self.changes.append(state)
        if state == "down" and self.down_error:
            raise neutron_failover.ExperimentError("link command failed")
        if state == "up" and self.recovery_error:
            raise neutron_failover.ExperimentError("restore command failed")

    def link_is_up(self) -> bool:
        return not self.changes or self.changes[-1] == "up" and not self.recovery_error

    def route(self) -> str:
        backup = not self.link_is_up()
        use_backup = backup and not self.bad_backup_hop
        return json.dumps({"10.20.0.0/24": [{
            "protocol": "ospf", "selected": True, "installed": True,
            "metric": 140 if backup else 30,
            "nexthops": [{"active": True, "fib": True,
                          "interfaceName": "eth2" if use_backup else "eth1",
                          "ip": "10.0.1.3" if use_backup else "10.0.1.1"}],
        }]})

    def console(self) -> str:
        if self.link_is_up() or not self.stale_backup_reply:
            self.read_count += 1
        return (
            "unrelated cloud-init output must not be saved\n"
            f"TELCONET_NOVA_ICMP 2026-11-30T00:00:{self.read_count:02}Z "
            f"64 bytes from 10.20.0.10: icmp_seq={self.read_count} ttl=61 time=1 ms\n"
        )

    def metric(self) -> int:
        return 30 if self.link_is_up() else 140

    def series(self, start: float, end: float) -> tuple[str, list[int]]:
        assert end >= start
        costs = [30, 30] if self.bad_series else [30, 30, 140, 30]
        return json.dumps({"raw": costs}), costs


def test_neutron_failover_preserves_evidence_for_three_fresh_replies(tmp_path: Path) -> None:
    lab = SimulatedLab()
    neutron_failover.run_failover(lab, tmp_path, timeout=0)

    assert lab.changes == ["down", "up"]
    summary = json.loads((tmp_path / "summary.json").read_text())
    assert summary["status"] == "passed"
    assert summary["link_restored"] is True
    assert [phase["metric"] for phase in summary["phases"]] == [30, 140, 30]
    assert [phase["reply_sequence"] for phase in summary["phases"]] == [2, 4, 6]
    for phase in summary["phases"]:
        assert phase["console_watermark_at"] < phase["reply_at"]
        route_observed_at = datetime.fromisoformat(phase["route_observed_at"])
        reply_observed_at = datetime.fromisoformat(phase["reply_observed_at"])
        assert route_observed_at <= reply_observed_at
    for phase in ("primary", "backup", "restored"):
        assert (tmp_path / f"route-{phase}.json").is_file()
        raw = (tmp_path / f"ping-{phase}.log").read_text()
        assert raw.startswith("TELCONET_NOVA_ICMP ")
        assert "unrelated" not in raw
    assert (tmp_path / "prometheus-access1-route-metric.json").is_file()


@pytest.mark.parametrize(
    ("failure", "message"),
    [
        ("stale_backup_reply", "backup.*fresh Nova ICMP"),
        ("down_error", "link command failed"),
        ("bad_backup_hop", "backup.*next hop"),
        ("bad_series", "Prometheus.*30.*140.*30"),
    ],
)
def test_neutron_failover_restores_on_failure(
    tmp_path: Path, failure: str, message: str,
) -> None:
    lab = SimulatedLab()
    setattr(lab, failure, True)

    with pytest.raises(neutron_failover.ExperimentError, match=message):
        neutron_failover.run_failover(lab, tmp_path, timeout=0)

    assert lab.changes == ["down", "up"]
    summary = json.loads((tmp_path / "summary.json").read_text())
    assert summary["status"] == "failed"
    assert summary["link_restored"] is True


def test_neutron_failover_does_not_change_link_when_preflight_fails(tmp_path: Path) -> None:
    lab = SimulatedLab()
    lab.ready = False
    with pytest.raises(neutron_failover.ExperimentError, match="unbound"):
        neutron_failover.run_failover(lab, tmp_path, timeout=0)
    assert not lab.changes


def test_neutron_failover_reports_exhausted_restoration_attempts(tmp_path: Path) -> None:
    lab = SimulatedLab()
    lab.recovery_error = True
    with pytest.raises(neutron_failover.ExperimentError, match="restore"):
        neutron_failover.run_failover(lab, tmp_path, timeout=0)
    assert lab.changes[0] == "down"
    assert lab.changes[1:] == ["up", "up", "up"]
    assert json.loads((tmp_path / "summary.json").read_text())["link_restored"] is False


def test_interrupt_during_restoration_does_not_leave_link_down(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    lab = SimulatedLab()
    original = lab.change_link

    def interrupted_change(state: str) -> None:
        if state == "up":
            signal.raise_signal(signal.SIGINT)
        original(state)

    monkeypatch.setattr(lab, "change_link", interrupted_change)
    with pytest.raises(KeyboardInterrupt):
        neutron_failover.run_failover(lab, tmp_path, timeout=0)

    assert lab.link_is_up()
    summary = json.loads((tmp_path / "summary.json").read_text())
    assert summary["link_restored"] is True
    assert summary["status"] == "failed"

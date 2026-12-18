import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from telconet_sentinel import neutron_console, neutron_service
from telconet_sentinel.neutron_failover import ExperimentError

TAG = "TELCONET_HTTP_RESULT aabbccddeeff0011 "
OK = "0 0 1 200 0.001200 0.012300 1"
FAULTS = {
    "transit": OK,
    "access": "1 28 0 000 0.000000 2.000000 0",
    "listener": "0 7 0 000 0.000000 0.002000 0",
    "application": "0 0 1 503 0.001000 0.004000 0",
}


def test_tcp_connection_and_http_readiness_are_distinct() -> None:
    sample = neutron_service.parse_reply(TAG + FAULTS["application"])
    assert sample.icmp_ok and sample.tcp_ok and not sample.http_ok
    assert sample.http_status == 503
    assert sample.connect_ms == 1
    assert not neutron_service.parse_reply(TAG + OK[:-1] + "0").http_ok
    assert neutron_service.parse_reply(TAG + OK).http_ok
    assert not neutron_service.parse_reply(TAG + FAULTS["listener"]).tcp_ok
    assert not neutron_service.parse_reply(TAG + FAULTS["access"]).icmp_ok


@pytest.mark.parametrize(
    "raw",
    [
        "0 0 0 200 0.001 0.002 1",
        "2 0 1 200 0.001 0.002 1",
        "0 127 0 000 0.000 0.000 0",
        "0 0 1 200 0.004 0.002 1",
        "missing",
    ],
)
def test_malformed_observations_never_count_as_an_outage(raw: str) -> None:
    with pytest.raises(ExperimentError):
        neutron_service.parse_reply(TAG + raw)


class FakeLab:
    def __init__(self) -> None:
        self.active = ""
        self.changes: list[tuple[str, bool]] = []
        self.invalid = ""
        self.interrupt = ""

    def preflight(self, evidence: Path) -> None:
        assert evidence.is_dir()

    def guard_links(self) -> None:
        assert not self.active

    def change(self, fault: str, enabled: bool) -> None:
        self.changes.append((fault, enabled))
        self.active = fault if enabled else ""
        if enabled and fault == self.interrupt:
            raise KeyboardInterrupt

    def observe(self, directory: Path) -> tuple[int, str]:
        cost = 140 if self.active == "transit" else 30
        if self.invalid and self.active == self.invalid:
            return cost, TAG + OK
        return cost, TAG + FAULTS.get(self.active, OK)


def test_all_faults_must_recover_before_the_next_injection(tmp_path: Path) -> None:
    lab = FakeLab()
    neutron_service.run_experiment(lab, tmp_path, timeout=0)
    assert lab.changes == [(f, v) for f in FAULTS for v in (True, False)]
    report = json.loads((tmp_path / "summary.json").read_text())
    assert report["status"] == "passed"
    assert len(report["observations"]) == 9
    dashboard = json.loads((tmp_path / "grafana-dashboard.json").read_text())
    assert dashboard["uid"] == "telconet-neutron-service"
    content = dashboard["panels"][0]["options"]["content"]
    assert "| HTTP 503 | 30 | 성공 | 성공 | 503 | 실패 |" in content
    assert "| TCP 포트 종료 | 30 | 성공 | 실패 | — | 실패 |" in content
    assert "telconet-ready" in dashboard["panels"][1]["options"]["content"]
    for row in report["observations"][2::2]:
        assert row["http_ok"] and row["tcp_ok"] and row["icmp_ok"]
        assert row["restore_observed_ms"] >= 0


def test_false_positive_outage_stops_after_restore(tmp_path: Path) -> None:
    lab = FakeLab()
    lab.invalid = "access"
    with pytest.raises(ExperimentError, match="access"):
        neutron_service.run_experiment(lab, tmp_path, timeout=0)
    assert lab.changes[-1] == ("access", False)
    assert json.loads((tmp_path / "summary.json").read_text())["status"] == "failed"
    assert not (tmp_path / "grafana-dashboard.json").exists()


def test_interruption_during_injection_restores_service(tmp_path: Path) -> None:
    lab = FakeLab()
    lab.interrupt = "application"
    with pytest.raises(KeyboardInterrupt):
        neutron_service.run_experiment(lab, tmp_path, timeout=0)
    assert lab.changes[-1] == ("application", False)
    assert not lab.active


def test_recovery_retains_first_confirmations_for_each_layer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lab = FakeLab()
    monkeypatch.setattr(neutron_service, "monotonic", Mock(side_effect=[1.2, 1.6, 2.3]))
    monkeypatch.setattr("telconet_sentinel.neutron_failover.sleep", lambda _: None)
    lab.observe = Mock(
        side_effect=[
            (30, TAG + FAULTS["listener"]),
            (30, TAG + FAULTS["application"]),
            (30, TAG + OK),
        ]
    )
    row = neutron_service._measure(lab, tmp_path, "restored-access", 5, 1.0)
    assert row["first_success_ms"] == {"icmp": 200, "tcp": 600, "http": 1300}


def test_temporary_rollback_error_is_retried(tmp_path: Path) -> None:
    class FlakyLink(FakeLab):
        def change(self, fault: str, enabled: bool) -> None:
            if not enabled and self.changes == [("transit", True)]:
                self.changes.append(("transit", False))
                raise ExperimentError("temporary Docker error")
            super().change(fault, enabled)

    lab = FlakyLink()
    neutron_service.run_experiment(lab, tmp_path, timeout=0)
    assert not lab.active


def test_serial_probe_rejects_old_measurements(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(neutron_console.secrets, "token_hex", lambda size: "aabbccddeeff0011")
    monkeypatch.setattr(neutron_console, "_wait_for_raw_input", Mock())
    monkeypatch.setattr(neutron_console.select, "select", lambda *args: ([7], [], []))
    tty = Mock()
    tty.read.side_effect = [
        b"Escape character is ^]\n",
        b"TELCONET_HTTP_RESULT aabbccddeeff0022 1 28 0 000 0.000 2.000 0\n",
        (TAG + OK + "\r\n").encode(),
    ]
    tty.write.side_effect = lambda fd, data: len(data)
    monkeypatch.setattr(neutron_console, "os", tty)
    assert neutron_console._exchange(7, False, service=True) == TAG + OK
    tty.write.assert_called_once_with(7, b"TELCONET_HTTP aabbccddeeff0011\n")

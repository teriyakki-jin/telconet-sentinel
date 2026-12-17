"""Validate active/standby access to the service over two Neutron provider networks."""

import argparse
import json
import re
import socket
import subprocess
import sys
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import UUID

from .neutron_console import probe_console
from .neutron_dashboard import dual_dashboard
from .neutron_failover import (
    PREFIX,
    ExperimentError,
    _command,
    _defer_interrupts,
    _route_matches,
    _wait,
    _write_json,
    local_experiment,
)
from .neutron_service import ServiceLab, parse_reply

SOURCES = {"A": "10.10.1.23", "B": "10.10.3.23"}
REPLY = re.compile(
    r"TELCONET_DUAL_RESULT ([0-9a-f]{16}) (\d+) (\d+) ([01]) ([01]) ([AB]) ([AB]) "
    r"([01]) (0|7|28) ([01]) (\d{3}) ([0-9.:]*) ([01]) (\d+)"
)


@dataclass(frozen=True)
class Sample:
    nonce: str
    sequence: int
    switches: int
    gateway_a: bool
    gateway_b: bool
    selected: str
    path: str
    icmp_ok: bool
    tcp_ok: bool
    status: int | None
    source: str | None
    peer: str | None
    http_ok: bool
    stable: bool

    def matches(self, a: bool, b: bool, expected: str | None) -> bool:
        if not self.stable or (self.gateway_a, self.gateway_b) != (a, b):
            return False
        if expected is None:
            return not (self.icmp_ok or self.tcp_ok or self.status or self.peer)
        return (
            self.selected == self.path == expected
            and self.source == self.peer == SOURCES[expected]
            and self.icmp_ok and self.tcp_ok and self.http_ok
        )


def parse_sample(line: str, server_log: str) -> Sample:
    match = REPLY.fullmatch(line)
    if not match:
        raise ExperimentError("invalid dual-NIC guest response")
    nonce, seq, changes, a, b, selected, path, ping, rc, tcp, code, source, body, end = (
        match.groups()
    )
    if (
        (tcp == "0" and (rc == "0" or code != "000" or body != "0"))
        or (rc == "0" and code == "000")
        or (tcp == "1" and rc == "7")
    ):
        raise ExperimentError("inconsistent dual-NIC TCP and HTTP evidence")
    peers = re.findall(
        rf'^([0-9.]+) - - \[.*?\] "GET /healthz\?probe={nonce} HTTP/1\.[01]" 200 ',
        server_log, re.MULTILINE,
    )
    if code == "200" and peers != [source]:
        raise ExperimentError("server did not confirm the VM source and request ID")
    return Sample(
        nonce=nonce, sequence=int(seq), switches=int(changes),
        gateway_a=a == "1", gateway_b=b == "1", selected=selected, path=path,
        icmp_ok=ping == "0", tcp_ok=tcp == "1", status=int(code) or None,
        source=source or None, peer=peers[0] if peers else None,
        http_ok=rc == "0" and code == "200" and body == "1",
        stable=changes == end,
    )


class DualLab(ServiceLab):
    probe_ip = SOURCES["A"]
    server_name = "telconet-nova-dual"
    port_name = "telconet-dual-a"

    def preflight(self, evidence: Path) -> None:
        super().preflight(evidence)
        self.evidence = evidence
        self.mutations = 0
        self.access2 = self.lab_container("clab-telconet-sentinel-access2")
        mapping = self._ovs("get", "Open_vSwitch", ".", "external_ids:ovn-bridge-mappings")
        if (
            "telconet-b:br-telconet-b" not in mapping.strip().strip('"').split(",")
            or self._ovs("port-to-br", "ts-ac2").strip() != "br-telconet-b"
        ):
            raise ExperimentError("secondary provider bridge is missing")
        secondary = self._show("port", "telconet-dual-b", "id", "network_id")
        network = self._show(
            "network", str(UUID(secondary["network_id"])), "name", "provider:network_type",
            "provider:physical_network",
        )
        if (
            network["name"] != "telconet-access-b"
            or network["provider:network_type"] != "flat"
            or network["provider:physical_network"] != "telconet-b"
        ):
            raise ExperimentError("unexpected secondary provider network")
        _write_json(evidence / "network-b.json", network)
        self.ports = {"A": self.port, "B": str(UUID(secondary["id"]))}
        for side in self.ports:
            self.guard(side)
        self.single = ServiceLab(bool(self.sudo))
        control = evidence / "single"
        control.mkdir()
        self.single.preflight(control)

    def _port(self, side: str) -> dict[str, Any]:
        record = self._show(
            "port", self.ports[side], "id", "name", "device_id", "fixed_ips",
            "binding_host_id", "status", "admin_state_up",
        )
        if (
            record["id"] != self.ports[side]
            or record["device_id"] != self.server
            or record["binding_host_id"] != socket.gethostname()
            or record["name"] != f"telconet-dual-{side.lower()}"
            or [ip["ip_address"] for ip in record["fixed_ips"]] != [SOURCES[side]]
            or not isinstance(record["admin_state_up"], bool)
        ):
            raise ExperimentError(f"unexpected binding for port {side}")
        return record

    def guard(self, target: str) -> None:
        if target == "access1":
            self.guard_links()
            return
        port = self._port(target)
        if not port["admin_state_up"] or port["status"] != "ACTIVE":
            raise ExperimentError(f"port {target} was not healthy before injection")

    def change(self, target: str, down: bool) -> None:
        if target == "access1":
            super().change("access", down)
            links = self._docker("exec", self.container, "ip", "-j", "link", "show", "eth3")
            record, = json.loads(links)
            if ("UP" in record["flags"]) == down:
                raise ExperimentError("access1:eth3 did not change state")
        else:
            if not down:
                self._port(target)  # Do not re-enable a port that has been reassigned.
            action = "--disable" if down else "--enable"
            _command("openstack", "port", "set", action, "--", self.ports[target])
            record = self._port(target)
            if record["admin_state_up"] == down:
                raise ExperimentError(f"port {target} did not change administrative state")
        self.mutations += 1
        _write_json(self.evidence / f"change-{self.mutations:02}-{target}.json", record)

    def read_paths(self, path: Path) -> None:
        for node, container, cost, interface, gateway in (
            ("access1", self.container, 30, "eth1", "10.0.1.1"),
            ("access2", self.access2, 50, "eth2", "10.0.1.7"),
        ):
            route = self._docker("exec", container, "vtysh", "-c", f"show ip route {PREFIX} json")
            (path / f"{node}.json").write_text(route, encoding="utf-8")
            if not _route_matches(route, cost, interface, gateway):
                raise ExperimentError(f"unexpected service route on {node}")

    def dual_sample(self, path: Path) -> Sample:
        self.read_paths(path)
        line = probe_console(self.server, self.sudo, dual=True, timeout=90)
        (path / "guest.log").write_text(line + "\n", encoding="utf-8")
        return parse_sample(line, (self.evidence / "http-server.log").read_text(encoding="utf-8"))

    def control(self, path: Path) -> bool:
        line = probe_console(self.single.server, self.sudo, service=True, timeout=90)
        (path / "single.log").write_text(line + "\n", encoding="utf-8")
        result = parse_reply(line)
        if result.icmp_ok and result.tcp_ok and result.http_ok:
            return True
        if not result.icmp_ok and not result.tcp_ok and result.curl_exit in (7, 28):
            return False
        raise ExperimentError("inconclusive single-NIC control response")


@contextmanager
def _fault(lab: DualLab, target: str) -> Iterator[None]:
    lab.guard(target)
    try:
        with _defer_interrupts():
            lab.change(target, True)
        yield
    finally:
        with _defer_interrupts():
            for attempt in range(3):
                try:
                    lab.change(target, False)
                    break
                except (ExperimentError, OSError):
                    if attempt == 2:
                        raise


def run_experiment(lab: DualLab, evidence: Path, *, timeout: float = 75) -> None:
    rows: list[dict[str, Any]] = []
    summary: dict[str, Any] = {
        "schema_version": 1, "status": "failed", "observations": rows,
        "started_at": datetime.now(timezone.utc).isoformat(),
    }

    def measure(phase: str, a: bool, b: bool, path: str | None) -> None:
        print(f"Observing {phase}", flush=True)
        attempt = 0

        def sample() -> dict[str, Any] | None:
            nonlocal attempt
            attempt += 1
            folder = evidence / phase / f"attempt-{attempt}"
            folder.mkdir(parents=True)
            result = lab.dual_sample(folder)
            row = {
                **asdict(result), "phase": phase, "attempt": attempt,
                "observed_at": datetime.now(timezone.utc).isoformat(),
            }
            _write_json(folder / "observation.json", row)
            if not result.matches(a, b, path):
                return None
            if rows and result.sequence <= rows[-1]["sequence"]:
                return None
            row["single_ok"] = lab.control(folder)
            _write_json(folder / "observation.json", row)
            if row["single_ok"] != (phase != "access1-down"):
                return None
            return row

        rows.append(_wait(f"{phase} dual-NIC and control observations", sample, timeout))

    try:
        lab.preflight(evidence)
        measure("baseline", True, True, "A")
        with _fault(lab, "B"):
            measure("backup-down", True, False, "A")
        measure("backup-restored", True, True, "A")
        with _fault(lab, "A"):
            measure("primary-down", False, True, "B")
            with _fault(lab, "B"):
                measure("both-down", False, False, None)
            measure("backup-only", False, True, "B")
        measure("primary-restored", True, True, "A")
        with _fault(lab, "access1"):
            measure("access1-down", False, True, "B")
        measure("access1-restored", True, True, "A")
        summary["finished_at"] = datetime.now(timezone.utc).isoformat()
        dashboard = dual_dashboard(rows, summary["finished_at"])
        _write_json(evidence / "grafana-dashboard.json", dashboard)
        summary["status"] = "passed"
    except (Exception, KeyboardInterrupt) as exc:
        summary["error"] = "interrupted" if isinstance(exc, KeyboardInterrupt) else str(exc)
        raise
    finally:
        summary.setdefault("finished_at", datetime.now(timezone.utc).isoformat())
        _write_json(evidence / "summary.json", summary)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sudo", action="store_true", help="sudo -n for Docker, OVS and virsh")
    parser.add_argument("--artifacts", type=Path, default=Path("artifacts/neutron-dual"))
    args = parser.parse_args(argv)
    try:
        with local_experiment(args.artifacts) as evidence:
            lab = DualLab(args.sudo)
            with lab.endpoint(evidence):
                run_experiment(lab, evidence)
    except (
        ExperimentError, OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired,
    ) as exc:
        print(f"Dual access experiment failed: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    print("Verified provider failover, both-down control, access failover and failback.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Compare one fault at a time across the local FRR, Neutron and guest boundaries."""

import argparse
import json
import re
import sys
from collections.abc import Sequence
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .neutron_console import probe_console
from .neutron_dashboard import build_dashboard
from .neutron_failover import (
    ExperimentError,
    Lab,
    _command,
    _defer_interrupts,
    _route_matches,
    _wait,
    _write_json,
    local_experiment,
)

LINKS = {"transit": "eth1", "access": "eth3"}
DIAG_PORT = "telconet-diag-a"
DIAG_SERVER = "telconet-nova-diag"


@dataclass(frozen=True)
class Observation:
    port_admin_up: bool
    port_status: str
    eth1_up: bool
    eth3_up: bool
    cost: int | None
    guest_route: bool
    gateway_ok: bool
    service_ok: bool
    control_ok: bool


NORMAL = Observation(
    port_admin_up=True, port_status="ACTIVE", eth1_up=True, eth3_up=True, cost=30,
    guest_route=True, gateway_ok=True, service_ok=True, control_ok=True,
)
SIGNATURES = {
    NORMAL: "healthy",
    replace(NORMAL, eth1_up=False, cost=140): "transit",
    replace(NORMAL, eth3_up=False, gateway_ok=False, service_ok=False, control_ok=False): "access",
    replace(NORMAL, guest_route=False, service_ok=False): "route",
}
for status in ("ACTIVE", "DOWN"):
    disabled = replace(
        NORMAL, port_admin_up=False, port_status=status, gateway_ok=False, service_ok=False,
    )
    SIGNATURES[disabled] = "port"


def diagnose(observation: Observation) -> str:
    """Match complete snapshots, without looking at the requested fault."""
    return SIGNATURES.get(observation, "inconclusive")


def _control_ping(output: str) -> bool:
    match = re.search(r"\b2 packets transmitted, ([012]) (?:packets )?received\b", output)
    if not match:
        raise ExperimentError("client-a did not return complete ping statistics")
    return int(match[1]) > 0


class IsolationLab(Lab):
    probe_ip = "10.10.1.21"

    def __init__(self, use_sudo: bool) -> None:
        super().__init__(DIAG_SERVER, DIAG_PORT, use_sudo)

    def preflight(self, evidence: Path) -> None:
        super().preflight(evidence)
        if self._ovs("port-to-br", "ts-cli1").strip() != "br-telconet":
            raise ExperimentError("client-a is missing from the dedicated Neutron bridge")
        self.client = self.lab_container("clab-telconet-sentinel-client-a")

    def _port_state(self) -> dict[str, Any]:
        info = self._show(
            "port", self.port, "id", "name", "device_id", "admin_state_up", "status", "fixed_ips",
        )
        if (
            info["id"] != self.port
            or info["device_id"] != self.server
            or info["name"] != DIAG_PORT
            or [ip["ip_address"] for ip in info["fixed_ips"]] != [self.probe_ip]
            or type(info["admin_state_up"]) is not bool
        ):
            raise ExperimentError("unexpected diagnosis port or binding")
        return info

    def guard(self, fault: str) -> None:
        if fault in LINKS:
            raw = self._docker("exec", self.container, "ip", "-j", "link", "show", LINKS[fault])
            link, = json.loads(raw)
            if "UP" not in link["flags"]:
                raise ExperimentError(f"{fault} link was already down")
        if fault == "port" and not self._port_state()["admin_state_up"]:
            raise ExperimentError("diagnosis port was already disabled")

    def change(self, fault: str, enabled: bool) -> None:
        if fault == "port":
            if not enabled:
                self._port_state()  # Recheck UUID and attachment before re-enabling a port.
            action = "--disable" if enabled else "--enable"
            _command("openstack", "port", "set", action, "--", self.port)
            return
        interface = LINKS[fault]
        state = "down" if enabled else "up"
        self._docker("exec", self.container, "ip", "link", "set", "dev", interface, state)

    def observe(self, path: Path, *, omit_route: bool) -> Observation:
        port = self._port_state()
        _write_json(path / "port.json", port)
        raw_links = self._docker("exec", self.container, "ip", "-j", "link", "show")
        (path / "links.json").write_text(raw_links, encoding="utf-8")
        links = {link["ifname"]: "UP" in link["flags"] for link in json.loads(raw_links)}
        route = self.route()
        (path / "route.json").write_text(route, encoding="utf-8")
        cost = None
        if _route_matches(route, 30, "eth1", "10.0.1.1"):
            cost = 30
        elif _route_matches(route, 140, "eth2", "10.0.1.3"):
            cost = 140
        reply = probe_console(self.server, self.sudo, omit_route=omit_route)
        (path / "guest.log").write_text(reply + "\n", encoding="utf-8")
        _, _, guest_route, gateway, service, after = reply.split()
        if after != "present":
            raise ExperimentError("VM did not confirm its service route after the probe")
        # A valid zero-reply summary is data. A broken command is a failed observation.
        control = self._docker(
            "exec", self.client, "sh", "-c", "ping -n -c 2 -W 2 10.20.0.10 || test $? -eq 1",
        )
        (path / "control.log").write_text(control, encoding="utf-8")
        return Observation(
            port_admin_up=port["admin_state_up"], port_status=port["status"],
            eth1_up=links["eth1"], eth3_up=links["eth3"], cost=cost,
            guest_route=guest_route == "present", gateway_ok=gateway == "ok",
            service_ok=service == "ok", control_ok=_control_ping(control),
        )


def _measure(
    lab: IsolationLab, root: Path, phase: str, timeout: float, summary: dict[str, Any],
) -> None:
    expected = "healthy" if phase == "baseline" or phase.startswith("restored-") else phase
    folder = root / phase
    folder.mkdir()
    attempt = 0
    print(f"Observing {phase}", flush=True)

    def sample() -> dict[str, Any] | None:
        nonlocal attempt
        attempt += 1
        path = folder / f"attempt-{attempt}"
        path.mkdir()
        observation = lab.observe(path, omit_route=phase == "route")
        diagnosis = diagnose(observation)
        row = {
            **asdict(observation), "phase": phase, "diagnosis": diagnosis, "attempt": attempt,
            "observed_at": datetime.now(timezone.utc).isoformat(),
        }
        _write_json(path / "observation.json", row)
        return row if diagnosis == expected else None

    # The guest runs its guarded route omission once per request, then restores it locally.
    row = _wait(f"{phase} observations", sample, 0 if phase == "route" else timeout)
    summary["observations"].append(row)


def _undo(lab: IsolationLab, fault: str) -> None:
    for _ in range(3):
        try:
            lab.change(fault, False)
            return
        except (ExperimentError, OSError):
            continue
    raise ExperimentError(f"could not restore {fault} after three attempts")


def run_matrix(lab: IsolationLab, evidence: Path, *, timeout: float = 60) -> None:
    summary: dict[str, Any] = {
        "schema_version": 1, "status": "failed", "observations": [],
        "started_at": datetime.now(timezone.utc).isoformat(),
    }
    try:
        lab.preflight(evidence)
        _measure(lab, evidence, "baseline", timeout, summary)
        for fault in ("transit", "access", "port", "route"):
            lab.guard(fault)
            try:
                if fault != "route":
                    with _defer_interrupts():
                        lab.change(fault, True)
                _measure(lab, evidence, fault, timeout, summary)
            finally:
                with _defer_interrupts():
                    if fault != "route":
                        _undo(lab, fault)
                    _measure(lab, evidence, f"restored-{fault}", timeout, summary)
        summary["finished_at"] = datetime.now(timezone.utc).isoformat()
        dashboard = build_dashboard({**summary, "status": "passed"})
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
    parser.add_argument("--artifacts", type=Path, default=Path("artifacts/neutron-isolation"))
    args = parser.parse_args(argv)
    try:
        with local_experiment(args.artifacts) as evidence:
            run_matrix(IsolationLab(args.sudo), evidence)
    except (ExperimentError, OSError, ValueError, KeyError, TypeError) as exc:
        print(f"Neutron fault isolation failed: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Interrupted; see summary.json for verified restorations", file=sys.stderr)
        return 130
    print("Verified four isolated faults and four recoveries.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

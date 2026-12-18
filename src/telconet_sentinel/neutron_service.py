"""Check ICMP, fresh TCP connections and HTTP readiness from a dedicated Nova VM."""

import argparse
import json
import re
import select
import subprocess
import sys
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic
from typing import Any

from .neutron_console import probe_console
from .neutron_dashboard import service_dashboard
from .neutron_failover import (
    ExperimentError,
    Lab,
    _defer_interrupts,
    _route_matches,
    _wait,
    _write_json,
    local_experiment,
)
from .neutron_isolation import LINKS

REPLY = re.compile(
    r"TELCONET_HTTP_RESULT [a-f0-9]{16} ([01]) (0|7|28) ([01]) (\d{3}) "
    r"(\d+\.\d+) (\d+\.\d+) ([01])"
)


@dataclass(frozen=True)
class Probe:
    icmp_ok: bool
    tcp_ok: bool
    http_ok: bool
    http_status: int | None
    curl_exit: int
    connect_ms: float | None
    request_ms: float


def parse_reply(line: str) -> Probe:
    match = REPLY.fullmatch(line)
    if not match:
        raise ExperimentError("invalid guest service observation")
    ping, result, connections, code, connect, total, valid_body = match.groups()
    tcp = connections == "1"
    if (
        float(connect) > float(total)
        or (not tcp and (code != "000" or result == "0" or float(connect) != 0))
        or (result == "0" and code == "000")
        or (result == "7" and tcp)
    ):
        raise ExperimentError("inconsistent connection and HTTP evidence")
    return Probe(
        icmp_ok=ping == "0",
        tcp_ok=tcp,
        http_ok=result == "0" and code == "200" and valid_body == "1",
        http_status=int(code) or None,
        curl_exit=int(result),
        connect_ms=round(float(connect) * 1000, 3) if tcp else None,
        request_ms=round(float(total) * 1000, 3),
    )


def _matches(phase: str, cost: int | None, probe: Probe) -> bool:
    if cost != (140 if phase == "transit" else 30):
        return False
    if phase == "access":
        return not probe.icmp_ok and not probe.tcp_ok and probe.curl_exit in (7, 28)
    if phase == "listener":
        return probe.icmp_ok and not probe.tcp_ok and probe.curl_exit == 7
    if phase == "application":
        return probe.icmp_ok and probe.tcp_ok and probe.curl_exit == 0 and probe.http_status == 503
    return probe.icmp_ok and probe.tcp_ok and probe.http_ok


class ServiceLab(Lab):
    probe_ip = "10.10.1.22"
    server_name = "telconet-nova-service"
    port_name = "telconet-service-a"

    def __init__(self, use_sudo: bool) -> None:
        super().__init__(self.server_name, self.port_name, use_sudo)

    def _state(self, state: str) -> None:
        if not self.server_process.stdin or not self.server_process.stdout:
            raise ExperimentError("missing HTTP control channel")
        self.server_process.stdin.write(state.encode() + b"\n")
        self.server_process.stdin.flush()
        channel = self.server_process.stdout
        available = select.select([channel], [], [], 25)[0]
        if not available or channel.readline().strip() != state.encode():
            raise ExperimentError(f"HTTP server did not confirm state {state}")

    @contextmanager
    def endpoint(self, evidence: Path) -> Iterator[None]:
        """Share only the simulated service host's network and control the endpoint via stdin."""
        target = self.lab_container("clab-telconet-sentinel-service-host")
        api = self._docker("compose", "ps", "-q", "api").strip()
        if not re.fullmatch(r"[a-f0-9]{64}", api):
            raise ExperimentError("run docker compose up from the TelcoNet project first")
        image = self._docker("inspect", "--format", "{{.Image}}", api).strip()
        if not re.fullmatch(r"sha256:[a-f0-9]{64}", image):
            raise ExperimentError("missing local TelcoNet Python image")
        source = Path(__file__).with_name("neutron_http_server.py").read_text(encoding="utf-8")
        command = (
            *self.sudo,
            "docker",
            "--host",
            "unix:///var/run/docker.sock",
            "run",
            "--rm",
            "-i",
            "--network",
            f"container:{target}",
            "--pull=never",
            "--cap-drop=ALL",
            "--read-only",
            "--security-opt",
            "no-new-privileges",
            "--user",
            "65534:65534",
            "--entrypoint",
            "python",
            image,
            "-B",
            "-u",
            "-c",
            source,
        )
        with (evidence / "http-server.log").open("wb") as log:
            self.server_process = subprocess.Popen(
                command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=log,
                start_new_session=True,
            )
            try:
                self._state("ready")
                yield
            finally:
                with _defer_interrupts():
                    self.server_process.communicate(timeout=25)
                    if self.server_process.returncode:
                        raise ExperimentError("HTTP server failed, see http-server.log")

    def preflight(self, evidence: Path) -> None:
        super().preflight(evidence)
        if self._ovs("port-to-br", "ts-cli1").strip() != "br-telconet":
            raise ExperimentError("expected the dedicated customer bridge")
        self.guard_links()

    def guard_links(self) -> None:
        raw = self._docker("exec", self.container, "ip", "-j", "link", "show")
        up = {row["ifname"] for row in json.loads(raw) if "UP" in row["flags"]}
        if not {"eth1", "eth2", "eth3"} <= up:
            raise ExperimentError("access1 has a pre-existing link failure")

    def change(self, fault: str, enabled: bool) -> None:
        if fault in LINKS:
            self._docker(
                "exec",
                self.container,
                "ip",
                "link",
                "set",
                "dev",
                LINKS[fault],
                "down" if enabled else "up",
            )
        else:
            state = {"listener": "closed", "application": "unavailable"}[fault]
            self._state(state if enabled else "ready")

    def observe(self, directory: Path) -> tuple[int | None, str]:
        route = self.route()
        (directory / "route.json").write_text(route, encoding="utf-8")
        cost = None
        if _route_matches(route, 30, "eth1", "10.0.1.1"):
            cost = 30
        elif _route_matches(route, 140, "eth2", "10.0.1.3"):
            cost = 140
        line = probe_console(self.server, self.sudo, service=True)
        (directory / "guest.log").write_text(line + "\n", encoding="utf-8")
        return cost, line


def _measure(
    lab: ServiceLab,
    evidence: Path,
    phase: str,
    timeout: float,
    restore_start: float | None = None,
) -> dict[str, Any]:
    print(f"Observing {phase}", flush=True)
    attempt = 0
    first_success: dict[str, int] = {}

    def sample() -> dict[str, Any] | None:
        nonlocal attempt
        attempt += 1
        folder = evidence / phase / f"attempt-{attempt}"
        folder.mkdir(parents=True)
        cost, line = lab.observe(folder)
        observed = monotonic()
        probe = parse_reply(line)
        elapsed = None
        if restore_start is not None:
            elapsed = round((observed - restore_start) * 1000)
            for layer, ok in (
                ("icmp", probe.icmp_ok),
                ("tcp", probe.tcp_ok),
                ("http", probe.http_ok),
            ):
                if ok:
                    first_success.setdefault(layer, elapsed)
        row = {
            "phase": phase,
            "attempt": attempt,
            "cost": cost,
            **asdict(probe),
            "observed_at": datetime.now(timezone.utc).isoformat(),
            "restore_observed_ms": elapsed,
            "first_success_ms": dict(first_success),
        }
        _write_json(folder / "observation.json", row)
        return row if _matches(phase, cost, probe) else None

    return _wait(f"{phase} service observation", sample, timeout)


def run_experiment(lab: ServiceLab, evidence: Path, *, timeout: float = 45) -> None:
    rows: list[dict[str, Any]] = []
    summary: dict[str, Any] = {
        "schema_version": 1,
        "status": "failed",
        "observations": rows,
        "started_at": datetime.now(timezone.utc).isoformat(),
    }
    try:
        lab.preflight(evidence)
        rows.append(_measure(lab, evidence, "baseline", timeout))
        for fault in ("transit", "access", "listener", "application"):
            lab.guard_links()
            try:
                with _defer_interrupts():
                    lab.change(fault, True)
                rows.append(_measure(lab, evidence, fault, timeout))
            finally:
                with _defer_interrupts():
                    start = monotonic()
                    for attempt in range(3):
                        try:
                            lab.change(fault, False)
                            break
                        except (ExperimentError, OSError):
                            if attempt == 2:
                                raise
                    lab.guard_links()
                    rows.append(_measure(lab, evidence, f"restored-{fault}", timeout, start))
        summary["finished_at"] = datetime.now(timezone.utc).isoformat()
        dashboard = service_dashboard({**summary, "status": "passed"})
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
    parser.add_argument("--sudo", action="store_true", help="sudo -n for Docker, OVS and libvirt")
    parser.add_argument("--artifacts", type=Path, default=Path("artifacts/neutron-service"))
    args = parser.parse_args(argv)
    try:
        with local_experiment(args.artifacts) as evidence:
            lab = ServiceLab(args.sudo)
            with lab.endpoint(evidence):
                run_experiment(lab, evidence)
    except (
        ExperimentError,
        OSError,
        ValueError,
        KeyError,
        TypeError,
        subprocess.TimeoutExpired,
    ) as exc:
        print(f"Service experiment failed: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    print("Verified ICMP, TCP and HTTP across four faults and recoveries.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

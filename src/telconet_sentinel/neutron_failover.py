"""Verify link failover from a Nova VM attached to the local TelcoNet lab."""

import argparse
import json
import re
import signal
import socket
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime, timezone
from http.client import HTTPConnection, HTTPException
from math import ceil
from pathlib import Path
from time import monotonic, sleep, time
from typing import Any, TypeVar
from urllib.parse import urlencode
from uuid import UUID

from .runtime_resilience import extract_selected_route_metric

PREFIX = "10.20.0.0/24"
ROUTE_QUERY = f'telconet_selected_route_metric{{node="access1",prefix="{PREFIX}"}}'
COLLECTOR_TIMESTAMP = "telconet_telemetry_snapshot_timestamp_seconds"
ACCESS = "clab-telconet-sentinel-access1"
LOCK = "\0telconet-neutron-access1-eth1"
INTERRUPTS = [signal.SIGINT, signal.SIGTERM]
if hasattr(signal, "SIGHUP"):
    INTERRUPTS.append(signal.SIGHUP)
REPLY = re.compile(
    r"^TELCONET_NOVA_ICMP (\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ) "
    r"\d+ bytes from 10\.20\.0\.10: (?:icmp_)?seq=(\d+) ttl=\d+\b"
)
T = TypeVar("T")


class ExperimentError(RuntimeError):
    pass


def _write_json(path: Path, value: object) -> None:
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def _command(*args: str) -> str:
    try:
        result = subprocess.run(
            args, capture_output=True, text=True, encoding="utf-8", timeout=25,
            start_new_session=sys.platform == "linux",
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ExperimentError(f"{args[0]} command unavailable or timed out") from exc
    if result.returncode != 0:
        name = args[1] if args[0] == "sudo" else args[0]
        raise ExperimentError(f"{name} command exited with status {result.returncode}")
    return result.stdout


def _route_matches(raw: str, metric: int, interface: str, next_hop: str) -> bool:
    try:
        routes = json.loads(raw)[PREFIX]
        if extract_selected_route_metric(raw) != metric:
            return False
        route = next(route for route in routes if route.get("protocol") == "ospf"
                     and route.get("selected") is True and route.get("installed") is True)
        active = {(hop["interfaceName"], hop["ip"]) for hop in route["nexthops"]
                  if hop.get("active") is True and hop.get("fib") is True}
        return active == {(interface, next_hop)}
    except (AttributeError, KeyError, TypeError, ValueError, StopIteration):
        return False


def _latest_reply(log: str) -> tuple[str, int, str] | None:
    replies = [(match[1], int(match[2]), line) for line in log.splitlines()
               if (match := REPLY.match(line)) is not None]
    return max(replies, default=None)


def _wait(description: str, observe: Callable[[], T | None], timeout: float) -> T:
    deadline = monotonic() + timeout
    while True:
        observation = observe()
        if observation is not None:
            return observation
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise ExperimentError(f"timed out waiting for {description}")
        sleep(min(1.0, remaining))


def _prometheus(endpoint: str, params: dict[str, object]) -> tuple[str, list[dict[str, Any]]]:
    connection = HTTPConnection("127.0.0.1", 9090, timeout=5)
    try:
        connection.request("GET", f"/api/v1/{endpoint}?{urlencode(params)}")
        response = connection.getresponse()
        raw = response.read(1024 * 1024).decode("utf-8")
        document = json.loads(raw)
        if response.status != 200 or document["status"] != "success":
            raise ExperimentError(f"Prometheus {endpoint} did not succeed")
        return raw, list(document["data"]["result"])
    except (HTTPException, OSError, ValueError, KeyError, TypeError) as exc:
        raise ExperimentError(f"Prometheus {endpoint} unavailable or malformed") from exc
    finally:
        connection.close()


class Lab:
    probe_ip = "10.10.1.20"

    def __init__(self, server: str, port: str, use_sudo: bool) -> None:
        self.server = server
        self.port = port
        self.sudo = ("sudo", "-n") if use_sudo else ()
        self.container = ACCESS

    def _docker(self, *args: str) -> str:
        return _command(*self.sudo, "docker", "--host", "unix:///var/run/docker.sock", *args)

    def _ovs(self, *args: str) -> str:
        return _command(*self.sudo, "ovs-vsctl", "--db=unix:/var/run/openvswitch/db.sock", *args)

    def _show(self, resource: str, identifier: str, *fields: str) -> dict[str, Any]:
        columns = [arg for field in fields for arg in ("-c", field)]
        return dict(json.loads(_command("openstack", resource, "show", "-f", "json",
                                       *columns, "--", identifier)))

    def lab_container(self, name: str) -> str:
        labels = '{{.Id}} {{index .Config.Labels "clab-topo-file"}}'
        label_output = self._docker("inspect", "--format", labels, name).strip()
        container, _, topology = label_output.partition(" ")
        if not re.fullmatch(r"[a-f0-9]{64}", container) or Path(topology).name != (
            "telconet-neutron.generated.clab.yml"
        ):
            raise ExperimentError(f"{name} must belong to the generated Neutron lab")
        return container

    def preflight(self, evidence: Path) -> None:
        mapping = self._ovs("get", "Open_vSwitch", ".", "external_ids:ovn-bridge-mappings")
        if ("telconet:br-telconet" not in mapping.strip().strip('"').split(",")
                or self._ovs("port-to-br", "ts-ac1").strip() != "br-telconet"):
            raise ExperimentError("the dedicated Neutron bridge mapping or access1 port is absent")
        self.container = self.lab_container(ACCESS)
        server = self._show("server", self.server, "id", "status", "OS-EXT-SRV-ATTR:host")
        port = self._show("port", self.port, "id", "status", "device_id", "network_id",
                          "binding_host_id", "fixed_ips")
        network_id = str(UUID(str(port["network_id"])))
        network = self._show("network", network_id, "id", "name", "provider:network_type",
                             "provider:physical_network")
        for name, document in (("nova-server", server), ("neutron-port", port),
                               ("neutron-network", network)):
            _write_json(evidence / f"{name}.json", document)
        host = socket.gethostname()
        if (server["status"] != "ACTIVE" or port["status"] != "ACTIVE"
                or port["device_id"] != server["id"] or port["binding_host_id"] != host
                or server["OS-EXT-SRV-ATTR:host"] != host
                or not any(ip["ip_address"] == self.probe_ip for ip in port["fixed_ips"])
                or network["name"] != "telconet-access-a"
                or network["provider:network_type"] != "flat"
                or network["provider:physical_network"] != "telconet"):
            raise ExperimentError("expected an ACTIVE local Nova VM and its dedicated Neutron port")
        self.server = str(UUID(str(server["id"])))
        self.port = str(UUID(str(port["id"])))

    def route(self) -> str:
        return self._docker("exec", self.container, "vtysh", "-c", f"show ip route {PREFIX} json")

    def link_is_up(self) -> bool:
        status = self._docker("exec", self.container, "ip", "-j", "link", "show", "dev", "eth1")
        link, = json.loads(status)
        return "UP" in link["flags"]

    def change_link(self, state: str) -> None:
        self._docker("exec", self.container, "ip", "link", "set", "dev", "eth1", state)

    def console(self) -> str:
        return _command("openstack", "console", "log", "show", "--lines", "100", "--", self.server)

    def metric(self) -> int | None:
        query = (f"{ROUTE_QUERY} and (time() - timestamp({ROUTE_QUERY}) < 5) "
                 f"and on() (time() - {COLLECTOR_TIMESTAMP} < 10)")
        _, rows = _prometheus("query", {"query": query})
        return int(rows[0]["value"][1]) if len(rows) == 1 else None

    def series(self, start: float, end: float) -> tuple[str, list[int]]:
        raw, rows = _prometheus("query_range", {
            "query": ROUTE_QUERY, "start": start, "end": start + ceil(end - start), "step": 1,
        })
        values = [int(sample[1]) for sample in rows[0]["values"]] if len(rows) == 1 else []
        return raw, values


def _phase(lab: Lab, evidence: Path, name: str, metric: int, interface: str,
           next_hop: str, timeout: float) -> dict[str, object]:
    route_file = evidence / f"route-{name}.json"

    def route_is_selected() -> bool | None:
        raw = lab.route()
        route_file.write_text(raw, encoding="utf-8")
        return True if _route_matches(raw, metric, interface, next_hop) else None

    _wait(f"{name} OSPF cost {metric} and next hop {next_hop}", route_is_selected, timeout)
    route_observed_at = datetime.now(timezone.utc).isoformat()
    previous = _latest_reply(lab.console())
    if previous is None:
        raise ExperimentError(f"{name} phase could not find the Nova ICMP probe in the console")

    def fresh_reply() -> tuple[str, int, str] | None:
        reply = _latest_reply(lab.console())
        return reply if reply is not None and reply[0] > previous[0] else None

    reply_stamp, sequence, reply_line = _wait(f"{name} fresh Nova ICMP reply", fresh_reply, timeout)
    reply_observed_at = datetime.now(timezone.utc).isoformat()
    (evidence / f"ping-{name}.log").write_text(reply_line + "\n", encoding="utf-8")
    _wait(f"{name} Prometheus cost {metric}",
          lambda: True if lab.metric() == metric else None, timeout)
    if route_is_selected() is None:
        raise ExperimentError(f"{name} next hop changed during observation")
    return {
        "name": name,
        "metric": metric,
        "egress": interface,
        "next_hop": next_hop,
        "route_observed_at": route_observed_at,
        "console_watermark_at": previous[0],
        "reply_at": reply_stamp,
        "reply_observed_at": reply_observed_at,
        "reply_sequence": sequence,
    }


@contextmanager
def _defer_interrupts() -> Iterator[None]:
    interrupted = False

    def defer_interrupt(_signum: int, _frame: object) -> None:
        nonlocal interrupted
        interrupted = True

    previous = {sig: signal.signal(sig, defer_interrupt) for sig in INTERRUPTS}
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    if interrupted:
        raise KeyboardInterrupt


def _restore(lab: Lab, summary: dict[str, object]) -> None:
    with _defer_interrupts():
        for _ in range(3):
            try:
                lab.change_link("up")
                if lab.link_is_up():
                    summary["link_restored"] = True
                    break
            except (ExperimentError, OSError, ValueError):
                continue
        else:
            raise ExperimentError("could not restore access1:eth1 after three attempts")


def _save_series(lab: Lab, evidence: Path, start: float) -> list[int]:
    raw, costs = lab.series(start, time())
    (evidence / "prometheus-access1-route-metric.json").write_text(raw, encoding="utf-8")
    return [cost for i, cost in enumerate(costs) if i == 0 or cost != costs[i - 1]]


def run_failover(lab: Lab, evidence: Path, *, timeout: float = 60) -> None:
    start = time()
    phases: list[dict[str, object]] = []
    summary: dict[str, object] = {
        "schema_version": 1,
        "status": "failed",
        "phases": phases,
        "started_at": datetime.fromtimestamp(start, timezone.utc).isoformat(),
        "link_restored": None,
    }
    try:
        lab.preflight(evidence)
        if not lab.link_is_up():
            raise ExperimentError("access1:eth1 was already down")
        phases.append(_phase(lab, evidence, "primary", 30, "eth1", "10.0.1.1", timeout))
        baseline = time()
        try:
            summary["link_restored"] = False
            with _defer_interrupts():
                lab.change_link("down")
            if lab.link_is_up():
                raise ExperimentError("access1:eth1 stayed up after the fault command")
            phases.append(_phase(lab, evidence, "backup", 140, "eth2", "10.0.1.3", timeout))
        finally:
            _restore(lab, summary)
        phases.append(_phase(lab, evidence, "restored", 30, "eth1", "10.0.1.1", timeout))
        if _save_series(lab, evidence, baseline) != [30, 140, 30]:
            raise ExperimentError("Prometheus did not capture the expected 30 → 140 → 30 sequence")
        summary["status"] = "passed"
    except (Exception, KeyboardInterrupt) as exc:
        summary["error"] = str(exc) if not isinstance(exc, KeyboardInterrupt) else "interrupted"
        if (summary["link_restored"] is not None and not isinstance(exc, KeyboardInterrupt)
                and not (evidence / "prometheus-access1-route-metric.json").exists()):
            try:
                _save_series(lab, evidence, baseline)
            except (ExperimentError, OSError, ValueError, KeyError, TypeError) as sample_error:
                summary["prometheus_error"] = str(sample_error)
        raise
    finally:
        summary["finished_at"] = datetime.now(timezone.utc).isoformat()
        _write_json(evidence / "summary.json", summary)


def _interrupt(_signum: int, _frame: object) -> None:
    raise KeyboardInterrupt


@contextmanager
def local_experiment(artifacts: Path) -> Iterator[Path]:
    """Serialize mutations of the shared Neutron lab and handle process termination."""
    if sys.platform != "linux":
        raise ExperimentError("run on the Linux compute host that owns the lab")
    previous = {sig: signal.signal(sig, _interrupt) for sig in INTERRUPTS}
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as lock:
            try:
                lock.bind(LOCK)
            except OSError as exc:
                raise ExperimentError("could not acquire the local Neutron failover lock") from exc
            artifacts.mkdir(parents=True, exist_ok=True)
            evidence = Path(tempfile.mkdtemp(prefix="run-", dir=artifacts))
            print(f"Evidence directory: {evidence}", flush=True)
            yield evidence
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server", required=True, help="dedicated Nova test VM name or UUID")
    parser.add_argument("--port", default="telconet-vm-a", help="Neutron test port name or UUID")
    parser.add_argument("--sudo", action="store_true", help="use sudo -n for local Docker and OVS")
    parser.add_argument("--artifacts", type=Path, default=Path("artifacts/neutron-failover"))
    args = parser.parse_args(argv)
    if sys.platform != "linux":
        parser.error("run on the Linux compute host that owns the lab")
    try:
        with local_experiment(args.artifacts) as evidence:
            run_failover(Lab(args.server, args.port, args.sudo), evidence)
    except (ExperimentError, OSError, ValueError, KeyError, TypeError) as exc:
        print(f"Neutron failover failed: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Neutron failover interrupted; check summary.json for link status", file=sys.stderr)
        return 130
    print("Neutron failover passed: OSPF cost 30 → 140 → 30 with fresh Nova ICMP replies")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

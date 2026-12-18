"""Export a completed Neutron fault-isolation run as a static Grafana dashboard."""

from datetime import datetime, timezone
from typing import Any

_PHASES = {
    "baseline": "정상",
    "transit": "전송망 주 링크",
    "access": "액세스 링크",
    "port": "Neutron 포트",
    "route": "VM 정적 경로",
}


def _row(observation: dict[str, Any]) -> str:
    def flag(key: str, yes: str = "응답", no: str = "실패") -> str:
        if not isinstance(observation.get(key), bool):
            raise ValueError(f"missing or invalid {key}")
        return yes if observation[key] else no

    phase = observation["phase"]
    cost = observation.get("cost")
    status = observation.get("port_status")
    if status not in ("ACTIVE", "DOWN", "BUILD", "ERROR") or type(cost) is not int:
        raise ValueError("expected a measured Neutron status and route cost")
    if observation.get("diagnosis") != ("healthy" if phase == "baseline" else phase):
        raise ValueError("diagnosis does not match the experiment")
    cells = [
        _PHASES[phase],
        flag("port_admin_up", "UP", "DOWN"),
        status,
        flag("eth1_up", "UP", "DOWN"),
        flag("eth3_up", "UP", "DOWN"),
        str(cost),
        flag("guest_route", "있음", "없음"),
        flag("gateway_ok"),
        flag("service_ok"),
        flag("control_ok"),
    ]
    return "| " + " | ".join(cells) + " |"


def _panel(number: int, title: str, content: str, y: int, height: int) -> dict[str, Any]:
    return {
        "id": number,
        "type": "text",
        "title": title,
        "gridPos": {"x": 0, "y": y, "w": 24, "h": height},
        "options": {"mode": "markdown", "content": content},
    }


def service_dashboard(summary: dict[str, Any]) -> dict[str, Any]:
    """Generate a snapshot from this run's validated protocol observations."""
    names = {
        "baseline": "정상",
        "transit": "전송망 우회",
        "access": "접속 링크 단절",
        "listener": "TCP 포트 종료",
        "application": "HTTP 503",
    }
    observations = {row["phase"]: row for row in summary["observations"]}
    restored = {f"restored-{name}" for name in names if name != "baseline"}
    if summary["status"] != "passed" or observations.keys() != names.keys() | restored:
        raise ValueError("expected a completed service recovery run")
    stamp = datetime.fromisoformat(summary["finished_at"]).astimezone(timezone.utc)
    table = [
        f"**Nova VM → 10.20.0.10:18080/healthz** · {stamp:%Y-%m-%d %H:%M:%S UTC} · 실측 1회",
        "",
        "| 실험 | OSPF cost | ICMP | TCP 연결 | HTTP 코드 | 본문 확인 |",
        "|---|---:|---|---|---:|---|",
    ]
    for name, label in names.items():
        row = observations[name]
        icmp, tcp, http = [
            "성공" if row[key] else "실패" for key in ("icmp_ok", "tcp_ok", "http_ok")
        ]
        status = int(row["http_status"]) if row["http_status"] else "—"
        table.append(f"| {label} | {int(row['cost'])} | {icmp} | {tcp} | {status} | {http} |")
    recovery = [
        "| 원복 대상 | ICMP | TCP 연결 | HTTP 200 + telconet-ready |",
        "|---|---:|---:|---:|",
    ]
    for name, label in list(names.items())[1:]:
        first = observations[f"restored-{name}"]["first_success_ms"]
        cells = [f"{int(first[key]):,} ms" for key in ("icmp", "tcp", "http")]
        recovery.append(f"| {label} | " + " | ".join(cells) + " |")
    recovery.extend([
        "",
        "원복 명령을 시작한 뒤 호스트가 각 성공을 처음 확인한 시점입니다. "
        "VM이 결과를 묶어 보내므로 같은 회차에 성공한 항목은 같은 값으로 표시됩니다. "
        "장애 중에도 성공한 항목은 정상 동작을 재확인한 시각입니다.",
    ])
    return {
        "uid": "telconet-neutron-service",
        "title": "TelcoNet Sentinel · TCP와 HTTP 서비스 복구",
        "schemaVersion": 42, "editable": False, "refresh": "", "timepicker": {"hidden": True},
        "panels": [
            _panel(1, "장애별 응답", "\n".join(table), 0, 9),
            _panel(2, "원복 후 최초 성공 관측", "\n".join(recovery), 9, 9),
        ],
    }


def dual_dashboard(rows: list[dict[str, Any]], finished_at: str) -> dict[str, Any]:
    """Show only the two lab addresses and validated phase data."""
    labels = {
        "baseline": "정상",
        "backup-down": "B 포트 중단",
        "backup-restored": "B 포트 복구",
        "primary-down": "A 포트 중단",
        "both-down": "A · B 모두 중단",
        "backup-only": "B만 복구",
        "primary-restored": "A 복구 · 원복",
        "access1-down": "access1 링크 중단",
        "access1-restored": "access1 링크 복구",
    }
    if [row["phase"] for row in rows] != list(labels):
        raise ValueError("expected the complete dual access experiment in sequence")
    stamp = datetime.fromisoformat(finished_at).astimezone(timezone.utc)
    table = [
        f"**Nova VM → 10.20.0.10:18080/healthz** · {stamp:%Y-%m-%d %H:%M:%S UTC} · 실측 1회",
        "",
        "| 실험 단계 | GW A | GW B | VM 경로 | 서버가 본 출발지 | ICMP | TCP | 이중 NIC HTTP "
        "| 단일 NIC HTTP |",
        "|---|---|---|---|---|---|---|---:|---:|",
    ]
    for row in rows:
        if row["path"] not in ("A", "B") or row["peer"] not in (None, "10.10.1.23", "10.10.3.23"):
            raise ValueError("unknown path or server address")
        a, b, icmp, tcp = [
            "성공" if row[key] else "실패"
            for key in ("gateway_a", "gateway_b", "icmp_ok", "tcp_ok")
        ]
        path = row["path"] if row["peer"] else f"{row['path']} 유지"
        dual = "200" if row["http_ok"] else "실패"
        single = "200" if row["single_ok"] else "실패"
        table.append(
            f"| {labels[row['phase']]} | {a} | {b} | {path} | {row['peer'] or '—'} | "
            f"{icmp} | {tcp} | **{dual}** | {single} |"
        )
    notes = (
        "- **A**는 access1, **B**는 access2에 연결했습니다. 단일 NIC 대조 VM은 A만 사용합니다.\n"
        "- 두 게이트웨이의 응답을 VM에서 확인하고, 같은 경로를 두 번 연속 선택하면 전환합니다. "
        "양쪽 모두 끊기면 마지막 경로를 유지합니다.\n"
        "- HTTP 성공은 새 TCP 연결에서 200 응답과 본문을 확인한 경우입니다. "
        "각 단계의 관측값으로 기존 연결 유지나 무중단 여부를 판단할 수 없습니다."
    )
    return {
        "uid": "telconet-neutron-dual",
        "title": "TelcoNet Sentinel · Neutron 접속 경로 이중화",
        "schemaVersion": 42, "editable": False, "refresh": "", "timepicker": {"hidden": True},
        "panels": [
            _panel(1, "주·예비 경로 전환과 단일 NIC 비교", "\n".join(table), 0, 13),
            _panel(2, "전환 조건과 측정 범위", notes, 13, 6),
        ],
    }


def build_dashboard(summary: dict[str, Any]) -> dict[str, Any]:
    """Keep local identifiers and raw console output out of the importable report."""
    if summary.get("status") != "passed":
        raise ValueError("expected a completed fault-isolation run")
    finished = datetime.fromisoformat(str(summary.get("finished_at")).replace("Z", "+00:00"))
    if finished.tzinfo is None:
        raise ValueError("expected a timezone-aware completion timestamp")
    stamp = finished.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    rows: dict[str, str] = {}
    restored: set[str] = set()
    for sample in summary.get("observations", []):
        phase = sample["phase"]
        if phase.startswith("restored-"):
            target = phase.removeprefix("restored-")
            if target in _PHASES and target != "baseline" and sample.get("diagnosis") == "healthy":
                restored.add(target)
        elif phase in _PHASES and phase not in rows:
            rows[phase] = _row(sample)
        else:
            raise ValueError("unexpected or duplicate measurement")
    if rows.keys() != _PHASES.keys():
        raise ValueError("expected all five measurements")
    table = [
        f"**로컬 실험 1회 측정 기록** · {stamp} 종료 · 원복 {len(restored)}회 확인",
        "",
        "| 장애 구간 | 포트 관리 | 포트 상태 | eth1 | eth3 | OSPF cost | VM 경로 "
        "| VM → GW | VM → 서비스 | client-a → 서비스 |",
        "|---|---|---|---|---|---:|---|---|---|---|",
        *(rows[phase] for phase in _PHASES),
    ]
    notes = (
        "- **Neutron** · 포트 관리는 설정한 값이고, 포트 상태는 Neutron이 보고한 값입니다.\n"
        "- **FRR** · access1의 eth1은 주 전송 링크, eth3은 고객 접속 링크입니다. "
        "OSPF cost는 서비스 대역에 설치된 경로의 비용입니다.\n"
        "- **ICMP** · VM에서 게이트웨이와 서비스에 각각 ping을 보냈습니다. "
        "같은 브리지의 client-a를 대조군으로 사용했습니다."
    )
    return {
        "uid": "telconet-neutron-isolation",
        "title": "TelcoNet Sentinel · Neutron 장애 구간 분석",
        "schemaVersion": 42,
        "editable": False,
        "refresh": "",
        "timepicker": {"hidden": True},
        "panels": [
            _panel(1, "장애별 경로와 도달성", "\n".join(table), 0, 11),
            _panel(2, "측정 기준", notes, 11, 6),
        ],
    }

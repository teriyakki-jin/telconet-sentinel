import json
from typing import Any

import pytest

from telconet_sentinel.neutron_dashboard import build_dashboard


def _run() -> dict[str, Any]:
    baseline = {
        "phase": "baseline",
        "diagnosis": "healthy",
        "port_admin_up": True,
        "port_status": "ACTIVE",
        "eth1_up": True,
        "eth3_up": True,
        "cost": 30,
        "guest_route": True,
        "gateway_ok": True,
        "service_ok": True,
        "control_ok": True,
    }
    observations = [baseline]
    for phase, changes in (
        ("transit", {"eth1_up": False, "cost": 140}),
        (
            "access",
            {"eth3_up": False, "gateway_ok": False, "service_ok": False, "control_ok": False},
        ),
        ("port", {"port_admin_up": False, "gateway_ok": False, "service_ok": False}),
        ("route", {"guest_route": False, "service_ok": False}),
    ):
        observations.append({**baseline, "phase": phase, "diagnosis": phase, **changes})
        observations.append({**baseline, "phase": f"restored-{phase}"})
    return {
        "status": "passed",
        "finished_at": "2026-11-30T08:25:27.117934Z",
        "observations": observations,
        "server": "private-server-name",
    }


def test_dashboard_shows_observed_port_status_and_distinct_control_probe() -> None:
    dashboard = build_dashboard(_run())
    assert dashboard["uid"] == "telconet-neutron-isolation"
    assert dashboard["refresh"] == ""
    assert dashboard["timepicker"]["hidden"]
    assert all(panel["type"] == "text" for panel in dashboard["panels"])
    content = "\n".join(panel["options"]["content"] for panel in dashboard["panels"])
    assert "2026-11-30 08:25:27 UTC" in content
    assert "원복 4회" in content
    transit = "| 전송망 주 링크 | UP | ACTIVE | DOWN | UP | 140 | 있음 | 응답 | 응답 | 응답 |"
    assert transit in content
    assert "| 액세스 링크 | UP | ACTIVE | UP | DOWN | 30 | 있음 | 실패 | 실패 | 실패 |" in content
    assert "| Neutron 포트 | DOWN | ACTIVE | UP | UP | 30 | 있음 | 실패 | 실패 | 응답 |" in content
    assert "| VM 정적 경로 | UP | ACTIVE | UP | UP | 30 | 없음 | 응답 | 실패 | 응답 |" in content
    assert content.count("| 정상 |") == 1
    assert "private-server-name" not in json.dumps(dashboard)


@pytest.mark.parametrize(
    "problem", ["failed", "missing", "duplicate", "timestamp", "status", "flag"]
)
def test_dashboard_rejects_incomplete_or_untrusted_data(problem: str) -> None:
    run = _run()
    rows = run["observations"]
    if problem == "failed":
        run["status"] = "failed"
    elif problem == "missing":
        del rows[1]
    elif problem == "duplicate":
        rows.append(rows[1])
    elif problem == "timestamp":
        run["finished_at"] = "invalid"
    elif problem == "status":
        rows[0]["port_status"] = "ACTIVE | [link](https://example.invalid)"
    else:
        rows[0]["gateway_ok"] = "false"
    with pytest.raises(ValueError):
        build_dashboard(run)

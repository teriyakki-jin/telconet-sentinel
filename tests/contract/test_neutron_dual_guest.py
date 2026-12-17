"""Test the guest's route policy with scripted gateway observations and no network."""

import shutil
import subprocess
from pathlib import Path

import pytest

GUEST = Path(__file__).parents[2] / "scenarios" / "neutron_dual_guest.sh"


def test_guest_hysteresis_and_dual_failure() -> None:
    source = GUEST.read_text(encoding="utf-8")
    shell = shutil.which("sh")
    if not shell and (git := shutil.which("git")):
        shell = shutil.which(str(Path(git).parents[1] / "bin" / "sh.exe"))
    if not shell:
        pytest.skip("requires a POSIX shell")
    policy = source.split("# Start guest setup", 1)[0]
    exercise = """
        active=A
        streak=0
        for pair in 11 01 11 01 01 00 00 11 11 10 10; do
            select_path "${pair%?}" "${pair#?}"
            printf '%s' "$active"
        done
    """
    result = subprocess.run(
        [shell, "-c", policy + exercise], capture_output=True, check=True, timeout=10,
    )
    assert result.stdout == b"AAAABBBBAAA"


def test_guest_maps_nics_by_mac_and_keeps_http_source_unbound() -> None:
    source = GUEST.read_text(encoding="utf-8")
    assert "@MAC_A@" in source and "@MAC_B@" in source
    assert "ip route get 10.20.0.10" in source
    assert "%{local_ip}" in source
    assert "--interface" not in source
    assert "10.10.3.23" in source and "10.10.1.23" in source

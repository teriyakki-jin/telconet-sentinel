import shutil
import subprocess
from pathlib import Path

import pytest

GUEST = Path(__file__).parents[2] / "scenarios" / "neutron_service_guest.sh"


@pytest.mark.parametrize(
    ("ping_rc", "curl_rc", "stats", "payload", "expected"),
    [
        (0, 0, "1 200 0.001 0.010", "telconet-ready", "0 0 1 200 0.001 0.010 1"),
        (0, 0, "1 503 0.002 0.003", "starting", "0 0 1 503 0.002 0.003 0"),
        (1, 28, "0 000 0.000 1.001", "", "1 28 0 000 0.000 1.001 0"),
    ],
)
def test_serial_service_probe(
    ping_rc: int,
    curl_rc: int,
    stats: str,
    payload: str,
    expected: str,
) -> None:
    source = GUEST.read_text().replace("exec </dev/ttyS0 >/dev/ttyS0 2>&1", ":")
    shell = shutil.which("sh")
    if not shell and (git := shutil.which("git")):
        shell = shutil.which(str(Path(git).parents[1] / "bin" / "sh.exe"))
    if not shell:
        pytest.skip("requires a POSIX shell")
    stubs = f"""
        stty() {{ :; }}
        ip() {{ :; }}
        ping() {{ return {ping_rc}; }}
        curl() {{
            while [ "$1" != "-o" ]; do shift; done
            printf '%s' '{payload}' > "$2"
            printf '%s' '{stats}'
            return {curl_rc}
        }}
    """
    result = subprocess.run(
        [shell, "-c", stubs + source],
        input=b"TELCONET_HTTP bad\nTELCONET_HTTP aabbccddeeff0011\n",
        capture_output=True,
        check=True,
        timeout=10,
    )
    assert result.stdout.decode().splitlines() == [
        "TELCONET_HTTP_READY",
        f"TELCONET_HTTP_RESULT aabbccddeeff0011 {expected}",
    ]

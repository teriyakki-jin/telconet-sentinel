"""Exercise the config-drive probe with a fake NIC and no network access."""

import shutil
import subprocess
from pathlib import Path

import pytest

GUEST = Path(__file__).parents[2] / "scenarios" / "neutron_guest.sh"


def test_guest_accepts_only_probes_and_restores_its_route() -> None:
    shell = shutil.which("sh")
    if not shell:
        git = shutil.which("git")
        if git:
            shell = shutil.which(str(Path(git).parents[1] / "bin" / "sh.exe"))
    if not shell:
        pytest.skip("requires a POSIX shell")
    source = GUEST.read_text().replace("exec </dev/ttyS0 >/dev/ttyS0 2>&1", ":")
    fake_network = """
        stty() { :; }
        ip() {
            case "$1 $2" in
                'route replace') has_route=1 ;;
                'route del') has_route=0 ;;
                'route show') if [ "$has_route" = 1 ]; then
                    echo '10.20.0.0/24 via 10.10.1.1 dev eth0 src 10.10.1.21'
                fi ;;
                'link set'|'addr replace') : ;;
                *) exit 2 ;;
            esac
        }
        ping() {
            for address do :; done
            [ "$address" = 10.10.1.1 ] || [ "$has_route" = 1 ]
        }
    """
    nonce = "12345678abcdef01"
    commands = "".join(
        f"TELCONET_PROBE {nonce} {action}\n" for action in ["normal", "invalid", "omit", "normal"]
    )
    result = subprocess.run(
        [shell, "-c", fake_network + source],
        input=commands.encode("ascii"), capture_output=True, timeout=5, check=True,
    )
    lines = [
        line for line in result.stdout.decode().splitlines() if line.startswith("TELCONET_RESULT")
    ]
    assert lines == [
        f"TELCONET_RESULT {nonce} present ok ok present",
        f"TELCONET_RESULT {nonce} absent ok fail present",
        f"TELCONET_RESULT {nonce} present ok ok present",
    ]


def test_guest_is_a_dedicated_serial_probe() -> None:
    source = GUEST.read_text()
    assert "exec </dev/ttyS0 >/dev/ttyS0 2>&1" in source
    assert "10.10.1.21/24" in source
    assert "10.20.0.0/24" in source
    assert "10.10.1.1" in source

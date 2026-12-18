import sys
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from telconet_sentinel import neutron_console
from telconet_sentinel.neutron_failover import ExperimentError

SERVER = "7085f142-50da-4b9d-a673-122d1a67f355"
NONCE = "01b901b901b901b9"
RESULT = f"TELCONET_RESULT {NONCE} present ok ok present"


@pytest.fixture
def console(monkeypatch: pytest.MonkeyPatch) -> Mock:
    tty = Mock()
    tty.openpty.return_value = (8, 9)
    tty.environ = {}
    tty.write.side_effect = lambda _fd, data: len(data)
    tty.select.return_value = ([8], [], [])
    tty.terminal.ICANON = 2
    tty.terminal.tcgetattr.return_value = [0, 0, 0, 0]
    monkeypatch.setitem(sys.modules, "termios", tty.terminal)
    monkeypatch.setattr(neutron_console, "os", tty)
    monkeypatch.setattr(neutron_console, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(neutron_console.select, "select", tty.select)
    monkeypatch.setattr(neutron_console.secrets, "token_hex", lambda count: NONCE)
    monkeypatch.setattr(neutron_console.subprocess, "Popen", tty.popen)
    return tty


@pytest.mark.parametrize("omit_route", [True, False])
def test_probe_waits_for_ready_and_matches_only_its_result(console: Mock, omit_route: bool) -> None:
    console.read.side_effect = [
        b"Escape char",
        b"acter is ^]\r\n",
        b"TELCONET_RESULT 0000000000000000 present ok fail present\r\n",
        f"{RESULT} extra\nspoof {RESULT}\r\nTELCONET_RES".encode(),
        f"ULT {NONCE} present ok ok present\r\r\n".encode(),
    ]
    result = neutron_console.probe_console(SERVER, ("sudo", "-n"), omit_route=omit_route)

    assert result == RESULT
    args = console.popen.call_args.args[0]
    assert tuple(args) == ("sudo", "-n", "virsh", "--connect", "qemu:///system", "console", SERVER)
    mode = "omit" if omit_route else "normal"
    assert console.write.call_args_list == [
        call(8, f"TELCONET_PROBE {NONCE} {mode}\n".encode()),
        call(8, b"\x1d"),
    ]
    assert console.popen.call_args.kwargs["env"]["LC_ALL"] == "C"
    assert sorted(c.args[0] for c in console.close.call_args_list) == [8, 9]


def test_timeout_does_not_turn_missing_console_evidence_into_failed_ping(console: Mock) -> None:
    console.read.side_effect = [b"Escape character is ^]\n", b"private console output\n"]
    console.select.side_effect = [([8], [], []), ([8], [], []), ([], [], [])]
    with pytest.raises(ExperimentError, match="timed out") as failure:
        neutron_console.probe_console(SERVER, ())
    assert "private" not in str(failure.value)
    assert console.write.call_args == call(8, b"\x1d")


def test_control_vm_can_have_a_longer_serial_deadline(console: Mock) -> None:
    line = f"TELCONET_HTTP_RESULT {NONCE} 0 0 1 200 0.1 0.2 1"
    console.read.side_effect = [b"Escape character is ^]\n", f"{line}\n".encode()]
    assert neutron_console.probe_console(SERVER, (), service=True, timeout=90) == line
    assert 80 < console.select.call_args_list[0].args[3] <= 90


def test_unavailable_console_never_receives_a_request(console: Mock) -> None:
    console.read.side_effect = [b"unexpected console\n", b""]
    with pytest.raises(ExperimentError, match="console"):
        neutron_console.probe_console(SERVER, ())
    assert not any(b"TELCONET_PROBE" in c.args[1] for c in console.write.call_args_list)


def test_waits_for_virsh_terminal_to_accept_input(console: Mock) -> None:
    console.read.side_effect = [b"Escape character is ^]\n", f"{RESULT}\n".encode()]
    console.terminal.tcgetattr.side_effect = [[0, 0, 0, 2], [0, 0, 0, 0]]
    assert neutron_console.probe_console(SERVER, ()) == RESULT
    assert console.terminal.tcgetattr.call_count == 2


@pytest.mark.parametrize(
    ("server", "sudo"),
    [("--force", ()), (SERVER.upper(), ()), (SERVER, ("sudo", "anything"))],
)
def test_refuses_other_commands_before_pty_creation(
    console: Mock, server: str, sudo: tuple[str, ...]
) -> None:
    with pytest.raises(ExperimentError):
        neutron_console.probe_console(server, sudo)
    console.openpty.assert_not_called()

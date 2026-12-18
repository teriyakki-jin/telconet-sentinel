"""Read a single tagged network observation over the dedicated Nova VM's serial port."""

import os
import re
import secrets
import select
import subprocess
import sys
from contextlib import ExitStack, suppress
from time import monotonic, sleep
from uuid import UUID

from .neutron_failover import ExperimentError


def _wait_for_raw_input(master: int, deadline: float) -> None:
    # virsh prints its banner before switching to raw mode and flushing pending input.
    if sys.platform != "linux":
        raise ExperimentError("the Nova console requires Linux")
    import termios

    try:
        while termios.tcgetattr(master)[3] & termios.ICANON:
            if monotonic() >= deadline:
                raise ExperimentError("Nova console terminal setup timed out")
            sleep(0.02)
    except termios.error as exc:
        raise ExperimentError("could not inspect the Nova console terminal") from exc


def _exchange(
    master: int, omit_route: bool, *, service: bool = False, dual: bool = False,
    timeout: float = 30,
) -> str:
    nonce = secrets.token_hex(8)
    if dual:
        request = f"TELCONET_DUAL {nonce}\n".encode("ascii")
        response = re.compile(f"TELCONET_DUAL_RESULT {nonce} ".encode() + rb"[0-9.AB: ]{12,128}")
    elif service:
        request = f"TELCONET_HTTP {nonce}\n".encode("ascii")
        response = re.compile(f"TELCONET_HTTP_RESULT {nonce} ".encode() + rb"[0-9. ]{12,90}")
    else:
        mode = "omit" if omit_route else "normal"
        request = f"TELCONET_PROBE {nonce} {mode}\n".encode("ascii")
        response = re.compile(
            f"TELCONET_RESULT {nonce} ".encode("ascii")
            + rb"(present|absent) (ok|fail) (ok|fail) (present|absent)"
        )
    deadline = monotonic() + timeout
    pending = b""
    sent = False
    while True:
        remaining = deadline - monotonic()
        if remaining <= 0 or not select.select([master], [], [], remaining)[0]:
            raise ExperimentError("Nova console probe timed out")
        chunk = os.read(master, 4096)
        if not chunk:
            raise ExperimentError("Nova console closed before the probe completed")
        pending += chunk
        if len(pending) > 65536:
            raise ExperimentError("unexpectedly long Nova console line")
        while b"\n" in pending:
            line, pending = pending.split(b"\n", 1)
            line = line.rstrip(b"\r")
            if not sent and line.startswith(b"Escape character"):
                _wait_for_raw_input(master, deadline)
                if os.write(master, request) != len(request):
                    raise ExperimentError("incomplete Nova console request")
                sent = True
            elif sent and response.fullmatch(line):
                return line.decode("ascii")


def _disconnect(process: subprocess.Popen[bytes], master: int) -> None:
    # Ctrl-] detaches virsh without signalling or shutting down the guest.
    with suppress(OSError):
        os.write(master, b"\x1d")
    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=2)


def probe_console(
    server: str, sudo: tuple[str, ...], *, omit_route: bool = False, service: bool = False,
    dual: bool = False, timeout: float = 30,
) -> str:
    """Query the fixed probe protocol; unrelated serial output stays out of evidence."""
    if sys.platform != "linux" or sudo not in ((), ("sudo", "-n")):
        raise ExperimentError("the Nova console requires a local Linux compute host")
    try:
        if str(UUID(server)) != server:
            raise ValueError
    except ValueError as exc:
        raise ExperimentError("expected a canonical Nova server UUID") from exc

    command = (*sudo, "virsh", "--connect", "qemu:///system", "console", server)
    try:
        with ExitStack() as cleanup:
            master, slave = os.openpty()
            cleanup.callback(os.close, master)
            try:
                process = subprocess.Popen(
                    command,
                    stdin=slave,
                    stdout=slave,
                    stderr=slave,
                    env={**os.environ, "LC_ALL": "C"},
                    start_new_session=True,
                )
            finally:
                os.close(slave)
            cleanup.callback(_disconnect, process, master)
            return _exchange(master, omit_route, service=service, dual=dual, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ExperimentError("could not communicate with the local Nova console") from exc

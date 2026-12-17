#!/bin/sh
# Config-drive user data for the dedicated single-NIC CirrOS diagnosis VM.
set -eu
exec </dev/ttyS0 >/dev/ttyS0 2>&1
stty -echo
ip link set dev eth0 up
ip addr replace 10.10.1.21/24 dev eth0

restore_route() {
    ip route replace 10.20.0.0/24 via 10.10.1.1 dev eth0 src 10.10.1.21
}

route_state() {
    entry=$(ip route show 10.20.0.0/24) || exit 1
    case "$entry" in
        "10.20.0.0/24 via 10.10.1.1 dev eth0"*) echo present ;;
        "") echo absent ;;
        *) exit 1 ;;
    esac
}

probe_ping() {
    if ping -n -c 2 -i 1 -W 2 -I 10.10.1.21 "$1" >/dev/null 2>&1; then
        echo ok
    else
        echo fail
    fi
}

restore_route
command -v ping >/dev/null
echo TELCONET_DIAG_READY
while read -r tag nonce mode; do
    [ "$tag" = TELCONET_PROBE ] && [ "${#nonce}" -eq 16 ] || continue
    case "$nonce" in *[!0-9a-f]*) continue ;; esac
    case "$mode" in
        normal) ;;
        omit)
            [ "$(route_state)" = present ] || continue
            trap restore_route EXIT
            trap 'exit 1' HUP INT TERM
            ip route del 10.20.0.0/24 via 10.10.1.1 dev eth0
            ;;
        *) continue ;;
    esac
    observed=$(route_state)
    gateway=$(probe_ping 10.10.1.1)
    service=$(probe_ping 10.20.0.10)
    if [ "$mode" = omit ]; then
        restore_route
        trap - EXIT HUP INT TERM
    fi
    after=$(route_state)
    printf 'TELCONET_RESULT %s %s %s %s %s\n' "$nonce" "$observed" "$gateway" "$service" "$after"
done

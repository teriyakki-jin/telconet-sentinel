#!/bin/sh
# User data for the dedicated single-NIC CirrOS service probe.
set -eu
exec </dev/ttyS0 >/dev/ttyS0 2>&1
stty -echo
ip link set dev eth0 up
ip addr replace 10.10.1.22/24 dev eth0
ip route replace 10.20.0.0/24 via 10.10.1.1 dev eth0 src 10.10.1.22
command -v curl >/dev/null
command -v ping >/dev/null
body=$(mktemp)
trap 'rm -f "$body"' EXIT
echo TELCONET_HTTP_READY
while read -r tag nonce; do
    [ "$tag" = TELCONET_HTTP ] && [ "${#nonce}" -eq 16 ] || continue
    case "$nonce" in *[!0-9a-f]*) continue ;; esac
    ping -n -c 1 -W 2 -I 10.10.1.22 10.20.0.10 >/dev/null 2>&1 &
    ping_pid=$!
    : > "$body"
    curl_rc=0
    stats=$(curl -q -s --noproxy '*' --interface 10.10.1.22 --connect-timeout 2 \
        --max-time 3 -o "$body" -w '%{num_connects} %{http_code} %{time_connect} %{time_total}' \
        http://10.20.0.10:18080/healthz) || curl_rc=$?
    ping_rc=0
    wait "$ping_pid" || ping_rc=$?
    ready=0
    if [ "$(cat "$body")" = telconet-ready ]; then ready=1; fi
    printf 'TELCONET_HTTP_RESULT %s %s %s %s %s\n' "$nonce" "$ping_rc" "$curl_rc" "$stats" "$ready"
done

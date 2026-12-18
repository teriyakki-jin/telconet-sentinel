#!/bin/sh
# Config drive for a dedicated CirrOS VM. Fill both MAC placeholders before boot.
set -eu

select_path() {
    candidate=$active
    if [ "$1" = 1 ]; then
        candidate=A
    elif [ "$2" = 1 ]; then
        candidate=B
    fi
    if [ "$candidate" = "$active" ]; then
        streak=0
    else
        streak=$((streak + 1))
        if [ "$streak" -ge 2 ]; then
            active=$candidate
            streak=0
        fi
    fi
}

# Start guest setup
exec </dev/ttyS0 >/dev/ttyS0 2>&1
stty -echo
nic_a=
nic_b=
for entry in /sys/class/net/eth*; do
    case "$(cat "$entry/address")" in
        @MAC_A@) nic_a=${entry##*/} ;;
        @MAC_B@) nic_b=${entry##*/} ;;
    esac
done
[ -n "$nic_a" ] && [ -n "$nic_b" ] && [ "$nic_a" != "$nic_b" ] || exit 1
ip link set dev "$nic_a" up
ip link set dev "$nic_b" up
ip addr replace 10.10.1.23/24 dev "$nic_a"
ip addr replace 10.10.3.23/24 dev "$nic_b"
command -v ping >/dev/null
command -v curl >/dev/null
work=$(mktemp -d)

install_path() {
    if [ "$1" = A ]; then
        ip route replace 10.20.0.0/24 via 10.10.1.1 dev "$nic_a" src 10.10.1.23
    else
        ip route replace 10.20.0.0/24 via 10.10.3.1 dev "$nic_b" src 10.10.3.23
    fi
}

watch_gateways() {
    active=A
    streak=0
    seq=0
    changes=0
    while :; do
        a=0
        b=0
        if ping -n -c 1 -W 1 -I 10.10.1.23 10.10.1.1 >/dev/null 2>&1; then a=1; fi
        if ping -n -c 1 -W 1 -I 10.10.3.23 10.10.3.1 >/dev/null 2>&1; then b=1; fi
        old=$active
        select_path "$a" "$b"
        if [ "$active" != "$old" ]; then
            install_path "$active"
            changes=$((changes + 1))
        fi
        seq=$((seq + 1))
        printf '%s %s %s %s %s\n' "$seq" "$changes" "$a" "$b" "$active" > "$work/next"
        mv "$work/next" "$work/state"
        sleep 1
    done
}

install_path A
watch_gateways </dev/null &
watcher=$!
trap 'kill "$watcher" 2>/dev/null || true' EXIT
echo TELCONET_DUAL_READY
while read -r tag nonce; do
    [ "$tag" = TELCONET_DUAL ] && [ "${#nonce}" -eq 16 ] || continue
    case "$nonce" in *[!0-9a-f]*) continue ;; esac
    kill -0 "$watcher" || exit 1
    while [ ! -s "$work/state" ]; do sleep 1; done
    read -r seq changes a b selected < "$work/state"
    route=$(ip route get 10.20.0.10)
    case "$route" in
        *"via 10.10.1.1 dev $nic_a "*) actual=A ;;
        *"via 10.10.3.1 dev $nic_b "*) actual=B ;;
        *) actual=unknown ;;
    esac
    ping -n -c 1 -W 2 10.20.0.10 >/dev/null 2>&1 &
    ping_pid=$!
    : > "$work/body"
    curl_rc=0
    stats=$(curl -q -s --noproxy '*' --connect-timeout 2 --max-time 3 \
        -o "$work/body" -w '%{num_connects} %{http_code} %{local_ip}' \
        "http://10.20.0.10:18080/healthz?probe=$nonce") || curl_rc=$?
    ping_rc=0
    wait "$ping_pid" || ping_rc=$?
    ready=0
    if [ "$(cat "$work/body")" = telconet-ready ]; then ready=1; fi
    read -r end_seq end_changes rest < "$work/state"
    printf 'TELCONET_DUAL_RESULT %s %s %s %s %s %s %s %s %s %s %s %s\n' \
        "$nonce" "$seq" "$changes" "$a" "$b" "$selected" "$actual" "$ping_rc" \
        "$curl_rc" "$stats" "$ready" "$end_changes"
done

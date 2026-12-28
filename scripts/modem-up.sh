#!/bin/sh
# Bring up Unisoc UMS9230 integrated LTE modem (sprd_modem + sprd_sipc + rpmsg_wwan_*)
# and optionally establish a raw-IP LTE PDN data session on seth_lte0 (wwan0).
#
# Usage:
#   modem-up.sh boot                    # Load firmware/modules + start timesync & nvitem daemons
#   modem-up.sh status                  # Query SIM/reg/signal via AT on SIM 0 (/dev/wwan0at0)
#   modem-up.sh up <APN> [IP|IPV4V6]    # Power RF on (AT+SFUN=4), activate CID 1 + AT+CGDATA="M-IP",1
#   modem-up.sh down                    # Deactivate CID 1 & drop wwan0 route/IP
#   modem-up.sh stop                    # RF off (AT+SFUN=5), stop daemons & remoteproc
set -eu

CMD="${1:-boot}"
APN="${2:-}"
PROTO="${3:-IP}"
SIM_SLOT="${SIM_SLOT:-0}"
CID="${CID:-1}"
METRIC="${LTE_METRIC:-700}"
FW_DIR="${FW_DIR:-/lib/firmware/sprd}"
BIN_DIR="${BIN_DIR:-/usr/local/bin}"
RUN_DIR="/run/unisoc-modem"

if [ "$SIM_SLOT" = "1" ]; then
    AT_DEV="${AT_DEV:-/dev/wwan0at3}"
    SETH_NAME="${SETH_NAME:-seth_lte8}"
else
    AT_DEV="${AT_DEV:-/dev/wwan0at0}"
    SETH_NAME="${SETH_NAME:-seth_lte0}"
fi

NV_DEV="/dev/wwan0sprdnv0"
TIME_DEV="/dev/wwan0sprdtime0"

mkdir -p "$RUN_DIR"

find_wwan_netdev() {
    for n in /sys/class/net/wwan*; do
        [ -d "$n" ] || continue
        if readlink -f "$n/device" 2>/dev/null | grep -q "\.${SETH_NAME}\."; then
            basename "$n"
            return 0
        fi
        if [ "$(cat "$n/device/name" 2>/dev/null || true)" = "$SETH_NAME" ]; then
            basename "$n"
            return 0
        fi
    done
    return 1
}

find_bin() {
    name="$1"
    for p in "$BIN_DIR/$name" "$BIN_DIR/${name}.static" "/usr/bin/$name" "$(command -v "$name" 2>/dev/null || true)"; do
        [ -n "$p" ] && [ -x "$p" ] && echo "$p" && return 0
    done
    return 1
}

at_cmd() {
    # Send one AT command and print response (requires python3 for clean non-blocking WWAN char dev I/O)
    python3 - "$AT_DEV" "$1" "${2:-5}" << 'PY'
import os, select, sys, time
dev, cmd, timeout = sys.argv[1], sys.argv[2], float(sys.argv[3])
fd = os.open(dev, os.O_RDWR | os.O_NONBLOCK)
try:
    # Drain any stale URC bytes
    while select.select([fd], [], [], 0.05)[0]:
        try:
            if not os.read(fd, 4096):
                break
        except BlockingIOError:
            break
    os.write(fd, (cmd + "\r").encode())
    buf = b""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        r, _, _ = select.select([fd], [], [], max(0.05, deadline - time.monotonic()))
        if not r:
            continue
        try:
            chunk = os.read(fd, 4096)
        except BlockingIOError:
            continue
        if not chunk:
            break
        buf += chunk
        text = buf.decode("latin1", errors="replace")
        lines = [l.strip() for l in text.splitlines() if l.strip()]
        if any(l in ("OK", "ERROR") or l.startswith("+CME ERROR:") or l.startswith("+CMS ERROR:") or l == "CONNECT" for l in lines):
            break
    out = buf.decode("latin1", errors="replace").strip()
    print(out)
    if "ERROR" in out and "OK" not in out:
        sys.exit(2)
finally:
    os.close(fd)
PY
}

do_boot() {
    echo "[modem-up] Checking required LTE modem firmware in $FW_DIR ..."
    for f in l_modem.bin l_deltanv.bin l_fixnv.bin l_runtimenv.bin l_gdsp.bin l_ldsp.bin; do
        if [ ! -s "$FW_DIR/$f" ]; then
            echo "[modem-up] ERROR: missing $FW_DIR/$f" >&2
            exit 1
        fi
    done

    echo "[modem-up] Loading SIPC + WWAN + sprd_modem modules ..."
    modprobe sprd_sipc 2>/dev/null || true
    modprobe rpmsg_wwan_ctrl 2>/dev/null || true
    modprobe rpmsg_wwan_net 2>/dev/null || true
    modprobe sprd_modem

    echo "[modem-up] Waiting for modem remoteproc & WWAN ports ..."
    i=0
    while [ ! -e "$AT_DEV" ] || [ ! -e "$TIME_DEV" ] || [ ! -e "$NV_DEV" ]; do
        i=$((i + 1))
        if [ "$i" -ge 40 ]; then
            echo "[modem-up] ERROR: WWAN ports did not appear after 20s" >&2
            ls -la /dev/wwan* 2>&1 || true
            dmesg | tail -n 30 >&2
            exit 1
        fi
        sleep 0.5
    done

    # Start unisoc-timesync-daemon (prevents modem time-sync stalls/crashes)
    if ! pgrep -f "unisoc-timesync-daemon" >/dev/null 2>&1; then
        if TS_BIN="$(find_bin unisoc-timesync-daemon)"; then
            echo "[modem-up] Starting $TS_BIN $TIME_DEV"
            nohup "$TS_BIN" "$TIME_DEV" >"$RUN_DIR/timesync.log" 2>&1 &
            echo $! > "$RUN_DIR/timesync.pid"
        else
            echo "[modem-up] WARNING: unisoc-timesync-daemon not found in $BIN_DIR or /usr/bin" >&2
        fi
    fi

    # Start unisoc-nvitem-daemon (persists runtime NV writes to /lib/firmware/sprd/l_runtimenv.bin)
    if ! pgrep -f "unisoc-nvitem-daemon" >/dev/null 2>&1; then
        if NV_BIN="$(find_bin unisoc-nvitem-daemon)"; then
            echo "[modem-up] Starting $NV_BIN $NV_DEV"
            nohup "$NV_BIN" "$NV_DEV" >"$RUN_DIR/nvitem.log" 2>&1 &
            echo $! > "$RUN_DIR/nvitem.pid"
        else
            echo "[modem-up] WARNING: unisoc-nvitem-daemon not found in $BIN_DIR or /usr/bin" >&2
        fi
    fi

    sleep 1
    at_cmd "ATE0Q0V1" 5 >/dev/null || true
    at_cmd "AT+CMEE=1" 5 >/dev/null || true
    at_cmd "AT+CGPIAF=1" 5 >/dev/null || true
    at_cmd "AT+SMMSWAP=0" 5 >/dev/null || true

    NETDEV="$(find_wwan_netdev || echo '(not found)')"
    echo "[modem-up] Modem READY: AT=$AT_DEV NET=$NETDEV ($SETH_NAME)"
}

do_status() {
    [ -e "$AT_DEV" ] || { echo "[modem-up] $AT_DEV not present; run '$0 boot' first" >&2; exit 1; }
    for cmd in "AT+CPIN?" "AT+SFUN?" "AT+CEREG?" "AT+COPS?" "AT+CSQ" "AT+CGACT?" "AT+CGCONTRDP=$CID"; do
        echo ">>> $cmd"
        at_cmd "$cmd" 3 || true
    done
    NETDEV="$(find_wwan_netdev || true)"
    [ -n "$NETDEV" ] && ip -br addr show dev "$NETDEV" || true
}

do_up() {
    [ -n "$APN" ] || { echo "Usage: $0 up <APN> [IP|IPV4V6]" >&2; exit 1; }
    [ -e "$AT_DEV" ] || do_boot

    NETDEV="$(find_wwan_netdev)" || { echo "[modem-up] ERROR: no wwan netdev for $SETH_NAME" >&2; exit 1; }
    echo "[modem-up] Bringing RF online (AT+SFUN=4) on $AT_DEV ..."
    at_cmd "ATE0Q0V1" 5 >/dev/null
    at_cmd "AT+CMEE=1" 5 >/dev/null
    at_cmd "AT+CGPIAF=1" 5 >/dev/null
    at_cmd "AT+SFUN=4" 15

    echo "[modem-up] Waiting for LTE registration (CEREG 1 or 5) ..."
    reg_ok=0
    for _ in $(seq 1 30); do
        out="$(at_cmd "AT+CEREG?" 3 || true)"
        if echo "$out" | grep -qE '\+CEREG:\s*[0-9]+,(1|5)'; then
            echo "[modem-up] Registered: $(echo "$out" | grep '+CEREG:')"
            reg_ok=1
            break
        fi
        sleep 2
    done
    [ "$reg_ok" -eq 1 ] || { echo "[modem-up] ERROR: LTE registration timed out" >&2; exit 1; }

    echo "[modem-up] Configuring CID $CID: proto=$PROTO APN=$APN"
    at_cmd "AT+CGDCONT=$CID,\"$PROTO\",\"$APN\"" 5
    at_cmd "AT+CGPCO=0,\"\",\"\",$CID,0" 5 || true
    at_cmd "AT+CGACT=1,$CID" 15

    RDP="$(at_cmd "AT+CGCONTRDP=$CID" 5)"
    echo "$RDP"

    # Bind CID to raw-IP seth_lte* interface (Unisoc requires AT+CGDATA="M-IP",<cid>)
    echo "[modem-up] Binding CID $CID to $NETDEV ($SETH_NAME) via AT+CGDATA=\"M-IP\",$CID ..."
    at_cmd "AT+CGDATA=\"M-IP\",$CID" 10

    # Parse IPv4 address & DNS from +CGCONTRDP response (handles both quoted and unquoted CSV)
    eval "$(python3 - "$RDP" << 'PY'
import re, sys
txt = sys.argv[1]
ip = dns1 = dns2 = ""
for line in txt.splitlines():
    if "+CGCONTRDP:" not in line:
        continue
    body = line.split("+CGCONTRDP:", 1)[1].strip()
    parts = [p.strip().strip('"') for p in body.split(",")]
    # Format: <cid>,<bearer>,<apn>,<ip.mask>,<gw>,<dns1>,<dns2>,...
    if len(parts) >= 4:
        m = re.match(r'^(\d+\.\d+\.\d+\.\d+)', parts[3])
        if m:
            ip = m.group(1)
            if len(parts) >= 6 and re.match(r'^\d+\.\d+\.\d+\.\d+$', parts[5]):
                dns1 = parts[5]
            if len(parts) >= 7 and re.match(r'^\d+\.\d+\.\d+\.\d+$', parts[6]):
                dns2 = parts[6]
            break
print(f"LTE_IP='{ip}'")
print(f"LTE_DNS1='{dns1}'")
print(f"LTE_DNS2='{dns2}'")
PY
)"

    if [ -z "${LTE_IP:-}" ]; then
        echo "[modem-up] ERROR: could not parse IPv4 from +CGCONTRDP output" >&2
        exit 1
    fi

    ip link set dev "$NETDEV" up
    ip addr flush dev "$NETDEV" scope global 2>/dev/null || true
    ip addr add "${LTE_IP}/32" dev "$NETDEV"
    ip route replace default dev "$NETDEV" metric "$METRIC"

    echo "[modem-up] Data UP on $NETDEV: ip=$LTE_IP/32 metric=$METRIC dns1=${LTE_DNS1:-none} dns2=${LTE_DNS2:-none}"
    if [ -n "${LTE_DNS1:-}" ]; then
        printf "nameserver %s\n" "$LTE_DNS1" > "$RUN_DIR/resolv.conf"
        [ -n "${LTE_DNS2:-}" ] && printf "nameserver %s\n" "$LTE_DNS2" >> "$RUN_DIR/resolv.conf"
        echo "[modem-up] Saved carrier DNS to $RUN_DIR/resolv.conf (not overwriting /etc/resolv.conf)"
    fi
}

do_down() {
    NETDEV="$(find_wwan_netdev || true)"
    if [ -n "$NETDEV" ]; then
        ip route del default dev "$NETDEV" 2>/dev/null || true
        ip addr flush dev "$NETDEV" scope global 2>/dev/null || true
        ip link set dev "$NETDEV" down 2>/dev/null || true
    fi
    if [ -e "$AT_DEV" ]; then
        at_cmd "AT+CGACT=0,$CID" 5 || true
    fi
    echo "[modem-up] PDN CID $CID down"
}

do_stop() {
    do_down || true
    if [ -e "$AT_DEV" ]; then
        at_cmd "AT+SFUN=5" 10 || true
    fi
    for p in timesync nvitem; do
        if [ -f "$RUN_DIR/$p.pid" ]; then
            kill "$(cat "$RUN_DIR/$p.pid")" 2>/dev/null || true
            rm -f "$RUN_DIR/$p.pid"
        fi
    done
    for r in /sys/class/remoteproc/remoteproc*; do
        if [ "$(cat "$r/name" 2>/dev/null || true)" = "modem" ]; then
            echo stop > "$r/state" 2>/dev/null || true
        fi
    done
    echo "[modem-up] Modem stopped"
}

case "$CMD" in
    boot) do_boot ;;
    status) do_status ;;
    up) do_up ;;
    down) do_down ;;
    stop) do_stop ;;
    *)
        echo "Usage: $0 {boot|status|up <APN> [IP|IPV4V6]|down|stop}" >&2
        exit 1
        ;;
esac

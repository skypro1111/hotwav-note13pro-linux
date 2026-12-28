#!/bin/sh
# Bring up Unisoc UMS9230 WCN (WiFi sc23xx_sipc + optional Bluetooth btsprdsipc)
# on HOTWAV Note 13 Pro running mainline Linux 7.1-rc1.
#
# Usage:
#   wifi-up.sh [SSID] [PSK]          # Load WCN, bring up wlan0, optionally connect & DHCP
#   wifi-up.sh --load-only           # Only load WCN firmware & modules, set MAC, bring up wlan0
#   wifi-up.sh --bt                  # Also load btsprdsipc and bring up hci0
set -eu

FACTORY_WIFI_MAC="${WIFI_MAC:-02:00:68:77:13:00}"
FACTORY_BT_MAC="${BT_MAC:-02:00:68:77:13:01}"
FW_DIR="${FW_DIR:-/lib/firmware/sprd}"
IFACE="${WIFI_IFACE:-wlan0}"
WPA_CONF="${WPA_CONF:-/tmp/wpa_supplicant-${IFACE}.conf}"
ENABLE_BT=0
LOAD_ONLY=0
SSID=""
PSK=""

for arg in "$@"; do
    case "$arg" in
        --bt) ENABLE_BT=1 ;;
        --load-only) LOAD_ONLY=1 ;;
        -h|--help)
            sed -n '2,9p' "$0"
            exit 0
            ;;
        *)
            if [ -z "$SSID" ]; then
                SSID="$arg"
            elif [ -z "$PSK" ]; then
                PSK="$arg"
            fi
            ;;
    esac
done

echo "[wifi-up] Checking required firmware in $FW_DIR ..."
for f in wcnmodem.bin wifi_board_config.bin; do
    if [ ! -s "$FW_DIR/$f" ]; then
        echo "[wifi-up] ERROR: missing $FW_DIR/$f" >&2
        echo "[wifi-up] NOTE: mainline sc23xx_sipc requires BINARY wifi_board_config.bin (not .ini)!" >&2
        exit 1
    fi
done

if [ "$ENABLE_BT" -eq 1 ]; then
    for f in bt_config_pskey.bin bt_config_rf.bin; do
        if [ ! -s "$FW_DIR/$f" ]; then
            echo "[wifi-up] ERROR: missing $FW_DIR/$f (required by btsprdsipc)" >&2
            exit 1
        fi
    done
fi

echo "[wifi-up] Loading SIPC + WCN + WiFi kernel modules ..."
modprobe sprd_sipc 2>/dev/null || true
modprobe sc23xx_wlan 2>/dev/null || true
modprobe sc23xx_wlan_sipc 2>/dev/null || true
if [ "$ENABLE_BT" -eq 1 ]; then
    modprobe btsprdsipc 2>/dev/null || true
fi
modprobe sprd_wcn

# Wait for btwf remoteproc to auto-boot and sc23xx_sipc to register wlan0
echo "[wifi-up] Waiting for $IFACE ..."
i=0
while ! ip link show "$IFACE" >/dev/null 2>&1; do
    i=$((i + 1))
    if [ "$i" -ge 30 ]; then
        echo "[wifi-up] ERROR: $IFACE did not appear after 15s" >&2
        for r in /sys/class/remoteproc/remoteproc*; do
            [ -d "$r" ] && echo "  $(basename "$r"): name=$(cat "$r/name" 2>/dev/null) state=$(cat "$r/state" 2>/dev/null)" >&2
        done
        dmesg | tail -n 30 >&2
        exit 1
    fi
    sleep 0.5
done

# Ensure valid MAC address (fallback if U-Boot did not patch local-mac-address from prodnv)
CUR_MAC="$(cat "/sys/class/net/$IFACE/address" 2>/dev/null || true)"
if [ -z "$CUR_MAC" ] || [ "$CUR_MAC" = "00:00:00:00:00:00" ]; then
    echo "[wifi-up] $IFACE has zero MAC; setting factory MAC $FACTORY_WIFI_MAC"
    ip link set dev "$IFACE" down 2>/dev/null || true
    ip link set dev "$IFACE" address "$FACTORY_WIFI_MAC"
else
    echo "[wifi-up] $IFACE MAC: $CUR_MAC"
fi

ip link set dev "$IFACE" up
echo "[wifi-up] $IFACE is UP"

if [ "$ENABLE_BT" -eq 1 ]; then
    sleep 1
    if command -v btmgmt >/dev/null 2>&1; then
        # If hci0 is unconfigured because U-Boot did not patch local-bd-address, set factory BDADDR
        if btmgmt info 2>/dev/null | grep -q "00:00:00:00:00:00"; then
            echo "[wifi-up] Setting factory BT BDADDR $FACTORY_BT_MAC"
            btmgmt public-addr "$FACTORY_BT_MAC" || true
        fi
        btmgmt power on || true
    elif command -v hciconfig >/dev/null 2>&1; then
        hciconfig hci0 up || true
    fi
fi

if [ "$LOAD_ONLY" -eq 1 ] || [ -z "$SSID" ]; then
    iw dev "$IFACE" info 2>/dev/null || true
    exit 0
fi

echo "[wifi-up] Connecting $IFACE to SSID '$SSID' ..."
pkill -f "wpa_supplicant.*$IFACE" 2>/dev/null || true
sleep 0.3

if [ -n "$PSK" ]; then
    wpa_passphrase "$SSID" "$PSK" > "$WPA_CONF"
else
    cat > "$WPA_CONF" << EOF
network={
    ssid="$SSID"
    key_mgmt=NONE
}
EOF
fi
chmod 600 "$WPA_CONF"

wpa_supplicant -B -i "$IFACE" -c "$WPA_CONF" -D nl80211

echo "[wifi-up] Waiting for association ..."
i=0
while ! iw dev "$IFACE" link 2>/dev/null | grep -q "Connected to"; do
    i=$((i + 1))
    if [ "$i" -ge 30 ]; then
        echo "[wifi-up] ERROR: association timed out" >&2
        exit 1
    fi
    sleep 0.5
done
iw dev "$IFACE" link

echo "[wifi-up] Running DHCP on $IFACE ..."
if command -v udhcpc >/dev/null 2>&1; then
    udhcpc -i "$IFACE" -n -q -t 10
elif command -v dhclient >/dev/null 2>&1; then
    dhclient -1 "$IFACE"
elif command -v dhcpcd >/dev/null 2>&1; then
    dhcpcd -1 "$IFACE"
else
    echo "[wifi-up] WARNING: no DHCP client found (udhcpc/dhclient/dhcpcd)" >&2
fi

ip -br addr show dev "$IFACE"

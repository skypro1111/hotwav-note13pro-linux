#!/bin/bash
# Prepares /lib/firmware/sprd/ files from your own backed-up HOTWAV Note 13 Pro stock partitions & /odm/firmware blobs.
# Usage:
#   STOCK_BACKUP_DIR=/path/to/stock_backup ./scripts/prepare_firmware.sh
# Expected layout under $STOCK_BACKUP_DIR:
#   odm_firmware/{wcnmodem.bin,gnssmodem.bin,wifi_board_config.ini,bt_configure_pskey.ini,bt_configure_rf.ini}
#   partitions/{l_modem_a.img,l_deltanv_a.img,l_fixnv1_a.img,l_runtimenv1.img,l_gdsp_a.img,l_ldsp_a.img,pm_sys_a.img}
set -e
HERE="$(cd "$(dirname "$0")/.." && pwd)"
SRC="${STOCK_BACKUP_DIR:?Set STOCK_BACKUP_DIR to your stock device backup directory}"
OUT="$HERE/out/firmware/sprd"
mkdir -p "$OUT"

# WiFi/BT/GNSS (WCN)
cp "$SRC/odm_firmware/wcnmodem.bin" "$OUT/wcnmodem.bin"
cp "$SRC/odm_firmware/gnssmodem.bin" "$OUT/gnssmodem.bin"
cp "$SRC/odm_firmware/wifi_board_config.ini" "$OUT/wifi_board_config.ini"
cp "$SRC/odm_firmware/bt_configure_pskey.ini" "$OUT/bt_configure_pskey.ini"
cp "$SRC/odm_firmware/bt_configure_rf.ini" "$OUT/bt_configure_rf.ini"

# Convert text INI files to binary format required by mainline sc23xx / btsprdsipc
python3 "$HERE/tools/convert_ini.py" "$OUT/wifi_board_config.ini" "$OUT/wifi_board_config.bin"
python3 "$HERE/tools/convert_ini.py" "$OUT/bt_configure_pskey.ini" "$OUT/bt_config_pskey.bin"
python3 "$HERE/tools/convert_ini.py" "$OUT/bt_configure_rf.ini" "$OUT/bt_config_rf.bin"
python3 "$HERE/tools/convert_bootcode.py" "$OUT/pm_bootcode.bin" 2>/dev/null || true

# LTE modem + DSP + NV trimmed to exact MECP region sizes from l_modem_a header
# Strip 512-byte 'VN' partition header from fixnv and runtimenv
python3 - "$SRC/partitions" "$OUT" << 'EOF'
import sys, os
src, out = sys.argv[1], sys.argv[2]
specs = [
    ("l_modem_a.img",    "l_modem.bin",     0,     0x1380000),
    ("l_deltanv_a.img",  "l_deltanv.bin",   0,     0x20000),
    ("l_fixnv1_a.img",   "l_fixnv.bin",     0x200, 0x100000),
    ("l_runtimenv1.img", "l_runtimenv.bin", 0x200, 0x120000),
    ("l_gdsp_a.img",     "l_gdsp.bin",      0,     0x440000),
    ("l_ldsp_a.img",     "l_ldsp.bin",      0,     0xb00000),
    ("pm_sys_a.img",     "pm_sys.bin",      0,     0xf0000),
]
for sfn, dfn, off, sz in specs:
    with open(os.path.join(src, sfn), "rb") as f:
        f.seek(off)
        data = f.read(sz)
    with open(os.path.join(out, dfn), "wb") as f:
        f.write(data)
    print(f"  {dfn:18s} <- {sfn} (+0x{off:x}, {len(data)} bytes)")
EOF

ls -lh "$OUT/"

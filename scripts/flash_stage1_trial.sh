#!/bin/bash
# Flashes fixed Stage 1 images (boot_b + blackbox) from rooted Stock Android (slot _a)
# and sets trial BCB (slot _b tries=2, successful=0; slot _a stays fallback successful=1).
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"

echo "=== 1. Collect any pstore / uboot_log from previous attempt ==="
mkdir -p "$HERE/logs"
TS=$(date +%Y%m%d_%H%M%S)
adb shell 'su -c "ls -la /sys/fs/pstore/ 2>/dev/null; cat /sys/fs/pstore/* 2>/dev/null"' > "$HERE/logs/pstore_${TS}.log" || true
adb shell 'su -c "strings /dev/block/by-name/uboot_log 2>/dev/null | tail -n 120"' > "$HERE/logs/uboot_log_${TS}.log" || true
echo "Saved logs to hotwav_mainline/logs/*_${TS}.log"

echo "=== 2. Push & flash fixed boot_b + blackbox + trial BCB ==="
adb push "$HERE/out/u-boot-hotwav.boot.img" /data/local/tmp/u-boot-hotwav.boot.img
adb push "$HERE/out/blackbox_stage1.img" /data/local/tmp/blackbox_stage1.img
adb push "$HERE/out/bcb_trial_b.bin" /data/local/tmp/bcb_trial_b.bin

adb shell 'su -c "
umount /blackbox 2>/dev/null || umount -l /blackbox 2>/dev/null || true
dd if=/data/local/tmp/blackbox_stage1.img of=/dev/block/by-name/blackbox bs=1048576 conv=fsync
dd if=/data/local/tmp/u-boot-hotwav.boot.img of=/dev/block/by-name/boot_b bs=4096 conv=fsync
dd if=/data/local/tmp/bcb_trial_b.bin of=/dev/block/by-name/misc bs=1 seek=2048 count=32 conv=fsync
sync
"'
echo "=== 3. Rebooting into Stage 1 v2 ==="
adb reboot

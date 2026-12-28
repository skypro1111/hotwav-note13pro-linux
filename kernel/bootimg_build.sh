#!/bin/bash
# Packages:
#   1) out/u-boot-hotwav.boot.img   -> Android boot v4 image carrying chainloadable mainline U-Boot
#                                      (non-empty dummy ramdisk so stock uboot_a accepts v4 header!)
#   2) out/srv/boot-ram.img         -> Android boot v2 image carrying Linux 7.1-rc1 + initramfs + DTB
#                                      (for booting inside chainloaded mainline U-Boot via fastboot boot)
set -e
HERE="$(cd "$(dirname "$0")/.." && pwd)"
mkdir -p "$HERE/out/srv"

docker run --rm --cpus=4 --platform linux/arm64 -v "$HERE/out":/o debian:trixie-slim bash -c '
set -e
apt-get -qq update >/dev/null
apt-get -qq install -y mkbootimg cpio gzip >/dev/null 2>&1

# Create minimal non-empty dummy ramdisk (required by stock Spreadtrum uboot_a for header v4!)
mkdir -p /tmp/empty_rd
(cd /tmp/empty_rd && echo dummy > .dummy && find . | cpio -o -H newc 2>/dev/null | gzip -9 > /tmp/dummy_rd.cpio.gz)

# 1. Chainloadable mainline U-Boot as Android boot v4 image (matches stock boot_a.bin format)
if [ -f /o/u-boot-hotwav.bin ]; then
  mkbootimg --header_version 4 \
    --kernel /o/u-boot-hotwav.bin \
    --ramdisk /tmp/dummy_rd.cpio.gz \
    --os_version 13.0.0 --os_patch_level 2024-01 \
    -o /o/u-boot-hotwav.boot.img
  ls -lh /o/u-boot-hotwav.boot.img
fi

# 2. Direct Linux RAM-boot image (for chainloaded mainline U-Boot fastboot boot)
if [ -f /o/srv/Image.gz ] && [ -f /o/initramfs.cpio.gz ] && [ -f /o/srv/ums9230-hotwav-note13pro.dtb ]; then
  mkbootimg --header_version 2 \
    --kernel /o/srv/Image.gz \
    --ramdisk /o/initramfs.cpio.gz \
    --dtb /o/srv/ums9230-hotwav-note13pro.dtb \
    --base 0x00000000 --kernel_offset 0x80080000 --ramdisk_offset 0xa0000000 \
    --tags_offset 0x00000100 --dtb_offset 0x9df00000 --pagesize 4096 \
    --cmdline "console=tty0 console=ttyS1,115200n8 earlycon loglevel=7 panic=10 clk_ignore_unused pd_ignore_unused" \
    -o /o/srv/boot-ram.img
  ls -lh /o/srv/boot-ram.img
fi
'

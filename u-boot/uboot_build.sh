#!/bin/bash
# Offline build of chainloadable mainline U-Boot for HOTWAV Note 13 Pro
# Includes 60s AP hardware watchdog failsafe, 64 MiB SYS_BOOTM_LEN, UFS/microSD bootflow + blackbox fallback + reset.
set -e
HERE="$(cd "$(dirname "$0")/.." && pwd)"
mkdir -p "$HERE/out"

cp "$HERE/dts/ums9230-hotwav-note13pro-uboot.dts" "$HERE/src/u-boot/arch/arm/dts/ums9230-hotwav-note13pro.dts"

sed 's/ums9230-reeder-s19mps/ums9230-hotwav-note13pro/g' \
  "$HERE/src/u-boot/configs/reeder-s19mps_defconfig" \
  | grep -v '^# CONFIG_ANDROID_BOOT_IMAGE' \
  | grep -v '^# CONFIG_CMD_UNZIP' \
  | grep -v '^CONFIG_SYS_BOOTM_LEN=' \
  > "$HERE/src/u-boot/configs/hotwav-note13pro_defconfig"

cat >> "$HERE/src/u-boot/configs/hotwav-note13pro_defconfig" << 'EOF'
CONFIG_SYS_BOOTM_LEN=0x4000000
CONFIG_ANDROID_BOOT_IMAGE=y
CONFIG_FASTBOOT_OEM_RUN=y
CONFIG_USB_GADGET_VENDOR_NUM=0x18d1
CONFIG_USB_GADGET_PRODUCT_NUM=0xd00d
CONFIG_CMD_UNZIP=y
CONFIG_CMD_BOOTI=y
CONFIG_ARM_PSCI_FW=y
CONFIG_SYSRESET_PSCI=y
EOF

ENV_FILE="$HERE/src/u-boot/board/unisoc/ums9230/ums9230.env"
[ -f "${ENV_FILE}.orig" ] || cp "$ENV_FILE" "${ENV_FILE}.orig"
cat > "$ENV_FILE" << 'EOF'
preboot=
 sspi 0 00;
 ufs init;
 scsi scan;
 load scsi 0#prodnv 0xc0000000 /btmac.txt 0x11;
 mw.b 0xc0000011 0;
 setexpr.s bdaddr *0xc0000000;
 load scsi 0#prodnv 0xc0000000 /wifimac.txt 0x11;
 mw.b 0xc0000011 0;
 setexpr.s wifiaddr *0xc0000000
bootcmd=bootflow scan -lb mmc; bootflow scan -lb scsi; run fallback_blackbox; reset
fallback_blackbox=if load scsi 0#blackbox ${kernel_addr_r} /Image.gz; then if load scsi 0#blackbox ${fdt_addr_r} /ums9230-hotwav-note13pro.dtb; then if load scsi 0#blackbox ${ramdisk_addr_r} /initramfs.cpio.gz; then booti ${kernel_addr_r} ${ramdisk_addr_r}:${filesize} ${fdt_addr_r}; fi; fi; fi
fdt_addr_r=0x9df00000
kernel_addr_r=0x80080000
kernel_comp_addr_r=0xc0000000
kernel_comp_size=0x10000000
ramdisk_addr_r=0xa0000000
bootargs=console=tty0 console=ttyS1,115200n8 earlycon loglevel=7 panic=10 clk_ignore_unused pd_ignore_unused
stdout=vidconsole
stderr=vidconsole
EOF

docker run --rm --cpus=4 --platform linux/arm64 \
  -v "$HERE/src/u-boot":/uboot \
  -v ums9230_src:/src \
  -v "$HERE/out":/out \
  mt6768-radio-build bash -c '
set -e
O=/src/out/uboot-hotwav
mkdir -p "$O"
make -C /uboot O="$O" hotwav-note13pro_defconfig >/dev/null
make -C /uboot O="$O" -j4 2>&1 | tail -n 25
cp "$O/u-boot.bin" /out/u-boot-hotwav.bin
cp "$O/u-boot.dtb" /out/u-boot-hotwav.dtb
ls -lh /out/u-boot-hotwav.bin /out/u-boot-hotwav.dtb
'

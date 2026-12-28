#!/bin/bash
# Offline build of mainline Linux 7.1-rc1 server kernel + HOTWAV Note 13 Pro DTB + modules
set -e
HERE="$(cd "$(dirname "$0")/.." && pwd)"
mkdir -p "$HERE/out/srv"

docker run --rm --cpus=4 --platform linux/arm64 \
  -v ums9230_src:/src \
  -v "$HERE":/proj \
  mt6768-radio-build bash -c '
set -e
cd /src/linux-ums9230
cp /proj/dts/ums9230-hotwav-note13pro.dts arch/arm64/boot/dts/sprd/ums9230-hotwav-note13pro.dts
grep -q "ums9230-hotwav-note13pro.dtb" arch/arm64/boot/dts/sprd/Makefile || \
  sed -i "s/ums9230-reeder-s19mps.dtb/ums9230-reeder-s19mps.dtb \\\\\n\t\t\tums9230-hotwav-note13pro.dtb/" arch/arm64/boot/dts/sprd/Makefile

O=/src/out/linux-srv
mkdir -p "$O"
make O="$O" ARCH=arm64 defconfig >/dev/null
ARCH=arm64 scripts/kconfig/merge_config.sh -m -O "$O" "$O/.config" /proj/kernel/ums9230_server.config >/dev/null
make O="$O" ARCH=arm64 olddefconfig >/dev/null

echo "=== Check key requested options ==="
for opt in CONFIG_SCSI_UFS_SPRD CONFIG_MMC_SDHCI_SPRD CONFIG_USB_MUSB_SPRD CONFIG_SC23XX_SIPC CONFIG_BT_SPRDSIPC CONFIG_SPRD_MODEM_REMOTEPROC CONFIG_SPRD_WCN_REMOTEPROC CONFIG_RPMSG_SPRD_SIPC CONFIG_RPMSG_WWAN_NET CONFIG_RPMSG_WWAN_CTRL CONFIG_FUEL_GAUGE_SC27XX CONFIG_REGULATOR_SC2730 CONFIG_KVM CONFIG_OVERLAY_FS CONFIG_DRM_SIMPLEDRM; do
  grep -E "^${opt}=" "$O/.config" || echo "  MISSING: $opt"
done

make O="$O" ARCH=arm64 -j"$(nproc)" Image Image.gz modules sprd/ums9230-hotwav-note13pro.dtb 2>&1 | grep -E "warning:|error:|Error|^  LD|^  OBJCOPY|^  DTC|^  GZIP" | tail -n 50

rm -rf /src/out/modules-srv
make O="$O" ARCH=arm64 INSTALL_MOD_PATH=/src/out/modules-srv modules_install >/dev/null
if [ -d /proj/drivers/sprd_trusty_kbc ]; then
  echo "=== Building out-of-tree sprd_trusty_kbc.ko ==="
  make -C "$O" M=/proj/drivers/sprd_trusty_kbc ARCH=arm64 modules
  make -C "$O" M=/proj/drivers/sprd_trusty_kbc ARCH=arm64 INSTALL_MOD_PATH=/src/out/modules-srv modules_install >/dev/null
  mkdir -p /proj/out/modules
  cp /proj/drivers/sprd_trusty_kbc/sprd_trusty_kbc.ko /proj/out/modules/
fi
cp "$O/arch/arm64/boot/Image" /proj/out/srv/Image
cp "$O/arch/arm64/boot/Image.gz" /proj/out/srv/Image.gz
cp "$O/arch/arm64/boot/dts/sprd/ums9230-hotwav-note13pro.dtb" /proj/out/srv/ums9230-hotwav-note13pro.dtb
cp "$O/.config" /proj/out/srv/config
cat "$O/include/config/kernel.release" > /proj/out/srv/kernel.release
echo "=== Kernel release: $(cat /proj/out/srv/kernel.release) ==="
ls -lh /proj/out/srv/
'

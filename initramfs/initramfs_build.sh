#!/bin/bash
# Builds hotwav_mainline/out/initramfs.cpio.gz: compact Alpine 3.19 aarch64 RAM rescue rootfs
# with USB NCM+ACM gadget, Dropbear SSH, i2c-tools, iw/wpa_supplicant, WCN firmware, and HOTWAV modules.
set -e
HERE="$(cd "$(dirname "$0")/.." && pwd)"
mkdir -p "$HERE/out"

SSH_PUB=""
for k in "$HERE/rootfs/secrets/authorized_keys" "$HOME/.ssh/id_ed25519.pub" "$HOME/.ssh/id_rsa.pub"; do
  [ -f "$k" ] && SSH_PUB="$SSH_PUB$(cat "$k")"$'\n'
done

docker run --rm --cpus=4 --platform linux/arm64 \
  -e SSH_PUB="$SSH_PUB" \
  -v "$HERE":/proj \
  -v ums9230_src:/src:ro \
  alpine:3.19 sh -c '
set -e
RF=/tmp/rootfs; mkdir -p "$RF"
apk -q --root "$RF" --initdb --keys-dir /etc/apk/keys --repositories-file /etc/apk/repositories \
    add alpine-baselayout busybox busybox-extras iproute2 iw wpa_supplicant dropbear dropbear-scp i2c-tools util-linux kmod binutils
cp -a /proj/initramfs/. "$RF/"
ln -sf /bin/busybox "$RF/sbin/init"
mkdir -p "$RF/lib/firmware/sprd" "$RF/root/.ssh" "$RF/lib/modules"
# Put WCN + pmsys binary firmware in initramfs (keep initramfs compact; LTE 38MB blobs sit in out/firmware/sprd/ for Debian/SSH)
cp /proj/out/firmware/sprd/wcnmodem.bin \
   /proj/out/firmware/sprd/gnssmodem.bin \
   /proj/out/firmware/sprd/wifi_board_config.bin \
   /proj/out/firmware/sprd/bt_config_pskey.bin \
   /proj/out/firmware/sprd/bt_config_rf.bin \
   /proj/out/firmware/sprd/pm_bootcode.bin \
   /proj/out/firmware/sprd/pm_sys.bin \
   "$RF/lib/firmware/sprd/"
# Also copy static unisoc daemons & helper scripts
cp /proj/out/bin/unisoc-timesync-daemon.static "$RF/usr/local/bin/unisoc-timesync-daemon" 2>/dev/null || true
cp /proj/out/bin/unisoc-nvitem-daemon.static "$RF/usr/local/bin/unisoc-nvitem-daemon" 2>/dev/null || true
cp /proj/scripts/wifi-up.sh /proj/scripts/modem-up.sh "$RF/usr/local/bin/" 2>/dev/null || true
mkdir -p "$RF/usr/local/sbin"
cp /proj/rootfs/overlay/usr/local/sbin/switch-slot "$RF/usr/local/sbin/switch-slot" 2>/dev/null || true
chmod +x "$RF/usr/local/bin/"* "$RF/usr/local/sbin/"* 2>/dev/null || true

KREL=$(cat /proj/out/srv/kernel.release)
MSRC="/src/out/modules-srv/lib/modules/$KREL"
MDST="$RF/lib/modules/$KREL"
mkdir -p "$MDST/kernel"
cp "$MSRC/modules.order" "$MSRC/modules.builtin" "$MSRC/modules.builtin.modinfo" "$MDST/" 2>/dev/null || true

# Copy only relevant module subtrees for HOTWAV hardware & networking
for sub in \
  kernel/drivers/remoteproc \
  kernel/drivers/rpmsg \
  kernel/drivers/net/wwan \
  kernel/drivers/net/wireless/unisoc \
  kernel/drivers/bluetooth \
  kernel/drivers/gnss \
  kernel/drivers/nfc \
  kernel/drivers/iio/common/sprd_shub \
  kernel/drivers/iio/accel/sprd_shub_accel.ko \
  kernel/drivers/iio/gyro/sprd_shub_gyro.ko \
  kernel/drivers/iio/light/sprd_shub_light.ko \
  kernel/drivers/iio/magnetometer/sprd_shub_compass.ko \
  kernel/drivers/iio/magnetometer/sprd_shub_magn.ko \
  kernel/drivers/iio/proximity/sprd_shub_proximity.ko \
  kernel/drivers/usb/gadget \
  kernel/drivers/usb/serial \
  kernel/net/wireless \
  kernel/net/mac80211 \
  kernel/net/rfkill \
  kernel/net/bluetooth \
  kernel/net/nfc \
  kernel/crypto \
  kernel/lib/crc* \
  ; do
  if [ -e "$MSRC/$sub" ]; then
    mkdir -p "$(dirname "$MDST/$sub")"
    cp -a "$MSRC/$sub" "$MDST/$sub"
  fi
done
# Strip debug symbols from copied .ko files to keep initramfs tiny
find "$MDST" -name "*.ko" -exec strip --strip-debug {} + 2>/dev/null || true
depmod -b "$RF" "$KREL" 2>/dev/null || true

printf "%s" "$SSH_PUB" > "$RF/root/.ssh/authorized_keys"
chmod 700 "$RF/root/.ssh" && chmod 600 "$RF/root/.ssh/authorized_keys"
sed -i "s#^root:[^:]*:#root::#" "$RF/etc/shadow"
cd "$RF" && find . | cpio -o -H newc 2>/dev/null | gzip -9 > /proj/out/initramfs.cpio.gz
ls -lh /proj/out/initramfs.cpio.gz
'

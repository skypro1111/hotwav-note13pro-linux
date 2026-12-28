#!/bin/bash
# Builds hotwav_mainline/out/rootfs.img: Debian 13 (Trixie) arm64 headless server rootfs
# for HOTWAV Note 13 Pro (Unisoc T606 / UMS9230, 8 GB RAM, 256 GB UFS).
#
#   base      mmdebstrap trixie arm64: systemd, ssh, WiFi, Docker, QEMU/KVM, ModemManager, server tools
#   overlay   rootfs/overlay (USB NCM+ACM rescue 172.16.42.1 + ttyGS0, WiFi static MAC, hwstat,
#                             watchdog, zram 4G, switch-slot, boot-confirm)
#   secrets   rootfs/secrets (authorized_keys from ~/.ssh/id_ed25519.pub or id_rsa.pub,
#                             wpa_supplicant-wlan0.conf, optional ttyGS0 root password)
#   modules   in-tree modules staged by kernel_build.sh in ums9230_src:/src/out/modules-srv
#   firmware  out/firmware/sprd/* (WCN + trimmed LTE modem/DSP/NV from prepare_firmware.sh)
#
# Output: out/rootfs.img (default 4G ext4, label hotwav-root, auto-grows to partition on first boot).
# Override image size with IMG_SIZE=6G ./rootfs_build.sh
# Disable Docker preinstall for a slimmer image with WITH_DOCKER=0 ./rootfs_build.sh
set -euo pipefail
HERE="$(cd "$(dirname "$0")/.." && pwd)"
IMG_SIZE="${IMG_SIZE:-4G}"
WITH_DOCKER="${WITH_DOCKER:-1}"
mkdir -p "$HERE/out" "$HERE/rootfs/secrets"
chmod 700 "$HERE/rootfs/secrets"

# Refresh authorized_keys from host SSH public keys if available
AUTH_KEYS="$HERE/rootfs/secrets/authorized_keys"
if [ ! -s "$AUTH_KEYS" ]; then
  : > "$AUTH_KEYS"
  for k in "$HOME/.ssh/id_ed25519.pub" "$HOME/.ssh/id_rsa.pub"; do
    [ -f "$k" ] && cat "$k" >> "$AUTH_KEYS"
  done
  chmod 600 "$AUTH_KEYS"
fi
[ -s "$AUTH_KEYS" ] || { echo "ERROR: $AUTH_KEYS is empty (copy rootfs/secrets.example/authorized_keys and add your SSH public key)"; exit 1; }

# Prepare firmware blobs if not already staged
if [ ! -f "$HERE/out/firmware/sprd/wcnmodem.bin" ]; then
  echo "Staging /lib/firmware/sprd/ via scripts/prepare_firmware.sh..."
  "$HERE/scripts/prepare_firmware.sh"
fi

EXTRA_PKGS=""
if [ "$WITH_DOCKER" = "1" ]; then
  EXTRA_PKGS=",docker.io,docker-cli,docker-compose"
fi

docker run --rm --cpus=4 --privileged --platform linux/arm64 \
  -e IMG_SIZE="$IMG_SIZE" \
  -e EXTRA_PKGS="$EXTRA_PKGS" \
  -v "$HERE":/proj \
  -v ums9230_src:/src:ro \
  debian:trixie-slim bash -c '
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
apt-get -qq update
apt-get -qq install -y mmdebstrap e2fsprogs kmod binutils >/dev/null

RF=/tmp/rootfs
PKGS="\
systemd-sysv,systemd-timesyncd,systemd-resolved,systemd-zram-generator,udev,dbus,kmod,\
e2fsprogs,f2fs-tools,parted,libubootenv-tool,openssh-server,\
iproute2,iputils-ping,wpasupplicant,iw,rfkill,wireless-regdb,bluez,\
modemmanager,libqmi-utils,minicom,picocom,\
ca-certificates,curl,wget,nano,less,procps,psmisc,sudo,htop,tmux,\
usbutils,i2c-tools,ethtool,rsync,zstd,xz-utils,file,netcat-openbsd,dnsutils,\
apt-utils,locales,tzdata,iptables,lm-sensors,gpiod,iperf3,python3,\
qemu-system-arm,qemu-utils${EXTRA_PKGS}"

echo "=== Running mmdebstrap (Debian 13 trixie arm64) ==="
mmdebstrap --variant=minbase --components=main,non-free-firmware --include="$PKGS" \
  trixie "$RF" http://deb.debian.org/debian > /tmp/mmdebstrap.log 2>&1 \
  || { tail -n 40 /tmp/mmdebstrap.log; exit 1; }

# Overlay config, systemd units, and local tools
cp -a /proj/rootfs/overlay/. "$RF/"
chmod 755 "$RF/usr/local/bin/hwstat" \
          "$RF/usr/local/bin/screen" \
          "$RF/usr/local/sbin/usb-gadget" \
          "$RF/usr/local/sbin/boot-confirm" \
          "$RF/usr/local/sbin/switch-slot" \
          "$RF/usr/local/sbin/docker-setup" \
          "$RF/usr/local/sbin/screen-key.py"
chown -R 0:0 "$RF/etc/systemd" "$RF/usr/local" "$RF/etc/fstab" "$RF/etc/hostname" "$RF/etc/hosts" "$RF/etc/ssh/sshd_config.d"

# Secrets (SSH keys, WiFi config, optional console-only root password for ttyGS0)
install -d -m 700 "$RF/root/.ssh"
install -m 600 /proj/rootfs/secrets/authorized_keys "$RF/root/.ssh/authorized_keys"
if [ -f /proj/rootfs/secrets/wpa_supplicant-wlan0.conf ]; then
  install -d -m 755 "$RF/etc/wpa_supplicant"
  install -m 600 /proj/rootfs/secrets/wpa_supplicant-wlan0.conf "$RF/etc/wpa_supplicant/wpa_supplicant-wlan0.conf"
fi
if [ -s /proj/rootfs/secrets/root_password.txt ]; then
  echo "root:$(cat /proj/rootfs/secrets/root_password.txt)" | chroot "$RF" chpasswd
else
  # Locked password (SSH uses keys only; console password can be set via rootfs/secrets/root_password.txt)
  chroot "$RF" passwd -l root >/dev/null 2>&1 || true
fi

# Kernel modules (staged by kernel_build.sh into ums9230_src:/src/out/modules-srv)
KREL="none"
mkdir -p "$RF/lib/modules"
if [ -d /src/out/modules-srv/lib/modules ]; then
  for d in /src/out/modules-srv/lib/modules/*; do
    [ -d "$d" ] || continue
    KREL=$(basename "$d")
    cp -a "$d" "$RF/lib/modules/"
    rm -f "$RF/lib/modules/$KREL/build" "$RF/lib/modules/$KREL/source"
    find "$RF/lib/modules/$KREL" -name "*.ko" -exec strip --strip-debug {} + 2>/dev/null || true
    depmod -b "$RF" "$KREL"
  done
  echo "Staged kernel modules for: $KREL ($(find "$RF/lib/modules" -name "*.ko*" | wc -l) modules)"
else
  echo "WARNING: /src/out/modules-srv/lib/modules not found; building rootfs without kernel modules."
fi

# Firmware (/lib/firmware/sprd: WCN + LTE modem + DSP + NV)
mkdir -p "$RF/lib/firmware/sprd" "$RF/boot/extlinux"
cp -a /proj/out/firmware/sprd/. "$RF/lib/firmware/sprd/"

# Unisoc LTE daemons & HOTWAV hardware scripts
cp /proj/out/bin/unisoc-timesync-daemon "$RF/usr/local/bin/" 2>/dev/null || true
cp /proj/out/bin/unisoc-nvitem-daemon "$RF/usr/local/bin/" 2>/dev/null || true
cp /proj/scripts/wifi-up.sh /proj/scripts/modem-up.sh /proj/scripts/eta6937-care.py "$RF/usr/local/sbin/" 2>/dev/null || true
chmod 755 "$RF/usr/local/bin/unisoc-"* "$RF/usr/local/sbin/"* 2>/dev/null || true

# Kernel + DTB + extlinux.conf inside /boot for U-Boot bootflow auto-boot
if [ -f /proj/out/srv/Image.gz ] && [ -f /proj/out/srv/ums9230-hotwav-note13pro.dtb ]; then
  cp /proj/out/srv/Image.gz "$RF/boot/Image.gz"
  cp /proj/out/srv/ums9230-hotwav-note13pro.dtb "$RF/boot/ums9230-hotwav-note13pro.dtb"
  cat > "$RF/boot/extlinux/extlinux.conf" << EXTEOF
default debian
timeout 10
menu title HOTWAV Note 13 Pro Mainline Linux

label debian
    menu label Debian 13 (7.1-rc1)
    kernel /boot/Image.gz
    fdt /boot/ums9230-hotwav-note13pro.dtb
    append console=tty0 console=ttyS1,115200n8 earlycon root=PARTUUID=686f7477-6176-6465-6269-616e726f6f74 rootwait rw loglevel=5 panic=10 clk_ignore_unused pd_ignore_unused
EXTEOF
fi

# Locale, timezone, DNS, machine-id
echo "en_US.UTF-8 UTF-8" > "$RF/etc/locale.gen"
chroot "$RF" locale-gen >/dev/null
echo "LANG=C.UTF-8" > "$RF/etc/default/locale"
ln -sf /usr/share/zoneinfo/Europe/Kyiv "$RF/etc/localtime"
ln -sf /run/systemd/resolve/stub-resolv.conf "$RF/etc/resolv.conf"
: > "$RF/etc/machine-id"

# Enable core headless server services; mask networkd-wait-online so boot never stalls offline
chroot "$RF" systemctl enable \
  systemd-networkd systemd-resolved systemd-timesyncd \
  ssh usb-gadget wpa_supplicant@wlan0 serial-getty@ttyGS0 \
  boot-confirm.timer bluetooth ModemManager \
  unisoc-timesync unisoc-nvitem eta6937-care screen-off screen-key \
  2>&1 | grep -v "^Created symlink" || true
chroot "$RF" systemctl mask systemd-networkd-wait-online.service 2>&1 | grep -v "^Created symlink" || true

date -u +"built %Y-%m-%d %H:%M UTC, kernel $KREL" > "$RF/etc/hotwav-release"
echo "Rootfs unpacked size: $(du -sh "$RF" | cut -f1)"

rm -f /proj/out/rootfs.img
mkfs.ext4 -q -b 4096 -O ^metadata_csum,^orphan_file -L hotwav-root -d "$RF" /proj/out/rootfs.img "$IMG_SIZE"
ls -lh /proj/out/rootfs.img
'

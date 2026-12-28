# Detailed Installation Guide — HOTWAV Note 13 Pro (Mainline Linux + Dual-Boot)

This guide walks step-by-step through building the **bootloader (U-Boot)**, **mainline Linux 7.1-rc1 kernel**, **device tree (DTB)**, **custom kernel drivers (`sprd_trusty_kbc.ko`)**, **rescue initramfs**, and **Debian 13 rootfs** from scratch, and installing them alongside Stock Android (Slot `_a` untouched, Linux on Slot `_b`).

> **Critical Safety Rule:** Never modify or erase OEM NV/calibration partitions (`prodnv`, `miscdata`, `l_fixnv1/2`, `l_runtimenv1/2`, `persist`, `vbmeta_*`, `sml_*`, `trustos_*`). Always back them up first!

---

## Prerequisites

- **HOTWAV Note 13 Pro** (Unisoc T606 / UMS9230, 8 GB RAM, 256 GB UFS 2.2) with an **unlocked bootloader**
- Host PC/Mac with **Docker** (arm64 native or x86_64 with `qemu-user-static` binfmt), `adb`, `fastboot`, `python3`, `git`
- USB-C data cable

---

## 1. Build the Docker Toolchain Container

All kernel/U-Boot builds run inside a case-sensitive Linux container (important on macOS APFS):

```bash
docker build --platform linux/arm64 -t mt6768-radio-build .
docker volume create ums9230_src
```

---

## 2. Back Up Stock Partitions & Extract Firmware from Your Phone

This repository intentionally contains **zero proprietary OEM blobs**. Dump them from your own phone (via rooted Stock Android `adb shell su` or Unisoc BootROM [`spreadtrum_flash`](https://github.com/TomKing062/spreadtrum_flash)):

```bash
mkdir -p ~/hotwav_stock_backup/{partitions,odm_firmware}

# From rooted Android (or dump equivalent partitions with spd_dump):
for p in misc boot_a boot_b blackbox l_modem_a l_deltanv_a l_fixnv1_a l_runtimenv1 l_gdsp_a l_ldsp_a pm_sys_a; do
  adb shell "su -c 'dd if=/dev/block/by-name/$p'" > ~/hotwav_stock_backup/partitions/${p}.img
done
adb shell "su -c 'sfdisk -d /dev/block/sda'" > ~/hotwav_stock_backup/sda_gpt_stock.sfdisk

for f in wcnmodem.bin gnssmodem.bin wifi_board_config.ini bt_configure_pskey.ini bt_configure_rf.ini; do
  adb pull /odm/firmware/$f ~/hotwav_stock_backup/odm_firmware/$f
done
```

Convert & stage `/lib/firmware/sprd/` (trims modem regions, strips the 512-byte `'VN'` header from NV partitions, converts `.ini` -> binary `.bin` required by mainline `sc23xx_wlan_sipc`):

```bash
STOCK_BACKUP_DIR=~/hotwav_stock_backup ./scripts/prepare_firmware.sh
```

---

## 3. Clone Upstream Kernel, U-Boot & Daemons and Apply Patches

### 3.1 Mainline UMS9230 Linux Kernel (7.1-rc1)
```bash
docker run --rm --platform linux/arm64 \
  -v ums9230_src:/src -v "$PWD":/proj mt6768-radio-build bash -c '
set -e
git clone --depth=1 https://codeberg.org/ums9230-mainline/linux.git /src/linux-ums9230
cd /src/linux-ums9230
git apply /proj/kernel/0001-sprd-modem-pmsys-cpcmdline-and-trusty-kbc.patch
git apply /proj/kernel/0002-fix-sprd-sipx-rx-mask-ring-and-wwan-skb.patch
'
```
What our two kernel patches do:
- **`0001`**: Adds stock modem `cpcmdline` injection and delegates `pmsys` + `modem` APB firewall unlock to our custom [`sprd_trusty_kbc.ko`](drivers/sprd_trusty_kbc/) module.
- **`0002`**: Fixes 3 upstream mainline bugs in `sprd_sipc_sipx.c` and `rpmsg_wwan_net.c` (missing `& 0xffffU` RX block index mask, 4× pointer overflow in `sipx_add_ring()`, and `skb` leak + missing stats).

### 3.2 Mainline UMS9230 U-Boot
```bash
mkdir -p src
git clone --depth=1 -b ums9230 https://codeberg.org/ums9230-mainline/u-boot.git src/u-boot
git -C src/u-boot apply ../../u-boot/0001-hotwav-watchdog-and-fdt-mac-guard.patch
```
Our U-Boot patch arms the hardware `sprd_wdt` watchdog for **60 seconds** right before jumping to Linux (hands-free auto-recovery if a test kernel hangs) and guards `bdaddr` FDT fixup.

### 3.3 Unisoc Modem Userspace Daemons
```bash
git clone https://git.abscue.de/linux-mainlining/unisoc-nvitem-daemon.git src/unisoc-nvitem-daemon
git clone https://git.abscue.de/linux-mainlining/unisoc-timesync-daemon.git src/unisoc-timesync-daemon

docker run --rm --platform linux/arm64 -v "$PWD":/proj mt6768-radio-build bash -c '
set -e
mkdir -p /proj/out/bin
gcc -O2 /proj/src/unisoc-nvitem-daemon/unisoc-nvitem-daemon.c -o /proj/out/bin/unisoc-nvitem-daemon
gcc -O2 -static /proj/src/unisoc-nvitem-daemon/unisoc-nvitem-daemon.c -o /proj/out/bin/unisoc-nvitem-daemon.static
gcc -O2 /proj/src/unisoc-timesync-daemon/unisoc-timesync-daemon.c -o /proj/out/bin/unisoc-timesync-daemon
gcc -O2 -static /proj/src/unisoc-timesync-daemon/unisoc-timesync-daemon.c -o /proj/out/bin/unisoc-timesync-daemon.static
'
```

---

## 4. Configure Your SSH Key & WiFi Credentials

```bash
cp -r rootfs/secrets.example rootfs/secrets
chmod 700 rootfs/secrets
```
1. Put your SSH public key into `rootfs/secrets/authorized_keys`.
2. Edit `rootfs/secrets/wpa_supplicant-wlan0.conf` with your WiFi SSID, password, and country code (plus optional fallback hotspot).
3. *(Optional)* To pin a custom MAC address for router DHCP reservation, edit `rootfs/overlay/etc/systemd/network/10-wlan0.link`.

---

## 5. Compile U-Boot, Kernel, Drivers, Rescue Initramfs & Rootfs

```bash
./u-boot/uboot_build.sh         # -> out/u-boot-hotwav.bin
./kernel/kernel_build.sh        # -> out/srv/{Image.gz,ums9230-hotwav-note13pro.dtb} + modules + sprd_trusty_kbc.ko
./initramfs/initramfs_build.sh  # -> out/initramfs.cpio.gz (Alpine 3.19 RAM rescue)
./kernel/bootimg_build.sh       # -> out/u-boot-hotwav.boot.img (Android boot v4 for boot_b)
./rootfs/rootfs_build.sh        # -> out/rootfs.img (Debian 13 arm64 rootfs, ~4 GiB ext4)
```

> **Note on `ums9230-hotwav-note13pro.dts`:**
> - `&cpufreq` sets `sprd,pmic-type = <0>` on **both** `cluster@0` (A55) and `cluster@1` (A75), matching `androidboot.dvfs_set=0x0` (single SC2730 `DCDC_CPU` rail). Leaving `cluster@1` at upstream's `<1>` hangs EL3 waiting for a non-existent external I2C buck.
> - `&gpu` includes `gpu_opp_table` (`384 / 512 / 614.4 / 768 MHz` at `0.70–0.80V`) for `panfrost` devfreq scaling.
> - `&vddldo0` and `&vddkpled` are marked `regulator-always-on` (required for the RF antenna switch / 4G LTE signal and proximity sensor).

---

## 6. Build the `blackbox` Boot Partition Image

Mainline U-Boot scans the 500 MiB `blackbox` (`sda48`) ext4 partition for `/extlinux/extlinux.conf`. Note U-Boot ext4 requires **`-b 4096 -O ^metadata_csum,^orphan_file`**:

```bash
mkdir -p out/blackbox_tree/extlinux
cp out/srv/Image.gz out/srv/ums9230-hotwav-note13pro.dtb out/initramfs.cpio.gz out/blackbox_tree/

cat > out/blackbox_tree/extlinux/extlinux.conf << 'EOF'
default debian
timeout 10
menu title HOTWAV Note 13 Pro Mainline Linux

label debian
    menu label Debian 13 (Mainline 7.1-rc1)
    kernel /Image.gz
    fdt /ums9230-hotwav-note13pro.dtb
    append console=tty0 console=ttyS1,115200n8 earlycon root=LABEL=hotwav-root rootwait rw loglevel=5 panic=10 clk_ignore_unused pd_ignore_unused

label rescue
    menu label Alpine RAM Rescue
    kernel /Image.gz
    fdt /ums9230-hotwav-note13pro.dtb
    initrd /initramfs.cpio.gz
    append console=tty0 console=ttyS1,115200n8 earlycon loglevel=7 panic=10 clk_ignore_unused pd_ignore_unused
EOF

# For Stage 1 initial bring-up (before creating sda70), set `default rescue` first!
docker run --rm --platform linux/arm64 -v "$PWD/out":/o mt6768-radio-build bash -c '
  mke2fs -t ext4 -b 4096 -O ^metadata_csum,^orphan_file -L blackbox -d /o/blackbox_tree /o/blackbox_debian.img 128000
'
```

---

## 7. Flash Slot `_b` (Dual-Boot — Stock Android `_a` Stays Untouched)

1. Boot into Android `fastbootd` (`adb reboot fastboot`):
   ```bash
   fastboot flash boot_b out/u-boot-hotwav.boot.img
   fastboot flash blackbox out/blackbox_debian.img
   fastboot set_active b
   fastboot reboot
   ```
2. On first boot with `default rescue`, Alpine RAM Rescue comes up with USB NCM networking (`172.16.42.1/24`) and ACM serial (`/dev/ttyACM0` / `/dev/cu.usbmodem*`):
   ```bash
   ./scripts/pssh 'uname -a; lsblk -o NAME,PARTLABEL,SIZE'
   ```
3. **Create the dual-boot Linux partition (`sda70`)** from Alpine rescue:
   - Save stock GPT: `sfdisk -d /dev/sda > /tmp/stock.sfdisk`
   - Shrink `sda69` (`userdata`) to **32 GiB** (`8388608` 4096-byte sectors) and add `sda70` (`name="linux"`, remaining ~199.5 GiB).
   - Stream `out/rootfs.img` to `/dev/sda70` (over WiFi or USB) and expand:
     ```bash
     e2fsck -f /dev/sda70 && resize2fs /dev/sda70
     ```
4. Mount `sda48` (`blackbox`), switch `extlinux.conf` to `default debian`, and `reboot`!

---

## 8. Post-Boot Verification & Daily Commands

```bash
hwstat                                      # Full CPU/GPU/RAM/thermal/battery/WiFi/LTE summary
screen off | on [120] | toggle | status     # LCD backlight (short Power tap toggles Touch Dashboard + Terminal UI)
/usr/local/sbin/eta6937-care.py status      # Verify 4.10V float limit on master ETA6937 (slave disabled)
sudo /usr/local/sbin/modem-up.sh up internet # Bring up 4G LTE on wwan0
sudo switch-slot a && sudo reboot           # Switch back to Stock Android (Slot _a)
```

To install the Python packages needed by `hotwav-ui.py` (if not baked into rootfs):
```bash
apt-get update && apt-get install -y python3-pil python3-pyte fonts-dejavu-core fonts-dejavu-mono
systemctl enable --now hotwav-ui.service
```

---

## Known Quirks & Troubleshooting

- **Do NOT disable WiFi power save (`iw dev wlan0 set power_save off`):** On `wcnmodem.bin`, `SC23XX_POWER_SAVE_PS_STATE=0` breaks the `EVT_FW_PWR_DOWN` state machine and stalls WiFi after ~30 seconds. Keep default power save (`on`) and let `wifi-keepalive.timer` handle automatic `wpa_supplicant` / `remoteproc2` recovery.
- **USB NCM bulk transfers:** For transfers >50 MB, prefer 5 GHz WiFi (`musb-sprd` `f_ncm` can hit `Wrong NTH SIGN` under heavy sustained host->phone USB RX streams).
- **BootROM unbrick:** Hold **Vol-Up + Vol-Down** while plugging USB to enter Unisoc BootROM and flash `misc`, `boot_b`, or `blackbox` with `spd_dump`.

# HOTWAV Note 13 Pro — Native Mainline Linux (Debian 13) Port

Native bare-metal **Debian 13 (Trixie) arm64** on the **HOTWAV Note 13 Pro** (**Unisoc T606 / UMS9230**, 8-core Cortex-A75/A55, 8 GB RAM, 256 GB UFS 2.2) running **mainline Linux 7.1-rc1** with **full dual-boot** — **Stock Android remains untouched on A/B Slot `_a`** while Debian boots natively on Slot `_b`.

Built for 24/7 headless or touchscreen-managed server operation: ~7.5 GiB total RAM (~6.0 GiB free even under full Docker + PostgreSQL/TimescaleDB load), ~197 GiB UFS 2.2 storage (496 MB/s write, 1.1 GB/s read), working 4G LTE modem, 5 GHz WiFi, full CPU/GPU DVFS, dual-charger 4.10V battery protection, and a zero-X11 framebuffer Touch Dashboard + PTY Terminal UI.

---

## Hardware Support Matrix

| Subsystem | Driver / Implementation | Status |
|---|---|---|
| **CPU & DVFS** | `sprd-cpufreq-v2` (`schedutil` + 70°C passive thermal throttling, `sprd,pmic-type = <0>` on both clusters matching `androidboot.dvfs_set=0x0`) | **Working** — 6× Cortex-A55 `614–1612 MHz`, 2× Cortex-A75 `768–1612 MHz`, `vddcpu` scales `0.750V–0.897V` |
| **GPU** | `panfrost` (Mali-G57 Valhall) + `devfreq` (`simple_ondemand`) | **Working** — dynamic `384 / 512 / 614.4 / 768 MHz` (`0.70–0.80V`) |
| **RAM & Zram** | 7,725 MiB LPDDR4X + 3.8 GiB `zstd` zram | **Working** |
| **Storage (UFS 2.2)** | `ufshcd-sprd` (`20200000.ufs`), `scheduler=none` | **Working** — 496 MB/s seq write, 1.1 GB/s seq read |
| **5 GHz / 2.4 GHz WiFi** | `sprd_wcn` + `sc23xx_wlan_sipc` (`wlan0`) + `wifi-keepalive` watchdog | **Working** — note: keep `iw power_save` at default (`on`); forcing `power_save off` breaks `wcnmodem.bin` `EVT_FW_PWR_DOWN` |
| **4G LTE Modem** | Custom [`sprd_trusty_kbc.ko`](drivers/sprd_trusty_kbc/) + [modem/KBC patch](kernel/0001-sprd-modem-pmsys-cpcmdline-and-trusty-kbc.patch) + [SIPX/WWAN bugfix patch](kernel/0002-fix-sprd-sipx-rx-mask-ring-and-wwan-skb.patch) + `vddldo0` always-on + `unisoc-nvitem`/`unisoc-timesync` | **Working** — AT ports (`/dev/wwan0at0..5`), 14 WWAN channels (`wwan0`), verified live on 4G E-UTRAN (`~45 ms`, `>10 Mbit/s`, 0 drops) |
| **Display & Backlight** | `simple-framebuffer` (`720×1612` BGRA32) + `pwm-sprd` PWM2 (`pwm_bl`) + `screen` CLI | **Working** — auto-off at boot (saves ~215 mA), short Power tap toggles screen |
| **Touchscreen & UI** | FocalTech `FT8057S` (`i2c-3 0x38`) + [`hotwav-ui.py`](rootfs/overlay/usr/local/sbin/hotwav-ui.py) | **Working** — native `/dev/fb0` Touch Dashboard + interactive `bash` PTY terminal with QWERTY keyboard (~13 MB RAM, 0% CPU asleep) |
| **Battery & 24/7 Care** | `sc27xx-fgu` + [`eta6937-care.py`](scripts/eta6937-care.py) (dual ETA6937 on `i2c-4`/`i2c-5 0x6a`) | **Working** — caps float voltage at **4.10V**, disables slave charger, feeds 32s WDT every 15s |
| **Containers & VMs** | Docker (`overlay2`, cgroup v2) + `/dev/kvm` (EL2 VHE) + QEMU | **Working** |
| **USB Rescue Gadget** | ConfigFS composite `usb0` (NCM `172.16.42.1/24` + DHCP) + `ttyGS0` (ACM serial) | **Working** |
| **Sensors (PMSYS/IIO)** | `sprd_trusty_kbc.ko` + `sprd_pmsys.ko` + `sprd-shub-*` + `sc2730-adc` | **Working** — accel, light, proximity, compass, ADC |
| **NFC** | `pn544_hci_i2c` (`i2c-4 0x28`) | **Working** |
| **Hardware Watchdog** | `sprd_wdt` (60s failsafe in U-Boot + 20s systemd runtime WDT) | **Working** |
| **Dual-Boot** | Android A/B slots (`boot_a` Stock Android untouched, `boot_b` mainline U-Boot) | **Working** (`switch-slot a && reboot`) |

---

## Key Custom Engineering Included

1. **Trusty KBC Firewall Bridge ([`drivers/sprd_trusty_kbc/`](drivers/sprd_trusty_kbc/)):**
   Stock Unisoc TEE (`sml_a` + `trustos_a`) locks APB reset/power registers for `pmsys` and the LTE `modem` behind hardware APB firewalls. `sprd_trusty_kbc.ko` speaks Trusty virtio/TIPC v1 directly to `com.android.trusty.kernelbootcp` (`UNLOCK_DDR` + `VERIFY_ALL` with OEM AVB2 footers), holding a `100us` `cpu_latency_qos` guard so PSCI `cpu-pd-lit` never wipes Trusty's `CNTPS` timer.
2. **Upstream Mainline SIPX & WWAN Fixes ([`kernel/0002-fix-sprd-sipx-rx-mask-ring-and-wwan-skb.patch`](kernel/0002-fix-sprd-sipx-rx-mask-ring-and-wwan-skb.patch)):**
   Fixes 3 kernel bugs that caused oopses/leaks on first LTE RX packet: missing `& 0xffffU` block index mask in `sprd_sipc_sipx.c`, 4× pointer arithmetic overflow (`__le32 **`) in `sipx_add_ring()`, and `skb` leak + missing stats in `rpmsg_wwan_net.c`.
3. **U-Boot 60s Hardware Watchdog Failsafe ([`u-boot/0001-hotwav-watchdog-and-fdt-mac-guard.patch`](u-boot/0001-hotwav-watchdog-and-fdt-mac-guard.patch)):**
   Arms `sprd_wdt` for 60s before booting Linux so a bad kernel/DTB auto-resets cleanly without requiring battery disconnect.
4. **Native Framebuffer Touch Server Console ([`hotwav-ui.py`](rootfs/overlay/usr/local/sbin/hotwav-ui.py)):**
   Zero-X11 Python/Pillow `/dev/fb0` UI reading FT8057S touch directly over `i2c-3`: live 8-core CPU/MHz/temp, RAM, UFS, GPU Mali-G57, Battery/ETA6937, WiFi/LTE/Docker status, Reboot/Power Off (with confirmation modal), LTE toggle, and a full interactive `bash` PTY terminal (`pyte`) with an on-screen QWERTY/Symbols touch keyboard.

---

## Repository Layout

```text
├── dts/                  # Linux & U-Boot Device Tree sources (UMS9230 / HOTWAV Note 13 Pro)
├── u-boot/               # U-Boot watchdog patch & build script
├── kernel/               # Linux 7.1-rc1 server config, custom kernel patches, build & mkbootimg scripts
├── drivers/
│   └── sprd_trusty_kbc/  # Out-of-tree Trusty KBC firewall unlock kernel module
├── initramfs/            # Compact Alpine 3.19 ARM64 RAM rescue initramfs (USB NCM + Dropbear + WiFi)
├── rootfs/
│   ├── rootfs_build.sh   # Debian 13 (Trixie) arm64 rootfs builder (mmdebstrap)
│   ├── overlay/          # Systemd units, sysctl/udev tuning, hotwav-ui.py, hwstat, screen, switch-slot
│   └── secrets.example/  # Template WiFi & SSH authorized_keys (copy to rootfs/secrets/ before building)
├── scripts/              # Firmware extractor, eta6937-care.py, modem-up.sh, wifi-up.sh, flashing helpers
└── tools/                # Unisoc INI-to-binary & pmsys bootcode converters
```

---

## Getting Started

See **[INSTALL.md](INSTALL.md)** for the complete step-by-step guide:
1. Backing up stock partitions and extracting OEM firmware from your own phone (no proprietary blobs are stored in this repo).
2. Building U-Boot, Linux 7.1-rc1 + modules, Alpine RAM rescue, and Debian 13 rootfs.
3. Non-destructive dual-boot UFS partitioning (`userdata` shrunk to 32 GiB for Android + ~199.5 GiB `linux` partition for Debian).
4. Flashing, verification, and rolling back to Stock Android at any time.

---

## Upstream Projects & Credits

This port builds on the tremendous upstream work of:
- [ums9230-mainline](https://codeberg.org/ums9230-mainline) (Otto Pflüger) — mainline UMS9230 Linux kernel & U-Boot support
- [unisoc-nvitem-daemon](https://git.abscue.de/linux-mainlining/unisoc-nvitem-daemon) & [unisoc-timesync-daemon](https://git.abscue.de/linux-mainlining/unisoc-timesync-daemon)
- [spreadtrum_flash (`spd_dump`)](https://github.com/TomKing062/spreadtrum_flash) — Unisoc BootROM backup & recovery tool

## License

Kernel patches, device trees, U-Boot patches, and `sprd_trusty_kbc` driver are licensed under **GPL-2.0-only** (see [LICENSE](LICENSE)). Userspace scripts and `hotwav-ui.py` are also provided under GPL-2.0-only / MIT compatible terms.

> **Disclaimer:** Modifying bootloaders and partition tables carries risk of data loss or bricking. Always take a complete backup of your device's partitions (`prodnv`, `misc`, `boot_a`, `l_fixnv*`, `l_runtimenv*`, GPT) before flashing anything.

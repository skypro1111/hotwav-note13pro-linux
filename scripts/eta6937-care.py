#!/usr/bin/env python3
"""
ETA6937 Dual-Charger Inspection & 24/7 Server Battery Care Tool
Target: HOTWAV Note 13 Pro (Unisoc T606 / UMS9230)
  - Master ETA6937: i2c-4, 7-bit addr 0x6a (eta6937_chg)
  - Slave  ETA6937: i2c-5, 7-bit addr 0x6a (eta6937_slave_chg)

Register map verified directly from stock eta6937-dual-charger.ko disassembly:
  0x00 STATUS/CTRL : [7] TMR_RST (W=1 resets 32s WDT; R=OTG_STAT), [6] EN_STAT,
                     [5:4] STAT (0=Ready,1=Charging,2=Done,3=Fault), [3] BOOST, [2:0] FAULT
  0x01 CONTROL     : [7:6] IIN_LIM1, [5:4] VLOWV (00=3.4V), [3] TE,
                     [2] CE# (0=Charge Enabled, 1=Charge Disabled),
                     [1] HZ_MODE (1=Hi-Z disconnect), [0] OPA_MODE (0=Charge, 1=Boost/OTG)
  0x02 VOREG       : [7:2] VOREG[5:0] = (mV - 3500) // 20  (3500..4440 mV, 20 mV step)
                     e.g. 4100 mV -> 30 (0x1e) -> 0x78; 4000 mV -> 25 (0x19) -> 0x64
                     [1] OTG_PL, [0] OTG_EN
  0x03 VENDOR/PN   : [7:5] VENDOR (010=ETA), [4:3] PN (10=ETA6937 -> 0x5x), [2:0] REV
  0x04 ICHG_LO/RST : [7] RESET, [6:4] ICHG[2:0], [3] EN_ITERM, [2:0] ITERM[2:0]
  0x05 ICHG_HI/VSP : [7:6] ICHG[4:3], [5] IO_LEVEL (0=I2C ICHG, 1=325mA), [4] SP, [2:0] VSP
                     I_chg = 550 + min(ICHG_5bit, 25) * 100 mA  (550..3050 mA)
  0x06 SAFETY      : [7:4] IMCHRG[3:0], [3:0] VMREG[3:0] (4200 + VMREG*20 mV)
                     Effective float ceiling is min(VOREG, VMREG).
  0x07 IIN_LIM2    : [3] EN_ILIM2 (1=use IIN_LIM2), [2:0] IIN_LIM2
                     Table: 0=300, 1=500, 2=800, 3=1200, 4=1500, 5=2000, 6=3000, 7=5000 mA

IMPORTANT: The ETA6937 has a 32-second safety watchdog (TMR_RST in REG00[7]).
If not fed every <32s (recommended: every 15s), it resets registers to hardware defaults!
Run `eta6937-care.py daemon --float-mv 4100` (e.g. via systemd) for persistent 24/7 battery care.
"""

import argparse
import fcntl
import glob
import os
import signal
import struct
import sys
import time

I2C_SLAVE = 0x0703
I2C_SLAVE_FORCE = 0x0706
I2C_SMBUS = 0x0720
I2C_SMBUS_READ = 1
I2C_SMBUS_WRITE = 0
I2C_SMBUS_BYTE_DATA = 2

DEFAULT_MASTER_BUS = 4
DEFAULT_SLAVE_BUS = 5
DEFAULT_ADDR = 0x6A

STAT_NAMES = {0: "Ready", 1: "Charging", 2: "ChargeDone", 3: "Fault"}
FAULT_NAMES = {
    0: "Normal",
    1: "VBUS_OVP",
    2: "Sleep",
    3: "BadAdapter/PoorInput",
    4: "BAT_OVP",
    5: "ThermalShutdown",
    6: "TimerFault",
    7: "NoBattery",
}
IIN_LIM1_MA = {0: 100, 1: 500, 2: 800, 3: 0}  # 0 = no limit
IIN_LIM2_MA = [300, 500, 800, 1200, 1500, 2000, 3000, 5000]


# Use ctypes for clean, portable aarch64/x86_64 i2c_smbus_ioctl_data marshalling
import ctypes


class _I2CSmbusData(ctypes.Union):
    _fields_ = [("byte", ctypes.c_uint8), ("word", ctypes.c_uint16), ("block", ctypes.c_uint8 * 34)]


class _I2CSmbusIoctlData(ctypes.Structure):
    _fields_ = [
        ("read_write", ctypes.c_uint8),
        ("command", ctypes.c_uint8),
        ("size", ctypes.c_uint32),
        ("data", ctypes.POINTER(_I2CSmbusData)),
    ]


class ETA6937:
    def __init__(self, bus: int, addr: int = DEFAULT_ADDR, force: bool = False):
        self.bus = bus
        self.addr = addr
        self.fd = os.open(f"/dev/i2c-{bus}", os.O_RDWR)
        try:
            fcntl.ioctl(self.fd, I2C_SLAVE_FORCE if force else I2C_SLAVE, addr)
        except OSError:
            os.close(self.fd)
            raise

    def close(self):
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def read_reg(self, reg: int) -> int:
        data = _I2CSmbusData()
        args = _I2CSmbusIoctlData(I2C_SMBUS_READ, reg & 0xFF, I2C_SMBUS_BYTE_DATA, ctypes.pointer(data))
        fcntl.ioctl(self.fd, I2C_SMBUS, args)
        return int(data.byte)

    def write_reg(self, reg: int, val: int) -> None:
        data = _I2CSmbusData()
        data.byte = val & 0xFF
        args = _I2CSmbusIoctlData(I2C_SMBUS_WRITE, reg & 0xFF, I2C_SMBUS_BYTE_DATA, ctypes.pointer(data))
        fcntl.ioctl(self.fd, I2C_SMBUS, args)

    def update_bits(self, reg: int, mask: int, val: int) -> int:
        old = self.read_reg(reg)
        new = (old & ~mask) | (val & mask)
        if new != old:
            self.write_reg(reg, new)
        return new

    def read_all(self) -> list:
        return [self.read_reg(r) for r in range(8)]

    def feed_watchdog(self) -> None:
        old = self.read_reg(0x00)
        self.write_reg(0x00, old | 0x80)

    def set_float_mv(self, mv: int) -> int:
        mv_clamped = max(3500, min(4440, mv))
        steps = (mv_clamped - 3500) // 20
        actual_mv = 3500 + steps * 20
        self.update_bits(0x02, 0xFC, steps << 2)
        return actual_mv

    def set_charge_enable(self, enable: bool) -> None:
        # REG01[2] is CE# (active-low: 0 = enabled, 1 = disabled)
        self.update_bits(0x01, 0x04, 0x00 if enable else 0x04)

    def set_ichg_ma(self, ma: int) -> int:
        ma_clamped = max(550, min(3050, ma))
        steps = min(25, (ma_clamped - 550) // 100)
        actual_ma = 550 + steps * 100
        # Ensure IO_LEVEL=0 (REG05[5]) so I2C ICHG takes effect
        self.update_bits(0x05, 0xE0, ((steps >> 3) & 0x03) << 6)
        self.update_bits(0x04, 0x70, (steps & 0x07) << 4)
        return actual_ma

    def set_iin_limit_ma(self, ma: int) -> int:
        # Select highest IIN_LIM2 entry <= ma (and enable EN_ILIM2 = REG07[3])
        idx = 0
        for i, lim in enumerate(IIN_LIM2_MA):
            if ma >= lim:
                idx = i
        self.update_bits(0x07, 0x0F, 0x08 | idx)
        return IIN_LIM2_MA[idx]

    def decode(self) -> dict:
        r = self.read_all()
        stat = (r[0] >> 4) & 0x03
        fault = r[0] & 0x07
        ce_disabled = bool(r[1] & 0x04)
        hz_mode = bool(r[1] & 0x02)
        opa_otg = bool(r[1] & 0x01)
        voreg_steps = (r[2] >> 2) & 0x3F
        voreg_mv = 3500 + voreg_steps * 20
        vendor = (r[3] >> 5) & 0x07
        pn = (r[3] >> 3) & 0x03
        rev = r[3] & 0x07
        ichg_steps = (((r[5] >> 6) & 0x03) << 3) | ((r[4] >> 4) & 0x07)
        io_level = bool(r[5] & 0x20)
        ichg_ma = 325 if io_level else (550 + min(ichg_steps, 25) * 100)
        vmreg_mv = 4200 + (r[6] & 0x0F) * 20
        en_ilim2 = bool(r[7] & 0x08)
        if en_ilim2:
            iin_ma = IIN_LIM2_MA[r[7] & 0x07]
        else:
            iin_ma = IIN_LIM1_MA[(r[1] >> 6) & 0x03]
        return {
            "regs": r,
            "stat": STAT_NAMES.get(stat, str(stat)),
            "fault": FAULT_NAMES.get(fault, str(fault)),
            "charging_enabled": not ce_disabled,
            "hz_mode": hz_mode,
            "otg_boost": opa_otg,
            "voreg_mv": voreg_mv,
            "vmreg_mv": vmreg_mv,
            "effective_float_mv": min(voreg_mv, vmreg_mv),
            "ichg_ma": ichg_ma,
            "io_level": io_level,
            "iin_ma": iin_ma,
            "en_ilim2": en_ilim2,
            "vendor": vendor,
            "pn": pn,
            "rev": rev,
            "id_ok": (r[3] & 0xF8) == 0x50,
        }


def read_fgu():
    """Read SC2730 fuel gauge sysfs telemetry if available."""
    for p in sorted(glob.glob("/sys/class/power_supply/*")):
        name = os.path.basename(p)
        if "fgu" in name or "battery" in name:
            def rd(k):
                try:
                    with open(os.path.join(p, k)) as f:
                        return f.read().strip()
                except OSError:
                    return None
            v = rd("voltage_now")
            c = rd("current_now")
            cap = rd("capacity")
            t = rd("temp")
            if v or cap:
                return {
                    "name": name,
                    "vbat_mv": int(v) // 1000 if v and v.lstrip("-").isdigit() else None,
                    "ibat_ma": int(c) // 1000 if c and c.lstrip("-").isdigit() else None,
                    "soc_pct": int(cap) if cap and cap.isdigit() else None,
                    "temp_c": int(t) / 10.0 if t and t.lstrip("-").isdigit() else None,
                }
    return None


def print_status(master_bus: int, slave_bus: int, addr: int, force: bool):
    fgu = read_fgu()
    if fgu:
        print(
            f"FGU ({fgu['name']}): SoC={fgu['soc_pct']}%  Vbat={fgu['vbat_mv']}mV  "
            f"Ibat={fgu['ibat_ma']}mA  Temp={fgu['temp_c']}C"
        )
    for label, bus in [("master", master_bus), ("slave", slave_bus)]:
        if bus < 0:
            continue
        try:
            with ETA6937(bus, addr, force=force) as chg:
                info = chg.decode()
            hexregs = " ".join(f"{x:02x}" for x in info["regs"])
            print(
                f"ETA6937 {label:6s} (i2c-{bus} 0x{addr:02x}): "
                f"ID=0x{info['regs'][3]:02x}({'OK' if info['id_ok'] else 'UNEXPECTED'}) "
                f"stat={info['stat']} fault={info['fault']} "
                f"CE={'ON' if info['charging_enabled'] else 'OFF'} HZ={int(info['hz_mode'])} "
                f"VOREG={info['voreg_mv']}mV VMREG={info['vmreg_mv']}mV "
                f"(eff={info['effective_float_mv']}mV) "
                f"ICHG={info['ichg_ma']}mA IIN={info['iin_ma']}mA  regs=[{hexregs}]"
            )
        except OSError as e:
            print(f"ETA6937 {label:6s} (i2c-{bus} 0x{addr:02x}): unavailable ({e})")


def apply_policy(
    master_bus: int,
    slave_bus: int,
    addr: int,
    force: bool,
    float_mv: int,
    ichg_ma: int,
    iin_ma: int,
    enable_charge: bool,
    keep_slave_off: bool = True,
):
    with ETA6937(master_bus, addr, force=force) as m:
        m.feed_watchdog()
        actual_v = m.set_float_mv(float_mv)
        if ichg_ma > 0:
            m.set_ichg_ma(ichg_ma)
        if iin_ma > 0:
            m.set_iin_limit_ma(iin_ma)
        m.set_charge_enable(enable_charge)
        m.feed_watchdog()

    if slave_bus >= 0:
        try:
            with ETA6937(slave_bus, addr, force=force) as s:
                s.feed_watchdog()
                s.set_float_mv(float_mv)
                if keep_slave_off:
                    s.set_charge_enable(False)
                s.feed_watchdog()
        except OSError:
            pass
    return actual_v


def run_daemon(args):
    running = True

    def stop_handler(_sig, _frame):
        nonlocal running
        running = False

    signal.signal(signal.SIGTERM, stop_handler)
    signal.signal(signal.SIGINT, stop_handler)

    charging_allowed = True
    print(
        f"[eta6937-care] Starting daemon: float={args.float_mv}mV ichg={args.ichg_ma}mA "
        f"iin={args.iin_ma}mA interval={args.interval}s "
        f"hyst=({args.resume_mv}..{args.stop_mv}mV, stop_enabled={args.stop_mv > 0})",
        flush=True,
    )

    while running:
        try:
            fgu = read_fgu()
            if args.stop_mv > 0 and fgu and fgu["vbat_mv"] is not None:
                vbat = fgu["vbat_mv"]
                if charging_allowed and vbat >= args.stop_mv:
                    charging_allowed = False
                    print(f"[eta6937-care] Vbat={vbat}mV >= {args.stop_mv}mV -> pausing charge (CE#=1)", flush=True)
                elif not charging_allowed and vbat <= args.resume_mv:
                    charging_allowed = True
                    print(f"[eta6937-care] Vbat={vbat}mV <= {args.resume_mv}mV -> resuming charge (CE#=0)", flush=True)

            apply_policy(
                args.master_bus,
                args.slave_bus,
                args.addr,
                args.force,
                args.float_mv,
                args.ichg_ma,
                args.iin_ma,
                enable_charge=charging_allowed,
                keep_slave_off=True,
            )
        except OSError as e:
            print(f"[eta6937-care] I2C error: {e}", file=sys.stderr, flush=True)

        # Sleep in 1s chunks for prompt SIGTERM handling
        for _ in range(max(1, int(args.interval))):
            if not running:
                break
            time.sleep(1)

    print("[eta6937-care] Daemon stopped cleanly.", flush=True)


def main():
    ap = argparse.ArgumentParser(description="ETA6937 dual-charger control & 24/7 battery care")
    ap.add_argument("--master-bus", type=int, default=DEFAULT_MASTER_BUS, help="Master I2C bus (default: 4)")
    ap.add_argument("--slave-bus", type=int, default=DEFAULT_SLAVE_BUS, help="Slave I2C bus (default: 5, -1 to skip)")
    ap.add_argument("--addr", type=lambda s: int(s, 0), default=DEFAULT_ADDR, help="I2C 7-bit address (default: 0x6a)")
    ap.add_argument("--force", action="store_true", help="Use I2C_SLAVE_FORCE if kernel driver is bound")

    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help="Read FGU telemetry and decode both ETA6937 chargers")

    p_set = sub.add_parser("set", help="One-shot set float voltage / currents (NOTE: resets after 32s WDT unless daemon runs)")
    p_set.add_argument("--float-mv", type=int, default=4100, help="Target float voltage mV (3500..4440, default: 4100)")
    p_set.add_argument("--ichg-ma", type=int, default=1050, help="Fast-charge current mA (550..3050, 0=leave, default: 1050)")
    p_set.add_argument("--iin-ma", type=int, default=1500, help="Input current limit mA (300..5000, 0=leave, default: 1500)")

    sub.add_parser("pause", help="Disable charging via CE#=1 on master & slave (resets after 32s WDT)")
    sub.add_parser("resume", help="Re-enable charging via CE#=0 on master (keeps slave disabled)")

    p_d = sub.add_parser("daemon", help="24/7 battery care loop: feeds 32s WDT every 15s & enforces float cap")
    p_d.add_argument("--float-mv", type=int, default=4100, help="Float voltage cap in mV (default: 4100 = ~75-80%% SoC)")
    p_d.add_argument("--ichg-ma", type=int, default=1050, help="Fast-charge current limit mA (default: 1050)")
    p_d.add_argument("--iin-ma", type=int, default=1500, help="Input current limit mA (default: 1500)")
    p_d.add_argument("--interval", type=int, default=15, help="Watchdog feed interval seconds (<32s, default: 15)")
    p_d.add_argument("--stop-mv", type=int, default=0, help="Optional hard CE# pause above Vbat mV (0=pure CV float mode)")
    p_d.add_argument("--resume-mv", type=int, default=3950, help="Resume Vbat mV when --stop-mv is used (default: 3950)")

    args = ap.parse_args()

    if args.cmd == "status":
        print_status(args.master_bus, args.slave_bus, args.addr, args.force)
    elif args.cmd == "set":
        actual = apply_policy(
            args.master_bus, args.slave_bus, args.addr, args.force,
            args.float_mv, args.ichg_ma, args.iin_ma, enable_charge=True, keep_slave_off=True
        )
        print(f"Configured ETA6937 float={actual}mV (remember: 32s WDT resets registers unless daemon runs)")
        print_status(args.master_bus, args.slave_bus, args.addr, args.force)
    elif args.cmd == "pause":
        apply_policy(args.master_bus, args.slave_bus, args.addr, args.force, 4100, 0, 0, enable_charge=False)
        print_status(args.master_bus, args.slave_bus, args.addr, args.force)
    elif args.cmd == "resume":
        apply_policy(args.master_bus, args.slave_bus, args.addr, args.force, 4100, 1050, 1500, enable_charge=True)
        print_status(args.master_bus, args.slave_bus, args.addr, args.force)
    elif args.cmd == "daemon":
        if args.interval >= 30:
            print("ERROR: --interval must be < 30s (ETA6937 WDT is 32s)", file=sys.stderr)
            sys.exit(2)
        run_daemon(args)


if __name__ == "__main__":
    main()

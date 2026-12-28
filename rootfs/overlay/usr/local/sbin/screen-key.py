#!/usr/bin/env python3
"""
Short Power-button tap (< 1.5s) toggles the LCD backlight via /usr/local/bin/screen toggle.
Long press (~5s) is still handled by systemd-logind (clean poweroff).
"""
import glob
import os
import struct
import subprocess
import sys
import time

EV_KEY = 0x01
KEY_POWER = 116
EVENT_FMT = "llHHi"
EVENT_SIZE = struct.calcsize(EVENT_FMT)


def find_power_key_dev():
    for path in sorted(glob.glob("/sys/class/input/event*/device/name")):
        try:
            name = open(path).read().strip().lower()
        except OSError:
            continue
        if "gpio-keys" in name or "gpio_keys" in name or "power" in name:
            ev = os.path.basename(os.path.dirname(os.path.dirname(path)))
            dev = f"/dev/input/{ev}"
            if os.path.exists(dev):
                return dev
    return None


def main():
    dev = None
    for _ in range(20):
        dev = find_power_key_dev()
        if dev:
            break
        time.sleep(0.5)
    if not dev:
        print("screen-key: gpio-keys input device not found", file=sys.stderr)
        return 1

    print(f"screen-key: watching {dev} for short KEY_POWER presses", flush=True)
    pressed_at = None
    with open(dev, "rb") as f:
        while True:
            raw = f.read(EVENT_SIZE)
            if len(raw) < EVENT_SIZE:
                break
            _sec, _usec, ev_type, code, value = struct.unpack(EVENT_FMT, raw)
            if ev_type == EV_KEY and code == KEY_POWER:
                if value == 1:
                    pressed_at = time.monotonic()
                elif value == 0 and pressed_at is not None:
                    dur = time.monotonic() - pressed_at
                    pressed_at = None
                    if dur < 1.5:
                        subprocess.run(["/usr/local/bin/screen", "toggle"], check=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())

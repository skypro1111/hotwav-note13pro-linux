#!/usr/bin/env python3
"""
HOTWAV Note 13 Pro — Native Framebuffer Touch Server Console UI
- Direct /dev/fb0 (720x1612, 32-bit BGRX) rendering via Pillow (zero X11/Wayland)
- Direct FocalTech FT8057S touch input over /dev/i2c-3 (0x38), polled ONLY while screen is ON
- Hardware KEY_POWER control via /dev/input/event1 (short press = wake/sleep, >3.5s = poweroff)
- 0% CPU when screen is OFF, auto-sleep after idle timeout
- Tab 1: Live Dashboard (8 CPU cores + MHz + temp, RAM/Swap, GPU Mali-G57, UFS, Battery/ETA6937,
         WiFi/LTE, Docker & services, Touch buttons: Terminal, 4G LTE, Screen Off, Reboot, Power Off)
- Tab 2: Interactive bash PTY terminal (pyte VT100/ANSI) + full touch QWERTY/Symbols keyboard
"""

import ctypes
import fcntl
import glob
import mmap
import os
import pty
import pwd
import select
import signal
import struct
import subprocess
import sys
import termios
import threading
import time

import pyte
from PIL import Image, ImageDraw, ImageFont

# ---------------------------------------------------------------------------
# Hardware constants
# ---------------------------------------------------------------------------
W, H = 720, 1612
FB_PATH = "/dev/fb0"
TTY_PATH = "/dev/tty1"
TOUCH_BUS = "/dev/i2c-3"
TOUCH_ADDR = 0x38
BL_DIR = "/sys/class/backlight/backlight"
AUTO_SLEEP_SECS = 90
LONG_PRESS_SECS = 3.5

# Linux ioctl constants
KDSETMODE = 0x4B3A
KD_TEXT = 0x00
KD_GRAPHICS = 0x01
I2C_RDWR = 0x0707
I2C_M_RD = 0x0001

# Input event constants
EV_KEY = 0x01
KEY_POWER = 116
INPUT_EVENT_FMT = "llHHi"
INPUT_EVENT_SIZE = struct.calcsize(INPUT_EVENT_FMT)

# ---------------------------------------------------------------------------
# Color palette (Dark NOC Industrial)
# ---------------------------------------------------------------------------
C_BG = (11, 15, 23)
C_CARD = (19, 26, 38)
C_CARD_ALT = (24, 33, 49)
C_BORDER = (36, 49, 71)
C_TEXT = (232, 239, 249)
C_MUTED = (128, 146, 174)
C_DIM = (84, 99, 124)
C_BLUE = (56, 189, 248)
C_BLUE_DK = (20, 56, 84)
C_GREEN = (34, 197, 94)
C_GREEN_DK = (18, 61, 38)
C_AMBER = (245, 158, 11)
C_AMBER_DK = (74, 48, 14)
C_RED = (239, 68, 68)
C_RED_DK = (76, 22, 28)
C_PURPLE = (168, 85, 247)
C_TRACK = (30, 41, 59)
C_KEY = (30, 40, 56)
C_KEY_SPEC = (41, 55, 77)
C_KEY_ACT = (56, 189, 248)
C_TERM_BG = (8, 12, 18)

ANSI_COLORS = {
    "default": (226, 234, 245),
    "black": (30, 41, 59),
    "red": (248, 113, 113),
    "green": (74, 222, 128),
    "brown": (251, 191, 36),
    "yellow": (253, 224, 71),
    "blue": (96, 165, 250),
    "magenta": (192, 132, 252),
    "cyan": (34, 211, 238),
    "white": (241, 245, 249),
    "brightblack": (100, 116, 139),
    "brightred": (252, 165, 165),
    "brightgreen": (134, 239, 172),
    "brightyellow": (254, 240, 138),
    "brightblue": (147, 197, 253),
    "brightmagenta": (216, 180, 254),
    "brightcyan": (103, 232, 249),
    "brightwhite": (255, 255, 255),
}


def load_fonts():
    sans = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
    sans_b = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
    mono = "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf"
    mono_b = "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf"
    return {
        "title": ImageFont.truetype(sans_b, 26),
        "h2": ImageFont.truetype(sans_b, 20),
        "body": ImageFont.truetype(sans, 19),
        "body_b": ImageFont.truetype(sans_b, 19),
        "small": ImageFont.truetype(sans, 16),
        "small_b": ImageFont.truetype(sans_b, 16),
        "tiny": ImageFont.truetype(sans, 14),
        "big": ImageFont.truetype(sans_b, 38),
        "btn": ImageFont.truetype(sans_b, 21),
        "key": ImageFont.truetype(sans_b, 24),
        "key_sm": ImageFont.truetype(sans_b, 17),
        "mono": ImageFont.truetype(mono, 18),
        "mono_sm": ImageFont.truetype(mono, 16),
        "mono_b": ImageFont.truetype(mono_b, 18),
    }


# ---------------------------------------------------------------------------
# Low-level hardware helpers
# ---------------------------------------------------------------------------
class _I2CMsg(ctypes.Structure):
    _fields_ = [
        ("addr", ctypes.c_uint16),
        ("flags", ctypes.c_uint16),
        ("len", ctypes.c_uint16),
        ("buf", ctypes.POINTER(ctypes.c_uint8)),
    ]


class _I2CRdwrData(ctypes.Structure):
    _fields_ = [
        ("msgs", ctypes.POINTER(_I2CMsg)),
        ("nmsgs", ctypes.c_uint32),
    ]


class FT8057Touch:
    """Direct I2C touch reader for FocalTech FT8057S (0x38 on i2c-3)."""

    def __init__(self, bus=TOUCH_BUS, addr=TOUCH_ADDR):
        self.bus = bus
        self.addr = addr
        self.fd = None
        self.down = False
        self.last_xy = (0, 0)

    def open(self):
        if self.fd is None:
            try:
                self.fd = os.open(self.bus, os.O_RDWR)
            except OSError:
                self.fd = None

    def close(self):
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None
        self.down = False

    def poll(self):
        """Return ('down', x, y), ('up', x, y), or None."""
        if self.fd is None:
            self.open()
            if self.fd is None:
                return None
        wbuf = (ctypes.c_uint8 * 1)(0x02)
        rbuf = (ctypes.c_uint8 * 7)()
        msgs = (_I2CMsg * 2)(
            _I2CMsg(self.addr, 0, 1, wbuf),
            _I2CMsg(self.addr, I2C_M_RD, 7, rbuf),
        )
        data = _I2CRdwrData(msgs, 2)
        try:
            fcntl.ioctl(self.fd, I2C_RDWR, data)
        except OSError:
            return None

        td = rbuf[0] & 0x0F
        ev = (rbuf[1] >> 6) & 0x03
        x = ((rbuf[1] & 0x0F) << 8) | rbuf[2]
        y = ((rbuf[3] & 0x0F) << 8) | rbuf[4]

        if td > 0 and td <= 10 and ev in (0, 2) and 0 <= x < W and 0 <= y < H:
            self.last_xy = (x, y)
            if not self.down:
                self.down = True
                return ("down", x, y)
            return ("move", x, y)
        else:
            if self.down:
                self.down = False
                return ("up", self.last_xy[0], self.last_xy[1])
            return None


def find_power_key_dev():
    for p in sorted(glob.glob("/sys/class/input/event*/device/name")):
        try:
            if "gpio-keys" in open(p).read().strip():
                ev = os.path.basename(os.path.dirname(os.path.dirname(p)))
                return f"/dev/input/{ev}"
        except OSError:
            pass
    return "/dev/input/event1"


def screen_is_on():
    try:
        br = int(open(f"{BL_DIR}/brightness").read().strip())
        pw = int(open(f"{BL_DIR}/bl_power").read().strip())
        return br > 0 and pw == 0
    except OSError:
        return False


def screen_set(on: bool, level: int = 120):
    try:
        if on:
            if os.path.exists("/sys/class/graphics/fb0/blank"):
                open("/sys/class/graphics/fb0/blank", "w").write("0")
            open(f"{BL_DIR}/bl_power", "w").write("0")
            open(f"{BL_DIR}/brightness", "w").write(str(level))
        else:
            open(f"{BL_DIR}/brightness", "w").write("0")
            open(f"{BL_DIR}/bl_power", "w").write("4")
            if os.path.exists("/sys/class/graphics/fb0/blank"):
                open("/sys/class/graphics/fb0/blank", "w").write("4")
    except OSError:
        pass


def set_tty_graphics(enable: bool):
    try:
        fd = os.open(TTY_PATH, os.O_RDWR)
        fcntl.ioctl(fd, KDSETMODE, KD_GRAPHICS if enable else KD_TEXT)
        os.close(fd)
    except OSError:
        pass


class Framebuffer:
    def __init__(self, path=FB_PATH):
        self.fd = os.open(path, os.O_RDWR)
        self.size = W * H * 4
        self.mm = mmap.mmap(self.fd, self.size, mmap.MAP_SHARED, mmap.PROT_WRITE | mmap.PROT_READ)

    def blit(self, img: Image.Image):
        raw = img.convert("RGB").tobytes("raw", "BGRX")
        self.mm.seek(0)
        self.mm.write(raw)

    def close(self):
        self.mm.close()
        os.close(self.fd)


# ---------------------------------------------------------------------------
# Telemetry Collector
# ---------------------------------------------------------------------------
class Telemetry:
    def __init__(self):
        self.prev_cpu = {}
        self.prev_gpu = None
        self.last_slow = 0.0
        self.slow_cache = {
            "docker_up": 0,
            "docker_tot": 0,
            "wifi_ssid": "",
            "wifi_ip": "",
            "wifi_sig": "",
            "lte_ip": "",
            "procs": {},
        }
        self.data = {}
        self.refresh(force_slow=True)

    def _read(self, path, default=""):
        try:
            return open(path).read().strip()
        except OSError:
            return default

    def _cpu_usage(self):
        cur = {}
        usages = {}
        for line in self._read("/proc/stat").splitlines():
            if not line.startswith("cpu"):
                continue
            parts = line.split()
            name = parts[0]
            if name == "cpu" or name[3:].isdigit():
                vals = [int(x) for x in parts[1:8]]
                idle = vals[3] + vals[4]
                total = sum(vals)
                cur[name] = (idle, total)
                if name in self.prev_cpu:
                    pi, pt = self.prev_cpu[name]
                    dt = total - pt
                    di = idle - pi
                    usages[name] = max(0.0, min(100.0, 100.0 * (dt - di) / dt)) if dt > 0 else 0.0
                else:
                    usages[name] = 0.0
        self.prev_cpu = cur
        return usages

    def _slow_refresh(self):
        c = dict(self.slow_cache)
        # WiFi SSID + frequency via wpa_cli (reliable on sc23xx)
        try:
            out = subprocess.check_output(["wpa_cli", "-i", "wlan0", "status"], text=True, timeout=1.5, stderr=subprocess.DEVNULL)
            ssid, freq = "", ""
            for l in out.splitlines():
                if l.startswith("ssid="):
                    ssid = l.split("=", 1)[1].strip()
                elif l.startswith("freq="):
                    freq = l.split("=", 1)[1].strip()
            c["wifi_ssid"] = ssid
            c["wifi_sig"] = f"({freq} MHz)" if freq else ""
        except Exception:
            c["wifi_ssid"] = ""
            c["wifi_sig"] = ""
        try:
            out = subprocess.check_output(["ip", "-4", "-br", "addr", "show", "wlan0"], text=True, timeout=1.5)
            parts = out.split()
            c["wifi_ip"] = parts[2].split("/")[0] if len(parts) >= 3 else ""
        except Exception:
            c["wifi_ip"] = ""
        try:
            out = subprocess.check_output(["ip", "-4", "-br", "addr", "show", "wwan0"], text=True, timeout=1.5, stderr=subprocess.DEVNULL)
            parts = out.split()
            c["lte_ip"] = parts[2].split("/")[0] if len(parts) >= 3 else ""
        except Exception:
            c["lte_ip"] = ""
        # Docker count
        try:
            out = subprocess.check_output(["docker", "ps", "-a", "--format", "{{.Status}}"], text=True, timeout=2.0, stderr=subprocess.DEVNULL)
            lines = [l for l in out.splitlines() if l.strip()]
            c["docker_tot"] = len(lines)
            c["docker_up"] = sum(1 for l in lines if l.startswith("Up"))
        except Exception:
            pass
        # Key native services
        procs = {}
        try:
            out = subprocess.check_output(["ps", "-eo", "args"], text=True, timeout=1.5)
            procs["docker"] = "dockerd" in out
            procs["sshd"] = "sshd" in out
            procs["nvitem"] = "unisoc-nvitem" in out
            procs["batcare"] = "eta6937-care" in out
        except Exception:
            pass
        c["procs"] = procs
        self.slow_cache = c

    def refresh(self, force_slow=False):
        now = time.monotonic()
        if force_slow or now - self.last_slow > 4.0:
            self.last_slow = now
            self._slow_refresh()

        usages = self._cpu_usage()
        freqs = []
        for i in range(8):
            f = self._read(f"/sys/devices/system/cpu/cpu{i}/cpufreq/scaling_cur_freq", "0")
            freqs.append(int(f) // 1000 if f.isdigit() else 0)

        # Thermal
        temps = {}
        for z in sorted(glob.glob("/sys/class/thermal/thermal_zone*")):
            t = self._read(f"{z}/type")
            v = self._read(f"{z}/temp", "0")
            if t and v.lstrip("-").isdigit():
                temps[t] = int(v) / 1000.0
        cpu_temp = max([v for k, v in temps.items() if k != "gpu-thermal"] or [0.0])
        gpu_temp = temps.get("gpu-thermal", cpu_temp)

        # Memory
        mem = {}
        for l in self._read("/proc/meminfo").splitlines():
            k, rest = l.split(":", 1)
            mem[k] = int(rest.strip().split()[0])  # KiB
        mem_tot = mem.get("MemTotal", 1) / 1048576.0
        mem_avail = mem.get("MemAvailable", 0) / 1048576.0
        mem_used = max(0.0, mem_tot - mem_avail)
        swp_tot = mem.get("SwapTotal", 0) / 1048576.0
        swp_used = max(0.0, swp_tot - mem.get("SwapFree", 0) / 1048576.0)

        # Disk
        st = os.statvfs("/")
        d_tot = (st.f_blocks * st.f_frsize) / (1024 ** 3)
        d_free = (st.f_bavail * st.f_frsize) / (1024 ** 3)
        d_used = d_tot - (st.f_bfree * st.f_frsize) / (1024 ** 3)

        # GPU
        g_cur = int(self._read("/sys/class/devfreq/23100000.gpu/cur_freq", "384000000")) // 1_000_000
        g_max = int(self._read("/sys/class/devfreq/23100000.gpu/max_freq", "768000000")) // 1_000_000
        g_state = self._read("/sys/class/drm/card1/device/power/runtime_status", "idle")
        g_act = int(self._read("/sys/class/drm/card1/device/power/runtime_active_time", "0") or "0")
        g_sus = int(self._read("/sys/class/drm/card1/device/power/runtime_suspended_time", "0") or "0")
        g_util = 0.0
        if self.prev_gpu is not None:
            pa, ps = self.prev_gpu
            da = g_act - pa
            dt = da + (g_sus - ps)
            if dt > 0:
                g_util = max(0.0, min(100.0, 100.0 * da / dt))
        self.prev_gpu = (g_act, g_sus)

        # Battery (read voltage, current, capacity WITHOUT reading 'status' to avoid FGU log spam)
        fgu = "/sys/class/power_supply/sc27xx-fgu"
        bat_pct = int(self._read(f"{fgu}/capacity", "0") or "0")
        bat_uv = int(self._read(f"{fgu}/voltage_now", "0") or "0")
        bat_ua = int(self._read(f"{fgu}/current_now", "0") or "0")
        bat_v = bat_uv / 1_000_000.0
        bat_ma = bat_ua / 1000.0
        if bat_ma > 60:
            chg_state = "CHARGING"
        elif bat_ma < -60:
            chg_state = "DISCHARGING"
        elif bat_v >= 4.03:
            chg_state = "4.10V CARE HOLD"
        else:
            chg_state = "IDLE / AC"

        # Uptime & Load
        up_s = int(float(self._read("/proc/uptime", "0").split()[0]))
        up_d, rem = divmod(up_s, 86400)
        up_h, rem = divmod(rem, 3600)
        up_m = rem // 60
        up_str = f"{up_d}d {up_h}h {up_m}m" if up_d else f"{up_h}h {up_m:02d}m"
        load = " ".join(self._read("/proc/loadavg", "0 0 0").split()[:3])

        self.data = {
            "time": time.strftime("%H:%M:%S"),
            "uptime": up_str,
            "load": load,
            "cpu_total": usages.get("cpu", 0.0),
            "cores": [usages.get(f"cpu{i}", 0.0) for i in range(8)],
            "freqs": freqs,
            "cpu_temp": cpu_temp,
            "gpu_temp": gpu_temp,
            "gpu_cur": g_cur,
            "gpu_max": g_max,
            "gpu_util": g_util,
            "gpu_state": g_state,
            "mem_used": mem_used,
            "mem_tot": mem_tot,
            "mem_avail": mem_avail,
            "swp_used": swp_used,
            "swp_tot": swp_tot,
            "disk_used": d_used,
            "disk_tot": d_tot,
            "disk_free": d_free,
            "bat_pct": bat_pct,
            "bat_v": bat_v,
            "bat_ma": bat_ma,
            "chg_state": chg_state,
            **self.slow_cache,
        }
        return self.data


# ---------------------------------------------------------------------------
# Embedded PTY Terminal (pyte + real bash)
# ---------------------------------------------------------------------------
class EmbeddedTerminal:
    COLS = 60
    ROWS = 34

    def __init__(self, username=None):
        self.username = username or os.environ.get("UI_USER", "root")
        self.screen = pyte.Screen(self.COLS, self.ROWS)
        self.stream = pyte.ByteStream(self.screen)
        self.master_fd = None
        self.child_pid = None
        self.dirty = True

    def ensure_started(self):
        if self.master_fd is not None:
            try:
                pid, _ = os.waitpid(self.child_pid, os.WNOHANG)
                if pid == 0:
                    return
            except ChildProcessError:
                pass
            self.close()

        pid, fd = pty.fork()
        if pid == 0:
            try:
                pw = pwd.getpwnam(self.username)
                os.initgroups(pw.pw_name, pw.pw_gid)
                os.setgid(pw.pw_gid)
                os.setuid(pw.pw_uid)
                os.chdir(pw.pw_dir)
                env = {
                    "HOME": pw.pw_dir,
                    "USER": pw.pw_name,
                    "LOGNAME": pw.pw_name,
                    "SHELL": "/bin/bash",
                    "TERM": "xterm-256color",
                    "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
                    "LANG": "C.UTF-8",
                }
            except KeyError:
                env = dict(os.environ, TERM="xterm-256color")
            os.execvpe("/bin/bash", ["-bash"], env)
        else:
            self.child_pid = pid
            self.master_fd = fd
            winsize = struct.pack("HHHH", self.ROWS, self.COLS, 0, 0)
            fcntl.ioctl(fd, termios.TIOCSWINSZ, winsize)
            fl = fcntl.fcntl(fd, fcntl.F_GETFL)
            fcntl.fcntl(fd, fcntl.F_SETFL, fl | os.O_NONBLOCK)
            self.dirty = True

    def pump(self):
        if self.master_fd is None:
            return False
        got = False
        for _ in range(16):
            r, _, _ = select.select([self.master_fd], [], [], 0)
            if not r:
                break
            try:
                data = os.read(self.master_fd, 4096)
                if not data:
                    self.close()
                    self.ensure_started()
                    break
                self.stream.feed(data)
                got = True
                self.dirty = True
            except OSError:
                break
        return got

    def write(self, data: bytes):
        self.ensure_started()
        try:
            os.write(self.master_fd, data)
            self.dirty = True
        except OSError:
            pass

    def close(self):
        if self.master_fd is not None:
            try:
                os.close(self.master_fd)
            except OSError:
                pass
            self.master_fd = None
        if self.child_pid is not None:
            try:
                os.kill(self.child_pid, signal.SIGHUP)
            except OSError:
                pass
            self.child_pid = None


# ---------------------------------------------------------------------------
# UI Renderer & Touch Router
# ---------------------------------------------------------------------------
class HotwavUI:
    def __init__(self):
        self.fonts = load_fonts()
        self.fb = Framebuffer()
        self.touch = FT8057Touch()
        self.tel = Telemetry()
        self.term = EmbeddedTerminal()
        self.tab = "dash"  # "dash" or "term"
        self.confirm = None  # None, "reboot", "poweroff"
        self.toast = ""
        self.toast_until = 0.0
        self.shift = False
        self.ctrl = False
        self.sym = False
        self.pressed_id = None
        self.buttons = []  # list of (x1, y1, x2, y2, id, callback)
        self.lte_busy = False

    def set_toast(self, msg, secs=3.0):
        self.toast = msg
        self.toast_until = time.monotonic() + secs

    def _bar(self, d, x, y, w, h, pct, fg, bg=C_TRACK):
        r = h // 2
        d.rounded_rectangle([x, y, x + w, y + h], radius=r, fill=bg)
        fw = int(w * max(0.0, min(100.0, pct)) / 100.0)
        if fw > 2:
            d.rounded_rectangle([x, y, x + max(fw, h), y + h], radius=r, fill=fg)

    def _pct_color(self, pct):
        if pct >= 85:
            return C_RED
        if pct >= 60:
            return C_AMBER
        return C_BLUE

    def _btn(self, d, x1, y1, x2, y2, label, bid, cb, fill=C_CARD_ALT, border=C_BORDER, text_c=C_TEXT, font_k="btn", radius=14):
        is_p = (self.pressed_id == bid)
        f_col = C_BLUE if is_p else fill
        t_col = C_BG if is_p else text_c
        d.rounded_rectangle([x1, y1, x2, y2], radius=radius, fill=f_col, outline=border, width=2)
        f = self.fonts[font_k]
        bb = d.textbbox((0, 0), label, font=f)
        tw, th = bb[2] - bb[0], bb[3] - bb[1]
        d.text(((x1 + x2 - tw) // 2, (y1 + y2 - th) // 2 - bb[1]), label, font=f, fill=t_col)
        self.buttons.append((x1, y1, x2, y2, bid, cb))

    def _draw_header(self, d, t):
        # Top safe area y=0..46 for camera teardrop notch & rounded corners
        y = 48
        d.text((22, y), "HOTWAV-13P", font=self.fonts["title"], fill=C_TEXT)
        d.text((22, y + 32), f"up {t['uptime']}  ·  load {t['load']}", font=self.fonts["tiny"], fill=C_MUTED)

        # Clock right-aligned
        clk = t["time"]
        bb = d.textbbox((0, 0), clk, font=self.fonts["title"])
        d.text((W - 22 - (bb[2] - bb[0]), y), clk, font=self.fonts["title"], fill=C_BLUE)

        # WiFi mini pill right
        wtxt = t["wifi_ip"] if t["wifi_ip"] else "NO WIFI"
        wcol = C_GREEN if t["wifi_ip"] else C_RED
        bb2 = d.textbbox((0, 0), wtxt, font=self.fonts["small_b"])
        d.text((W - 22 - (bb2[2] - bb2[0]), y + 31), wtxt, font=self.fonts["small_b"], fill=wcol)

        # Tab bar y=108..156
        ty1, ty2 = 108, 156
        self._btn(
            d, 20, ty1, 352, ty2, "DASHBOARD", "tab_dash",
            lambda: self._switch_tab("dash"),
            fill=C_BLUE_DK if self.tab == "dash" else C_CARD,
            border=C_BLUE if self.tab == "dash" else C_BORDER,
            text_c=C_BLUE if self.tab == "dash" else C_MUTED,
            font_k="h2", radius=12,
        )
        self._btn(
            d, 368, ty1, 700, ty2, ">_ TERMINAL", "tab_term",
            lambda: self._switch_tab("term"),
            fill=C_BLUE_DK if self.tab == "term" else C_CARD,
            border=C_BLUE if self.tab == "term" else C_BORDER,
            text_c=C_BLUE if self.tab == "term" else C_MUTED,
            font_k="h2", radius=12,
        )

    def _switch_tab(self, tab):
        self.tab = tab
        if tab == "term":
            self.term.ensure_started()

    def _toggle_lte(self):
        if self.lte_busy:
            return
        self.lte_busy = True
        is_up = bool(self.tel.data.get("lte_ip"))
        self.set_toast("Stopping 4G LTE..." if is_up else "Starting 4G LTE...", 5.0)

        def worker():
            try:
                cmd = ["/usr/local/sbin/modem-up.sh", "down" if is_up else "up", "internet"]
                subprocess.run(cmd, timeout=25, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                self.tel.refresh(force_slow=True)
                self.set_toast("4G LTE OFF" if is_up else f"4G LTE: {self.tel.data.get('lte_ip') or 'FAILED'}", 3.5)
            except Exception as e:
                self.set_toast(f"LTE err: {e}", 3.5)
            finally:
                self.lte_busy = False

        threading.Thread(target=worker, daemon=True).start()

    def _draw_dashboard(self, d, t):
        # 1. CPU CARD (y=172..460)
        cx1, cy1, cx2, cy2 = 20, 172, 700, 456
        d.rounded_rectangle([cx1, cy1, cx2, cy2], radius=16, fill=C_CARD, outline=C_BORDER, width=2)
        d.text((38, cy1 + 14), f"CPU  {t['cpu_total']:.0f}%", font=self.fonts["h2"], fill=C_TEXT)
        t_col = C_RED if t["cpu_temp"] >= 68 else (C_AMBER if t["cpu_temp"] >= 55 else C_GREEN)
        t_str = f"SoC {t['cpu_temp']:.0f}°C  ·  T606 8-Core"
        bb = d.textbbox((0, 0), t_str, font=self.fonts["small_b"])
        d.text((cx2 - 18 - (bb[2] - bb[0]), cy1 + 17), t_str, font=self.fonts["small_b"], fill=t_col)

        for i in range(8):
            col = i // 4
            row = i % 4
            bx = 38 + col * 332
            by = cy1 + 56 + row * 54
            pct = t["cores"][i]
            mhz = t["freqs"][i]
            tag = "A75" if i >= 6 else "A55"
            d.text((bx, by), f"C{i} {tag}", font=self.fonts["small_b"], fill=C_BLUE if i >= 6 else C_MUTED)
            mstr = f"{pct:4.0f}%  {mhz:4d}MHz"
            bb = d.textbbox((0, 0), mstr, font=self.fonts["mono_sm"])
            d.text((bx + 312 - (bb[2] - bb[0]), by), mstr, font=self.fonts["mono_sm"], fill=C_TEXT)
            self._bar(d, bx, by + 24, 312, 14, pct, C_PURPLE if i >= 6 else self._pct_color(pct))

        # 2. RAM & UFS CARD (y=472..668)
        ry1, ry2 = 472, 668
        d.rounded_rectangle([20, ry1, 700, ry2], radius=16, fill=C_CARD, outline=C_BORDER, width=2)
        ram_pct = 100.0 * t["mem_used"] / max(t["mem_tot"], 0.1)
        d.text((38, ry1 + 14), "MEMORY", font=self.fonts["h2"], fill=C_TEXT)
        rstr = f"{t['mem_used']:.2f} / {t['mem_tot']:.2f} GiB  ({t['mem_avail']:.2f}G free)"
        bb = d.textbbox((0, 0), rstr, font=self.fonts["small_b"])
        d.text((682 - (bb[2] - bb[0]), ry1 + 17), rstr, font=self.fonts["small_b"], fill=C_GREEN if ram_pct < 70 else C_AMBER)
        self._bar(d, 38, ry1 + 48, 644, 18, ram_pct, C_GREEN if ram_pct < 70 else C_AMBER)
        d.text((38, ry1 + 74), f"Swap (zram): {t['swp_used']:.2f} / {t['swp_tot']:.2f} GiB", font=self.fonts["tiny"], fill=C_MUTED)

        dsk_pct = 100.0 * t["disk_used"] / max(t["disk_tot"], 0.1)
        d.text((38, ry1 + 110), "UFS 2.2 DISK", font=self.fonts["h2"], fill=C_TEXT)
        dstr = f"{t['disk_used']:.1f} / {t['disk_tot']:.0f} GiB  ({t['disk_free']:.0f}G free)"
        bb = d.textbbox((0, 0), dstr, font=self.fonts["small_b"])
        d.text((682 - (bb[2] - bb[0]), ry1 + 113), dstr, font=self.fonts["small_b"], fill=C_TEXT)
        self._bar(d, 38, ry1 + 144, 644, 18, dsk_pct, C_BLUE)

        # 3. GPU & BATTERY SPLIT CARDS (y=684..940)
        gy1, gy2 = 684, 940
        # GPU left (x=20..352)
        d.rounded_rectangle([20, gy1, 352, gy2], radius=16, fill=C_CARD, outline=C_BORDER, width=2)
        d.text((38, gy1 + 14), "GPU Mali-G57", font=self.fonts["h2"], fill=C_TEXT)
        d.text((38, gy1 + 52), f"{t['gpu_cur']} MHz", font=self.fonts["big"], fill=C_PURPLE)
        d.text((38, gy1 + 104), f"Max {t['gpu_max']} MHz  ·  {t['gpu_temp']:.0f}°C", font=self.fonts["small"], fill=C_MUTED)
        d.text((38, gy1 + 136), f"Load: {t['gpu_util']:.0f}%  ({t['gpu_state']})", font=self.fonts["small_b"], fill=C_TEXT)
        self._bar(d, 38, gy1 + 168, 296, 16, t["gpu_util"], C_PURPLE)
        d.text((38, gy1 + 200), "devfreq: simple_ondemand", font=self.fonts["tiny"], fill=C_DIM)

        # BATTERY right (x=368..700)
        d.rounded_rectangle([368, gy1, 700, gy2], radius=16, fill=C_CARD, outline=C_BORDER, width=2)
        d.text((386, gy1 + 14), "POWER & BATTERY", font=self.fonts["h2"], fill=C_TEXT)
        bcol = C_GREEN if t["bat_pct"] >= 35 else (C_AMBER if t["bat_pct"] >= 18 else C_RED)
        d.text((386, gy1 + 52), f"{t['bat_pct']}%", font=self.fonts["big"], fill=bcol)
        d.text((496, gy1 + 60), f"{t['bat_v']:.3f} V", font=self.fonts["h2"], fill=C_TEXT)
        d.text((496, gy1 + 86), f"{t['bat_ma']:+.0f} mA", font=self.fonts["small_b"], fill=C_BLUE if t["bat_ma"] >= -15 else C_AMBER)
        self._bar(d, 386, gy1 + 126, 296, 18, t["bat_pct"], bcol)
        st_col = C_GREEN if "CARE" in t["chg_state"] or "CHARGING" in t["chg_state"] else C_AMBER
        d.rounded_rectangle([386, gy1 + 160, 682, gy1 + 196], radius=10, fill=C_GREEN_DK if st_col == C_GREEN else C_AMBER_DK)
        bb = d.textbbox((0, 0), t["chg_state"], font=self.fonts["small_b"])
        d.text((386 + (296 - (bb[2] - bb[0])) // 2, gy1 + 168), t["chg_state"], font=self.fonts["small_b"], fill=st_col)
        d.text((386, gy1 + 206), "ETA6937 limit: 4.10V 24/7", font=self.fonts["tiny"], fill=C_DIM)

        # 4. NETWORK & SERVICES CARD (y=956..1188)
        ny1, ny2 = 956, 1188
        d.rounded_rectangle([20, ny1, 700, ny2], radius=16, fill=C_CARD, outline=C_BORDER, width=2)
        d.text((38, ny1 + 14), "NETWORK & SERVICES", font=self.fonts["h2"], fill=C_TEXT)
        ssid = t["wifi_ssid"] or "Disconnected"
        d.text((38, ny1 + 50), f"WiFi:  {ssid}   {t['wifi_sig']}", font=self.fonts["body"], fill=C_GREEN if t["wifi_ip"] else C_RED)
        d.text((38, ny1 + 80), f"IPv4:  {t['wifi_ip'] or '-'}   |   LTE: {t['lte_ip'] or 'standby'}", font=self.fonts["small"], fill=C_TEXT)
        doc_ok = (t["docker_tot"] > 0 and t["docker_up"] == t["docker_tot"])
        d.text((38, ny1 + 118), f"Docker:  {t['docker_up']}/{t['docker_tot']} containers UP", font=self.fonts["body_b"], fill=C_GREEN if doc_ok else C_AMBER)

        # Native service pills
        px = 38
        for name, label in [("docker", "docker"), ("sshd", "sshd"), ("nvitem", "modem"), ("batcare", "4.1V care")]:
            ok = t["procs"].get(name, False)
            pw = 152
            d.rounded_rectangle([px, ny1 + 158, px + pw, ny1 + 204], radius=10, fill=C_GREEN_DK if ok else C_RED_DK, outline=C_GREEN if ok else C_RED, width=1)
            txt = f"● {label}" if ok else f"× {label}"
            bb = d.textbbox((0, 0), txt, font=self.fonts["small_b"])
            d.text((px + (pw - (bb[2] - bb[0])) // 2, ny1 + 172), txt, font=self.fonts["small_b"], fill=C_GREEN if ok else C_RED)
            px += pw + 12

        # 5. ACTION BUTTONS DOCK (y=1218..1548)
        # Row 1: Terminal + 4G LTE toggle
        self._btn(
            d, 20, 1218, 352, 1300, ">_ Open Terminal", "btn_term",
            lambda: self._switch_tab("term"),
            fill=C_BLUE_DK, border=C_BLUE, text_c=C_BLUE, font_k="btn",
        )
        lte_on = bool(t["lte_ip"])
        self._btn(
            d, 368, 1218, 700, 1300, f"4G LTE: {'ON' if lte_on else 'OFF'}", "btn_lte",
            self._toggle_lte,
            fill=C_GREEN_DK if lte_on else C_CARD_ALT,
            border=C_GREEN if lte_on else C_BORDER,
            text_c=C_GREEN if lte_on else C_TEXT, font_k="btn",
        )

        # Row 2: Screen Off + Reboot + Power Off
        self._btn(
            d, 20, 1322, 236, 1412, "Screen Off", "btn_sleep",
            lambda: self._request_sleep(),
            fill=C_CARD_ALT, border=C_BORDER, text_c=C_TEXT, font_k="btn",
        )
        self._btn(
            d, 252, 1322, 468, 1412, "Reboot", "btn_reboot",
            lambda: setattr(self, "confirm", "reboot"),
            fill=C_AMBER_DK, border=C_AMBER, text_c=C_AMBER, font_k="btn",
        )
        self._btn(
            d, 484, 1322, 700, 1412, "Power Off", "btn_poweroff",
            lambda: setattr(self, "confirm", "poweroff"),
            fill=C_RED_DK, border=C_RED, text_c=C_RED, font_k="btn",
        )

        # Footer hint
        d.text((24, 1446), "Power button: short tap = sleep/wake  ·  hold 4s = power off", font=self.fonts["tiny"], fill=C_DIM)
        d.text((24, 1472), f"Auto-sleep: {AUTO_SLEEP_SECS}s idle  ·  USB rescue: 172.16.42.1", font=self.fonts["tiny"], fill=C_DIM)

    def _draw_terminal(self, d):
        self.term.ensure_started()
        # Terminal viewport y=168..936 (height 768 -> 34 rows * 22px = 748px + padding)
        tx1, ty1, tx2, ty2 = 12, 168, 708, 936
        d.rounded_rectangle([tx1, ty1, tx2, ty2], radius=12, fill=C_TERM_BG, outline=C_BORDER, width=2)

        f = self.fonts["mono"]
        cw = 11
        ch = 22
        ox, oy = tx1 + 14, ty1 + 10
        scr = self.term.screen

        for r in range(scr.lines):
            row_buf = scr.buffer[r]
            ry = oy + r * ch
            # Group consecutive chars with same fg color for fast rendering
            c = 0
            while c < scr.columns:
                ch_obj = row_buf[c]
                fg = ch_obj.fg
                bg = ch_obj.bg
                rev = ch_obj.reverse
                if rev:
                    fg, bg = bg, fg
                # Draw bg if non-default
                if bg != "default":
                    bc = ANSI_COLORS.get(bg, C_BLUE)
                    d.rectangle([ox + c * cw, ry, ox + (c + 1) * cw, ry + ch], fill=bc)
                # Batch run with same fg and default bg
                if bg == "default":
                    run = [ch_obj.data or " "]
                    c2 = c + 1
                    while c2 < scr.columns:
                        nxt = row_buf[c2]
                        if nxt.fg == ch_obj.fg and nxt.bg == "default" and not nxt.reverse:
                            run.append(nxt.data or " ")
                            c2 += 1
                        else:
                            break
                    s = "".join(run)
                    if s.strip():
                        fc = ANSI_COLORS.get(fg, C_TEXT)
                        d.text((ox + c * cw, ry), s, font=f, fill=fc)
                    c = c2
                else:
                    if ch_obj.data and ch_obj.data != " ":
                        fc = ANSI_COLORS.get(fg, C_BG)
                        d.text((ox + c * cw, ry), ch_obj.data, font=f, fill=fc)
                    c += 1

        # Cursor block
        cur_x = ox + min(scr.cursor.x, scr.columns - 1) * cw
        cur_y = oy + min(scr.cursor.y, scr.lines - 1) * ch
        d.rectangle([cur_x, cur_y + ch - 4, cur_x + cw, cur_y + ch], fill=C_BLUE)

        # Quick helper bar y=946..1006
        qkeys = [
            ("ESC", b"\x1b"),
            ("TAB", b"\t"),
            ("CTRL", "CTRL"),
            ("^C", b"\x03"),
            ("←", b"\x1b[D"),
            ("↓", b"\x1b[B"),
            ("↑", b"\x1b[A"),
            ("→", b"\x1b[C"),
            ("/", b"/"),
            ("-", b"-"),
            ("|", b"|"),
        ]
        n = len(qkeys)
        gap = 5
        kw = (W - 20 - gap * (n - 1)) // n
        qx = 10
        for label, payload in qkeys:
            bid = f"qk_{label}"
            active = (payload == "CTRL" and self.ctrl)
            self._btn(
                d, qx, 946, qx + kw, 1004, label, bid,
                self._make_key_cb(payload),
                fill=C_BLUE_DK if active else C_KEY_SPEC,
                border=C_BLUE if active else C_BORDER,
                text_c=C_BLUE if active else C_TEXT,
                font_k="key_sm", radius=8,
            )
            qx += kw + gap

        # On-screen QWERTY / SYM keyboard y=1014..1560
        if self.sym:
            rows = [
                list("!@#$%^&*()"),
                list("`~_+-={}[]"),
                list(":;\"'<>?,\\"),
                ["ABC"] + list("/.|~`@#") + ["⌫"],
            ]
        else:
            r1 = list("QWERTYUIOP") if self.shift else list("qwertyuiop")
            r2 = list("ASDFGHJKL") if self.shift else list("asdfghjkl")
            r3 = list("ZXCVBNM") if self.shift else list("zxcvbnm")
            rows = [
                list("1234567890"),
                r1,
                r2,
                ["⇧"] + r3 + ["⌫"],
            ]

        ky = 1014
        kh = 96
        for ri, row in enumerate(rows):
            n = len(row)
            pad_x = 10 if ri != 2 else 36
            gap = 6
            kw = (W - 2 * pad_x - gap * (n - 1)) // n
            kx = pad_x
            for ci, label in enumerate(row):
                bid = f"k_{ri}_{ci}_{label}"
                is_spec = label in ("⇧", "⌫", "ABC")
                active = (label == "⇧" and self.shift)
                self._btn(
                    d, kx, ky, kx + kw, ky + kh, label, bid,
                    self._make_key_cb(label, special=is_spec),
                    fill=C_BLUE_DK if active else (C_KEY_SPEC if is_spec else C_KEY),
                    border=C_BLUE if active else C_BORDER,
                    text_c=C_BLUE if active else C_TEXT,
                    font_k="key" if len(label) == 1 else "key_sm",
                    radius=10,
                )
                kx += kw + gap
            ky += kh + 8

        # Bottom keyboard row: [123] [hwstat] [   SPACE   ] [.] [ ⏎ ]
        by1, by2 = ky, ky + 96
        bottom = [
            (10, 118, "ABC" if self.sym else "123", "SYM", C_KEY_SPEC),
            (126, 246, "hwstat", b"hwstat\r", C_KEY_SPEC),
            (254, 496, "SPACE", b" ", C_KEY),
            (504, 574, ".", b".", C_KEY),
            (582, 710, "⏎", b"\r", C_BLUE_DK),
        ]
        for x1, x2, lbl, payload, fill in bottom:
            self._btn(
                d, x1, by1, x2, by2, lbl, f"kb_{lbl}",
                self._make_key_cb(payload, special=(payload == "SYM")),
                fill=fill,
                border=C_BLUE if lbl == "⏎" else C_BORDER,
                text_c=C_BLUE if lbl == "⏎" else C_TEXT,
                font_k="key_sm" if len(lbl) > 1 else "key",
                radius=10,
            )

    def _make_key_cb(self, payload, special=False):
        def cb():
            if payload == "CTRL":
                self.ctrl = not self.ctrl
                return
            if payload == "SYM" or (special and payload == "ABC"):
                self.sym = not self.sym
                return
            if special and payload == "⇧":
                self.shift = not self.shift
                return
            if special and payload == "⌫":
                self.term.write(b"\x7f")
                return
            if isinstance(payload, bytes):
                self.term.write(payload)
                return
            ch = str(payload)
            if self.ctrl and len(ch) == 1:
                code = ord(ch.upper()) - 64
                if 1 <= code <= 26:
                    self.term.write(bytes([code]))
                self.ctrl = False
            else:
                self.term.write(ch.encode("utf-8"))
                if self.shift:
                    self.shift = False
        return cb

    def _draw_confirm_modal(self, d):
        # Dim background slightly with dark overlay box
        mx1, my1, mx2, my2 = 60, 560, 660, 920
        d.rounded_rectangle([mx1 - 8, my1 - 8, mx2 + 8, my2 + 8], radius=24, fill=(4, 7, 12))
        is_rb = (self.confirm == "reboot")
        col = C_AMBER if is_rb else C_RED
        dk = C_AMBER_DK if is_rb else C_RED_DK
        d.rounded_rectangle([mx1, my1, mx2, my2], radius=20, fill=C_CARD, outline=col, width=3)

        title = "Confirm Reboot?" if is_rb else "Confirm Power Off?"
        sub = "All containers will stop cleanly\nand HOTWAV will reboot to Debian." if is_rb else "All containers will stop cleanly\nand the phone will shut down."
        bb = d.textbbox((0, 0), title, font=self.fonts["title"])
        d.text(((mx1 + mx2 - (bb[2] - bb[0])) // 2, my1 + 42), title, font=self.fonts["title"], fill=col)
        d.multiline_text((mx1 + 60, my1 + 112), sub, font=self.fonts["body"], fill=C_TEXT, align="center", spacing=10)

        self._btn(
            d, mx1 + 36, my2 - 116, (mx1 + mx2) // 2 - 12, my2 - 32,
            "Cancel", "mod_cancel", lambda: setattr(self, "confirm", None),
            fill=C_CARD_ALT, border=C_BORDER, text_c=C_TEXT, font_k="btn",
        )
        self._btn(
            d, (mx1 + mx2) // 2 + 12, my2 - 116, mx2 - 36, my2 - 32,
            "REBOOT" if is_rb else "POWER OFF", "mod_ok",
            lambda: self._do_power_action(self.confirm),
            fill=dk, border=col, text_c=col, font_k="btn",
        )

    def _do_power_action(self, action):
        self.confirm = None
        self.set_toast("Rebooting..." if action == "reboot" else "Powering off...", 10.0)
        self.render()
        time.sleep(0.3)
        subprocess.Popen(["systemctl", "reboot" if action == "reboot" else "poweroff"])

    def _request_sleep(self):
        self._sleep_requested = True

    def render(self, save_png=None):
        img = Image.new("RGB", (W, H), C_BG)
        d = ImageDraw.Draw(img)
        self.buttons = []

        t = self.tel.data
        self._draw_header(d, t)
        if self.tab == "dash":
            self._draw_dashboard(d, t)
        else:
            self._draw_terminal(d)

        if self.confirm:
            # Clear underlying buttons so modal captures all taps
            self.buttons = []
            self._draw_confirm_modal(d)

        if self.toast and time.monotonic() < self.toast_until:
            bb = d.textbbox((0, 0), self.toast, font=self.fonts["body_b"])
            tw = bb[2] - bb[0] + 48
            tx1 = (W - tw) // 2
            d.rounded_rectangle([tx1, 1546, tx1 + tw, 1592], radius=14, fill=C_BLUE_DK, outline=C_BLUE, width=2)
            d.text((tx1 + 24, 1558), self.toast, font=self.fonts["body_b"], fill=C_TEXT)

        self.fb.blit(img)
        if save_png:
            img.save(save_png)

    def handle_touch(self, ev):
        kind, x, y = ev
        if kind == "down":
            for x1, y1, x2, y2, bid, cb in reversed(self.buttons):
                if x1 <= x <= x2 and y1 <= y <= y2:
                    self.pressed_id = bid
                    return True
        elif kind == "up":
            pid = self.pressed_id
            self.pressed_id = None
            if pid:
                for x1, y1, x2, y2, bid, cb in reversed(self.buttons):
                    if bid == pid and x1 - 12 <= x <= x2 + 12 and y1 - 12 <= y <= y2 + 12:
                        cb()
                        return True
                return True
        return False

    def run(self):
        self._sleep_requested = False
        key_dev = find_power_key_dev()
        key_fd = os.open(key_dev, os.O_RDONLY | os.O_NONBLOCK)
        pwr_down_t = None
        last_activity = time.monotonic()
        last_dash = 0.0
        awake = screen_is_on()

        if awake:
            set_tty_graphics(True)
            self.tel.refresh(force_slow=True)
            self.render()
        else:
            set_tty_graphics(False)

        while True:
            now = time.monotonic()

            if not awake:
                # Sleep mode: ZERO CPU! Block in select() waiting strictly for KEY_POWER
                self.touch.close()
                r, _, _ = select.select([key_fd], [], [], None)
                if key_fd in r:
                    while True:
                        try:
                            raw = os.read(key_fd, INPUT_EVENT_SIZE)
                            if len(raw) < INPUT_EVENT_SIZE:
                                break
                            _, _, et, code, val = struct.unpack(INPUT_EVENT_FMT, raw)
                            if et == EV_KEY and code == KEY_POWER:
                                if val == 1:
                                    pwr_down_t = time.monotonic()
                                elif val == 0 and pwr_down_t is not None:
                                    held = time.monotonic() - pwr_down_t
                                    pwr_down_t = None
                                    if held >= LONG_PRESS_SECS:
                                        subprocess.Popen(["systemctl", "poweroff"])
                                        return
                                    # Wake up!
                                    awake = True
                                    self._sleep_requested = False
                                    self.confirm = None
                                    last_activity = time.monotonic()
                                    set_tty_graphics(True)
                                    self.tel.refresh(force_slow=True)
                                    self.render()
                                    screen_set(True, 120)
                                    self.touch.open()
                                    break
                        except BlockingIOError:
                            break
                continue

            # Awake mode: poll power key, PTY (if terminal tab), and touch (~40 Hz)
            need_render = False
            watch = [key_fd]
            if self.tab == "term" and self.term.master_fd is not None:
                watch.append(self.term.master_fd)
            r, _, _ = select.select(watch, [], [], 0.025)

            if key_fd in r:
                while True:
                    try:
                        raw = os.read(key_fd, INPUT_EVENT_SIZE)
                        if len(raw) < INPUT_EVENT_SIZE:
                            break
                        _, _, et, code, val = struct.unpack(INPUT_EVENT_FMT, raw)
                        if et == EV_KEY and code == KEY_POWER:
                            if val == 1:
                                pwr_down_t = time.monotonic()
                            elif val == 0 and pwr_down_t is not None:
                                held = time.monotonic() - pwr_down_t
                                pwr_down_t = None
                                if held >= LONG_PRESS_SECS:
                                    subprocess.Popen(["systemctl", "poweroff"])
                                    return
                                self._sleep_requested = True
                    except BlockingIOError:
                        break

            # Touch poll
            tev = self.touch.poll()
            if tev:
                last_activity = time.monotonic()
                if self.handle_touch(tev):
                    need_render = True

            # Terminal output pump
            if self.tab == "term":
                if self.term.pump():
                    need_render = True
                    last_activity = time.monotonic()

            # Periodic dashboard / clock refresh (1 Hz)
            now = time.monotonic()
            if now - last_dash >= 1.0:
                last_dash = now
                self.tel.refresh()
                need_render = True

            if self._sleep_requested or (now - last_activity >= AUTO_SLEEP_SECS):
                awake = False
                self._sleep_requested = False
                self.confirm = None
                self.pressed_id = None
                screen_set(False)
                self.touch.close()
                continue

            if need_render:
                self.render()


if __name__ == "__main__":
    ui = HotwavUI()
    if "--snapshot" in sys.argv:
        # Render both tabs to PNG files for visual verification without keeping screen on
        ui.tel.refresh(force_slow=True)
        ui.tab = "dash"
        ui.render("/tmp/ui_dash.png")
        ui.tab = "term"
        ui.term.ensure_started()
        time.sleep(0.5)
        ui.term.write(b"hwstat | head -n 8\r")
        time.sleep(0.8)
        ui.term.pump()
        ui.render("/tmp/ui_term.png")
        ui.term.close()
        print("Snapshots saved: /tmp/ui_dash.png /tmp/ui_term.png")
        sys.exit(0)
    try:
        ui.run()
    finally:
        set_tty_graphics(False)
        ui.fb.close()

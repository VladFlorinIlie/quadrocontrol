"""Device access: Linux hidraw (real Quadro) and a simulator for UI testing."""
from __future__ import annotations

import fcntl
import glob
import logging
import math
import os
import random
import select
import struct
import threading
import time

from . import protocol as P

log = logging.getLogger(__name__)


def _ioc(direction, typ, nr, size):
    return (direction << 30) | (size << 16) | (ord(typ) << 8) | nr


def HIDIOCSFEATURE(length):
    return _ioc(3, "H", 0x06, length)


def HIDIOCGFEATURE(length):
    return _ioc(3, "H", 0x07, length)


def find_hidraw(sys_root="/sys/class/hidraw") -> list[str]:
    """Return /dev/hidrawN nodes whose HID_ID matches the Quadro."""
    want = f"{P.VENDOR_ID:08X}:{P.PRODUCT_ID:08X}"
    found = []
    for path in sorted(glob.glob(os.path.join(sys_root, "hidraw*"))):
        try:
            with open(os.path.join(path, "device", "uevent")) as f:
                if any(line.strip().upper().endswith(want) for line in f if line.startswith("HID_ID=")):
                    found.append("/dev/" + os.path.basename(path))
        except OSError:
            continue
    return found


class HidrawTransport:
    kind = "hidraw"

    def __init__(self, path: str | None = None):
        self.path = path
        self.fd = None

    def open(self):
        path = self.path
        if not path:
            nodes = find_hidraw()
            if not nodes:
                raise FileNotFoundError("no Aquacomputer Quadro (0c70:f00d) hidraw device found")
            path = nodes[0]
        self.fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
        self.path = path
        log.info("opened %s", path)

    def close(self):
        if self.fd is not None:
            try:
                os.close(self.fd)
            finally:
                self.fd = None

    def read_status(self, timeout=3.0) -> bytes | None:
        """Wait for the next 0x01 input report (the Quadro sends one per second)."""
        deadline = time.monotonic() + timeout
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            r, _, _ = select.select([self.fd], [], [], left)
            if not r:
                return None
            data = os.read(self.fd, 1024)
            if data and data[0] == P.STATUS_REPORT_ID:
                return data

    def get_feature(self, report_id: int, length: int) -> bytes:
        buf = bytearray(length)
        buf[0] = report_id
        n = fcntl.ioctl(self.fd, HIDIOCGFEATURE(length), buf, True)
        return bytes(buf[:n] if n and n > 0 else buf)

    def set_feature(self, data: bytes) -> None:
        buf = bytearray(data)
        fcntl.ioctl(self.fd, HIDIOCSFEATURE(len(buf)), buf, True)


class SimTransport:
    """In-memory Quadro: keeps a settings report and synthesizes status reports from it."""
    kind = "simulator"
    path = "simulator"

    def __init__(self):
        self.settings = P.default_settings()
        self.t0 = time.monotonic()
        self.last = 0.0
        self.temps = [31.0, 29.5, 36.0, 33.0]
        self.out = [50.0] * 4
        self.lock = threading.Lock()

    def open(self):
        pass

    def close(self):
        pass

    def _fan_output(self, i, s):
        f = s["fans"][i]
        src = f["source"]
        t = self.temps[src] if 0 <= src < 4 else None
        if f["mode"] == "manual":
            o = f["power"]
        elif f["mode"] == "curve" and t is not None:
            pts = f["curve"]["points"]
            if t <= pts[0][0]:
                o = pts[0][1]
            elif t >= pts[-1][0]:
                o = pts[-1][1]
            else:
                o = pts[0][1]
                for (t0, p0), (t1, p1) in zip(pts, pts[1:]):
                    if t0 <= t <= t1:
                        o = p0 if t1 == t0 else p0 + (p1 - p0) * (t - t0) / (t1 - t0)
                        break
        elif f["mode"] == "pid" and t is not None:
            o = max(0.0, min(100.0, self.out[i] + (t - f["pid"]["setpoint"]) * 2.0))
        else:
            return f["setup"]["fallback_power"]
        # the Quadro scales the controller output into the fan's min..max range (verified on real hardware)
        mn, mx = f["setup"]["min_power"], f["setup"]["max_power"]
        return mn + o * (mx - mn) / 100.0

    def read_status(self, timeout=3.0):
        wait = 1.0 - (time.monotonic() - self.last)
        if wait > 0:
            time.sleep(min(wait, timeout))
        self.last = time.monotonic()
        with self.lock:
            s = P.decode_settings(self.settings)
        el = time.monotonic() - self.t0
        cooling = [self.out[i] / 100.0 for i in range(4)]
        for i in range(4):
            target = 34 + 4 * math.sin(el / 90 + i) - 6 * cooling[i] + i
            self.temps[i] += (target - self.temps[i]) * 0.05 + random.uniform(-0.05, 0.05)
        buf = bytearray(220)
        buf[0] = P.STATUS_REPORT_ID
        struct.pack_into(">I", buf, P.ST_SERIAL, (12345 << 16) | 54321)
        struct.pack_into(">H", buf, P.ST_FIRMWARE, 1033)
        struct.pack_into(">I", buf, P.ST_POWER_CYCLES, 42)
        struct.pack_into(">I", buf, P.ST_RUNTIME, int(el) + 100000)
        for i in range(4):
            struct.pack_into(">h", buf, P.ST_TEMPS + 2 * i, int(self.temps[i] * 100))
        for i in range(16):
            struct.pack_into(">h", buf, P.ST_SOFT + 2 * i, P.SENSOR_NA)
        struct.pack_into(">h", buf, P.ST_VOLT12, 1213)
        struct.pack_into(">h", buf, P.ST_FLOW, 0)
        for i, off in enumerate(P.ST_FANS):
            o = self._fan_output(i, s)
            self.out[i] += (o - self.out[i]) * 0.5
            rpm = 0 if self.out[i] < 3 else int(s["fans"][i]["setup"]["max_rpm"] * self.out[i] / 100 * random.uniform(0.98, 1.02))
            volt = 12.13 * self.out[i] / 100
            cur = 0.08 * (self.out[i] / 100) ** 2
            struct.pack_into(">hhhhh", buf, off, int(self.out[i] * 100), int(volt * 100), int(cur * 1000),
                             int(volt * cur * 100), rpm)
            mn, mx = s["fans"][i]["setup"]["min_power"], s["fans"][i]["setup"]["max_power"]
            ctrl = (o - mn) * 100.0 / (mx - mn) if mx > mn else o
            struct.pack_into(">h", buf, P.ST_CTRL_LIVE + 8 * i + 6, int(ctrl * 100))
        return bytes(buf)

    def get_feature(self, report_id, length):
        with self.lock:
            if report_id == P.SETTINGS_REPORT_ID:
                return bytes(self.settings)
        raise OSError("unsupported report")

    def set_feature(self, data):
        data = bytes(data)
        if data[0] == P.SETTINGS_REPORT_ID:
            P.check_settings(data)
            with self.lock:
                self.settings = bytearray(data)
        elif data[0] == P.SAVE_REPORT[0]:
            pass
        else:
            raise OSError("unsupported report")

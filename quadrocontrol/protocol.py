"""Aquacomputer QUADRO HID protocol: status report (0x01) and settings report (0x03).

Offsets are absolute (byte 0 is the HID report ID). Layout cross-checked against:
  * Linux mainline drivers/hwmon/aquacomputer_d5next.c (fan ctrl 0x37.., temp offsets 0x0A, flow pulses 0x06)
  * liquidctl driver/aquacomputer.py (fan ctrl blocks 0x36/0x8B/0xE0/0x135, mode byte 0 = direct %)
  * TimSC/quadroctl quadro-interface-v2.md (controller / PID / curve / fan-setup sub-layout)
All multi-byte values are big-endian.
"""
from __future__ import annotations

import struct
from copy import deepcopy

VENDOR_ID = 0x0C70
PRODUCT_ID = 0xF00D

STATUS_REPORT_ID = 0x01
SETTINGS_REPORT_ID = 0x03
SETTINGS_LEN = 0x3C1  # 961
SAVE_REPORT = bytes([0x02, 0x00, 0x00, 0x00, 0x02, 0x00, 0x00, 0x00, 0x00, 0x34, 0xC6])
OP_DELAY = 0.2  # device needs ~200 ms between settings operations (same as kernel driver)

NUM_FANS = 4
NUM_TEMPS = 4
NUM_SOFT = 16
SENSOR_NA = 0x7FFF

# ---- status report (input report 0x01) ----
ST_SERIAL = 0x03
ST_FIRMWARE = 0x0D
ST_POWER_CYCLES = 0x18
ST_RUNTIME = 0x1C
ST_TEMPS = 0x34
ST_SOFT = 0x3C
ST_VOLT12 = 0x6C
ST_FLOW = 0x6E
ST_FANS = (0x70, 0x7D, 0x8A, 0x97)  # 13-byte blocks: pct, volt, mA, cW, rpm, torque, flags
ST_MIN_LEN = 0x97 + 10
ST_CTRL_LIVE = 0xA4  # 8 bytes each (input offset, output offset, scale, output %)
ST_ALARM = 0xCC

# ---- settings report (feature report 0x03) ----
SE_FLOW_PULSES = 0x06          # u16, pulses per litre
SE_TEMP_OFFSETS = 0x0A         # 4 x s16, K x 100
SE_FAN_SETUP = 0x12            # 4 x 9 bytes: flags u8, min, max, fallback (%x100), max rpm
SE_FAN_SETUP_STRIDE = 9
SE_CTRL = (0x36, 0x8B, 0xE0, 0x135)  # 85-byte controller blocks
C_MODE, C_POWER, C_SOURCE, C_PID, C_CURVE_START, C_CURVE_T, C_CURVE_P = 0x00, 0x01, 0x03, 0x05, 0x13, 0x15, 0x35
CURVE_POINTS = 16

FLAG_HOLD_MIN = 0x01
FLAG_START_BOOST = 0x02

MODE_MANUAL, MODE_PID, MODE_CURVE = 0, 1, 2
MODE_NAMES = {MODE_MANUAL: "manual", MODE_PID: "pid", MODE_CURVE: "curve"}
MODE_IDS = {v: k for k, v in MODE_NAMES.items()}


class ProtocolError(Exception):
    pass


def crc16_usb(data: bytes) -> int:
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc ^ 0xFFFF


def _s16(buf, off):
    return struct.unpack_from(">h", buf, off)[0]


def _u16(buf, off):
    return struct.unpack_from(">H", buf, off)[0]


def _put_s16(buf, off, val):
    struct.pack_into(">h", buf, off, int(round(val)))


def _put_u16(buf, off, val):
    struct.pack_into(">H", buf, off, int(round(val)))


def source_name(src: int) -> str:
    if src < 0:
        return "none"
    if src < NUM_TEMPS:
        return f"temp{src + 1}"
    if src < NUM_TEMPS + NUM_SOFT:
        return f"soft{src - NUM_TEMPS + 1}"
    return f"src{src}"


# ---------------------------------------------------------------- status
def decode_status(buf: bytes) -> dict:
    if len(buf) < ST_MIN_LEN or buf[0] != STATUS_REPORT_ID:
        raise ProtocolError(f"bad status report (len {len(buf)})")
    serial_raw = struct.unpack_from(">I", buf, ST_SERIAL)[0]

    def temp(off):
        v = _s16(buf, off)
        return None if v == SENSOR_NA else v / 100.0

    fans = []
    for off in ST_FANS:
        fans.append({
            "output": _s16(buf, off) / 100.0,
            "voltage": _s16(buf, off + 2) / 100.0,
            "current": _s16(buf, off + 4) / 1000.0,   # A (raw mA)
            "power": _s16(buf, off + 6) / 100.0,      # W (raw cW)
            "rpm": _s16(buf, off + 8),
            "flags": buf[off + 12] if len(buf) > off + 12 else 0,
        })
    controllers = []
    for i in range(NUM_FANS):
        off = ST_CTRL_LIVE + i * 8
        if len(buf) >= off + 8:
            controllers.append(_s16(buf, off + 6) / 100.0)
    out = {
        "serial": f"{(serial_raw >> 16) & 0xFFFF:05d}-{serial_raw & 0xFFFF:05d}",
        "firmware": _u16(buf, ST_FIRMWARE),
        "power_cycles": struct.unpack_from(">I", buf, ST_POWER_CYCLES)[0],
        "runtime_s": struct.unpack_from(">I", buf, ST_RUNTIME)[0],
        "temps": [temp(ST_TEMPS + 2 * i) for i in range(NUM_TEMPS)],
        "soft": [temp(ST_SOFT + 2 * i) for i in range(NUM_SOFT)],
        "volt12": _s16(buf, ST_VOLT12) / 100.0,
        "flow_lph": _s16(buf, ST_FLOW) / 10.0,  # raw dL/h
        "fans": fans,
        "controller_out": controllers,
        "alarm_raw": struct.unpack_from(">I", buf, ST_ALARM)[0] if len(buf) >= ST_ALARM + 4 else None,
    }
    return out


# ---------------------------------------------------------------- settings
def check_settings(buf: bytes) -> None:
    if len(buf) < SETTINGS_LEN:
        raise ProtocolError(f"settings report too short ({len(buf)} bytes)")
    if buf[0] != SETTINGS_REPORT_ID:
        raise ProtocolError(f"settings report has id {buf[0]:#x}")
    want = _u16(buf, SETTINGS_LEN - 2)
    got = crc16_usb(bytes(buf[1:SETTINGS_LEN - 2]))
    if want != got:
        raise ProtocolError(f"settings CRC mismatch (stored {want:#06x}, computed {got:#06x})")


def seal_settings(buf: bytearray) -> None:
    _put_u16(buf, SETTINGS_LEN - 2, crc16_usb(bytes(buf[1:SETTINGS_LEN - 2])))


def decode_settings(buf: bytes) -> dict:
    check_settings(buf)
    fans = []
    for i in range(NUM_FANS):
        s = SE_FAN_SETUP + i * SE_FAN_SETUP_STRIDE
        c = SE_CTRL[i]
        flags = buf[s]
        mode_raw = buf[c + C_MODE]
        p = c + C_PID
        fans.append({
            "mode": MODE_NAMES.get(mode_raw, "other"),
            "mode_raw": mode_raw,
            "power": _s16(buf, c + C_POWER) / 100.0,
            "source": _s16(buf, c + C_SOURCE),
            "pid": {
                "setpoint": _s16(buf, p) / 100.0,
                "p": _s16(buf, p + 2), "i": _s16(buf, p + 4), "d": _s16(buf, p + 6),
                "dtn": _s16(buf, p + 8),
                "hysteresis": _s16(buf, p + 10) / 100.0,
                "flags": _u16(buf, p + 12),
            },
            "curve": {
                "start": _s16(buf, c + C_CURVE_START) / 100.0,
                "points": [[_s16(buf, c + C_CURVE_T + 2 * k) / 100.0,
                            _s16(buf, c + C_CURVE_P + 2 * k) / 100.0] for k in range(CURVE_POINTS)],
            },
            "setup": {
                "flags_raw": flags,
                "hold_min": bool(flags & FLAG_HOLD_MIN),
                "start_boost": bool(flags & FLAG_START_BOOST),
                "min_power": _s16(buf, s + 1) / 100.0,
                "max_power": _s16(buf, s + 3) / 100.0,
                "fallback_power": _s16(buf, s + 5) / 100.0,
                "max_rpm": _s16(buf, s + 7),
            },
        })
    return {
        "flow_pulses": _u16(buf, SE_FLOW_PULSES),
        "temp_offsets": [_s16(buf, SE_TEMP_OFFSETS + 2 * i) / 100.0 for i in range(NUM_TEMPS)],
        "fans": fans,
    }


def _pct(v, name):
    v = float(v)
    if not 0.0 <= v <= 100.0:
        raise ValueError(f"{name} must be 0..100 %, got {v}")
    return v * 100


def validate_curve(points) -> list:
    if len(points) != CURVE_POINTS:
        raise ValueError(f"device curve needs exactly {CURVE_POINTS} points")
    pts = [(float(t), float(p)) for t, p in points]
    for k, (t, p) in enumerate(pts):
        if not -20 <= t <= 120:
            raise ValueError(f"curve point {k + 1}: temperature {t} out of range")
        _pct(p, f"curve point {k + 1} power")
        if k and t < pts[k - 1][0]:
            raise ValueError("curve temperatures must be increasing")
    return pts


def apply_fan_patch(buf: bytearray, idx: int, patch: dict) -> None:
    """Patch only known fields of fan `idx`. Keys absent from patch are left untouched."""
    if not 0 <= idx < NUM_FANS:
        raise ValueError("fan index out of range")
    c = SE_CTRL[idx]
    s = SE_FAN_SETUP + idx * SE_FAN_SETUP_STRIDE
    if "mode" in patch:
        mode = patch["mode"]
        if mode not in MODE_IDS:
            raise ValueError(f"unsupported mode {mode!r}")
        buf[c + C_MODE] = MODE_IDS[mode]
    if "power" in patch:
        _put_s16(buf, c + C_POWER, _pct(patch["power"], "power"))
    if "source" in patch:
        src = int(patch["source"])
        if not -1 <= src < NUM_TEMPS + NUM_SOFT:
            raise ValueError("source must be -1 (none), 0-3 (temp) or 4-19 (software sensor)")
        _put_s16(buf, c + C_SOURCE, src)
    if "pid" in patch:
        pid = patch["pid"]
        p = c + C_PID
        if "setpoint" in pid:
            _put_s16(buf, p, float(pid["setpoint"]) * 100)
        for key, off in (("p", 2), ("i", 4), ("d", 6), ("dtn", 8)):
            if key in pid:
                v = int(pid[key])
                if not -32768 <= v <= 32767:
                    raise ValueError(f"PID {key} out of range")
                _put_s16(buf, p + off, v)
        if "hysteresis" in pid:
            _put_s16(buf, p + 10, float(pid["hysteresis"]) * 100)
    if "curve" in patch:
        cv = patch["curve"]
        if "points" in cv:
            for k, (t, pw) in enumerate(validate_curve(cv["points"])):
                _put_s16(buf, c + C_CURVE_T + 2 * k, t * 100)
                _put_s16(buf, c + C_CURVE_P + 2 * k, pw * 100)
        if "start" in cv:
            _put_s16(buf, c + C_CURVE_START, float(cv["start"]) * 100)
    if "setup" in patch:
        st = patch["setup"]
        flags = buf[s]
        if "hold_min" in st:
            flags = (flags | FLAG_HOLD_MIN) if st["hold_min"] else (flags & ~FLAG_HOLD_MIN)
        if "start_boost" in st:
            flags = (flags | FLAG_START_BOOST) if st["start_boost"] else (flags & ~FLAG_START_BOOST)
        buf[s] = flags & 0xFF
        for key, off in (("min_power", 1), ("max_power", 3), ("fallback_power", 5)):
            if key in st:
                _put_s16(buf, s + off, _pct(st[key], key))
        if "max_rpm" in st:
            v = int(st["max_rpm"])
            if not 0 <= v <= 20000:
                raise ValueError("max_rpm out of range")
            _put_s16(buf, s + 7, v)
        mn, mx = _s16(buf, s + 1), _s16(buf, s + 3)
        if mn > mx:
            raise ValueError("min power must be <= max power")


def apply_global_patch(buf: bytearray, patch: dict) -> None:
    if "flow_pulses" in patch:
        v = int(patch["flow_pulses"])
        if not 10 <= v <= 1000:
            raise ValueError("flow pulses must be 10..1000")
        _put_u16(buf, SE_FLOW_PULSES, v)
    if "temp_offsets" in patch:
        offs = patch["temp_offsets"]
        if len(offs) != NUM_TEMPS:
            raise ValueError("need 4 temperature offsets")
        for i, v in enumerate(offs):
            if v is None:
                continue
            v = float(v)
            if not -15 <= v <= 15:
                raise ValueError("temperature offset must be within ±15 K")
            _put_s16(buf, SE_TEMP_OFFSETS + 2 * i, v * 100)


def describe_areas(offsets) -> list:
    """Map changed settings-report offsets to readable areas, e.g. ['fan1 control', 'temp offsets']."""
    areas = []
    for o in offsets:
        if SE_FLOW_PULSES <= o < SE_FLOW_PULSES + 2:
            a = "flow pulses"
        elif SE_TEMP_OFFSETS <= o < SE_TEMP_OFFSETS + 2 * NUM_TEMPS:
            a = "temp offsets"
        elif SE_FAN_SETUP <= o < SE_FAN_SETUP + NUM_FANS * SE_FAN_SETUP_STRIDE:
            a = f"fan{(o - SE_FAN_SETUP) // SE_FAN_SETUP_STRIDE + 1} limits"
        elif SE_CTRL[0] <= o < SE_CTRL[-1] + 0x55:
            a = f"fan{(o - SE_CTRL[0]) // 0x55 + 1} control"
        else:
            a = f"other@{o:#x}"
        if a not in areas:
            areas.append(a)
    return areas


def changed_offsets(a: bytes, b: bytes) -> list:
    return [i for i in range(1, SETTINGS_LEN - 2) if a[i] != b[i]]


def default_settings() -> bytearray:
    """A plausible factory-like settings report, used only by the simulator."""
    buf = bytearray(SETTINGS_LEN)
    buf[0] = SETTINGS_REPORT_ID
    _put_u16(buf, 1, 0x0003)
    _put_u16(buf, SE_FLOW_PULSES, 169)
    temps = [27.0, 28.1, 28.9, 29.8, 30.6, 31.5, 32.3, 33.2, 34.0, 34.9, 35.7, 36.6, 37.4, 38.3, 39.1, 40.0]
    powers = [0, 1.4, 2.8, 5.0, 7.8, 11.2, 15.3, 20.0, 25.3, 31.2, 37.8, 45.0, 52.8, 61.2, 70.3, 80.0]
    for i in range(NUM_FANS):
        s = SE_FAN_SETUP + i * SE_FAN_SETUP_STRIDE
        buf[s] = FLAG_START_BOOST
        _put_s16(buf, s + 1, 500)
        _put_s16(buf, s + 3, 10000)
        _put_s16(buf, s + 5, 10000)
        _put_s16(buf, s + 7, 2000)
        c = SE_CTRL[i]
        buf[c] = MODE_MANUAL
        _put_s16(buf, c + C_POWER, 5000)
        _put_s16(buf, c + C_SOURCE, -1)
        _put_s16(buf, c + C_PID, 4000)
        for k, v in enumerate((2500, 2000, 500, 10, 10)):
            _put_s16(buf, c + C_PID + 2 + 2 * k, v)
        for k in range(CURVE_POINTS):
            _put_s16(buf, c + C_CURVE_T + 2 * k, temps[k] * 100)
            _put_s16(buf, c + C_CURVE_P + 2 * k, powers[k] * 100)
    seal_settings(buf)
    return buf


def copy_settings(buf) -> bytearray:
    return bytearray(deepcopy(bytes(buf)))

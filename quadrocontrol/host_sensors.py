"""Read host temperature sensors from /sys/class/hwmon (CPU, NVMe, drives with drivetemp, ...)."""
from __future__ import annotations

import glob
import os

SKIP_CHIPS = {"quadro"}  # the Quadro's own hwmon (aquacomputer_d5next) — read directly over hidraw instead


def _read(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return None


def scan(root="/sys/class/hwmon") -> dict:
    """Return {id: {"chip", "label", "value"}}; id looks like 'coretemp@coretemp.0/temp1'."""
    out = {}
    for hw in sorted(glob.glob(os.path.join(root, "hwmon*"))):
        chip = _read(os.path.join(hw, "name")) or os.path.basename(hw)
        if chip in SKIP_CHIPS:
            continue
        dev = os.path.realpath(os.path.join(hw, "device"))
        devname = os.path.basename(dev) if os.path.exists(dev) else os.path.basename(hw)
        for inp in sorted(glob.glob(os.path.join(hw, "temp*_input"))):
            base = os.path.basename(inp)[: -len("_input")]
            raw = _read(inp)
            try:
                val = int(raw) / 1000.0
            except (TypeError, ValueError):
                continue
            label = _read(os.path.join(hw, base + "_label")) or base
            sid = f"{chip}@{devname}/{base}"
            out[sid] = {"chip": chip, "label": label, "value": val}
    return out

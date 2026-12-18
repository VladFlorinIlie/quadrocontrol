"""Application core: config, history, software curves, alarms, notifications."""
from __future__ import annotations

import copy
import json
import logging
import os
import threading
import time
import urllib.parse
import urllib.request
from . import host_sensors
from .db import FLUSH_SECONDS, Store, VersionConflict, empty_pending
from . import protocol as P
from .device import QuadroDevice, WriteError

log = logging.getLogger(__name__)

HISTORY_STEP = 5            # seconds between history samples

EXIT_POLICIES = ("device_curve", "power", "keep")


def default_software(i: int) -> dict:
    return {
        "enabled": False,
        "sources": [f"q:temp{i + 1}"],
        "aggregate": "max",
        "points": [[30.0, 25.0], [40.0, 50.0], [50.0, 100.0]],
        "hysteresis": 1.0,
        "step": 3.0,
        "min_interval": 30,
        "fail_power": 100.0,
        "on_exit": "device_curve",
        "exit_power": 70.0,
    }


def default_config() -> dict:
    return {
        "device_name": "Quadro",
        # a channel = one fan output + the temperature sensor shown/used with it
        "channels": [{"name": f"Channel {i + 1}", "fan_name": f"Fan {i + 1}", "sensor": i} for i in range(4)],
        "sensor_names": [f"Sensor {i + 1}" for i in range(4)],   # names of the 4 physical probes
        "pairing_from_device_done": False,   # first connect copies each fan's controller source
        "pairing_ignored": {},               # fan index -> device source the user chose to ignore
        "soft_names": [f"Software sensor {i + 1}" for i in range(16)],
        "software": [default_software(i) for i in range(4)],
        "alarms": {
            "temp_high": [None] * 4,
            "fan_min_rpm": [None] * 4,
            "sensor_missing": True,
            "flow_min": None,
            "repeat_minutes": 60,
        },
        "notify": {"gotify_url": "", "gotify_token": "", "webhook_url": ""},
        "profiles": {},
        "stats": {"writes_total": 0},
    }


def _merge(base, over):
    if isinstance(base, dict) and isinstance(over, dict):
        out = dict(base)
        for k, v in over.items():
            out[k] = _merge(base[k], v) if k in base else v
        return out
    if isinstance(base, list) and isinstance(over, list) and len(base) == len(over) and base and isinstance(base[0], dict):
        return [_merge(b, o) for b, o in zip(base, over)]
    return over


def _migrate(raw: dict) -> dict:
    """v0.1 kept sensor names on channels; they now belong to the physical sensors."""
    chans = raw.get("channels") or []
    if "sensor_names" not in raw and any("sensor_name" in c for c in chans):
        names = [f"Sensor {i + 1}" for i in range(4)]
        for c in chans:
            if "sensor_name" in c and 0 <= int(c.get("sensor", -1)) < 4:
                names[int(c["sensor"])] = c["sensor_name"]
        raw["sensor_names"] = names
    for c in chans:
        c.pop("sensor_name", None)
    return raw


def interp(points, t):
    pts = sorted(points)
    if t <= pts[0][0]:
        return pts[0][1]
    if t >= pts[-1][0]:
        return pts[-1][1]
    for (t0, p0), (t1, p1) in zip(pts, pts[1:]):
        if t0 <= t <= t1:
            return p0 if t1 == t0 else p0 + (p1 - p0) * (t - t0) / (t1 - t0)
    return pts[-1][1]


def validate_software(sw: dict) -> dict:
    sw = _merge(default_software(0), sw)
    pts = [[float(t), float(p)] for t, p in sw["points"]]
    if not 2 <= len(pts) <= 16:
        raise ValueError("software curve needs 2..16 points")
    for t, p in pts:
        if not 0 <= p <= 100:
            raise ValueError("curve power must be 0..100 %")
    if sorted(pts) != pts:
        raise ValueError("curve temperatures must be increasing")
    if not sw["sources"]:
        raise ValueError("pick at least one source sensor")
    if sw["aggregate"] not in ("max", "avg"):
        raise ValueError("aggregate must be max or avg")
    if sw["on_exit"] not in EXIT_POLICIES:
        raise ValueError("bad on_exit policy")
    for k, lo, hi in (("hysteresis", 0, 20), ("step", 0.5, 50), ("min_interval", 5, 3600),
                      ("fail_power", 0, 100), ("exit_power", 0, 100)):
        v = float(sw[k])
        if not lo <= v <= hi:
            raise ValueError(f"{k} must be {lo}..{hi}")
        sw[k] = v
    sw["points"] = pts
    sw["enabled"] = bool(sw["enabled"])
    return sw


class App:
    def __init__(self, transport_factory, config_dir: str, simulated: bool = False):
        self.config_dir = config_dir
        os.makedirs(config_dir, exist_ok=True)
        self.config_path = os.path.join(config_dir, "config.json")
        self.lock = threading.RLock()
        self._cfg_mtime = None
        self.config = self._load_config()
        self.store = Store(os.path.join(config_dir, "quadro.db"))
        self.simulated = simulated
        self.status: dict | None = None
        self.status_time = 0.0
        self._last_hist = 0.0
        self.host: dict = {}
        self._host_time = 0.0
        self.sw_state = [{"ref_t": None, "target": None, "applied": None, "last_write": 0.0,
                          "input": None, "note": ""} for _ in range(4)]
        self.alarms: dict[str, dict] = {}
        self._stall_since = [None] * 4
        self.device = QuadroDevice(transport_factory, os.path.join(config_dir, "backups"), self._on_status,
                                   on_write=self._on_write)
        self._stop = threading.Event()
        self._ctl_backoff = 0.0
        self._counted_writes = 0
        self._tick_lock = threading.Lock()
        self._ctl_thread = threading.Thread(target=self._control_loop, name="software-curves", daemon=True)
        self._maint_thread = threading.Thread(target=self._maintenance_loop, name="maintenance", daemon=True)

    # ------------------------------------------------------------ config
    def _load_config(self) -> dict:
        cfg = default_config()
        try:
            with open(self.config_path) as f:
                raw = json.load(f)
            cfg = _merge(cfg, _migrate(raw))
            self._cfg_mtime = os.stat(self.config_path).st_mtime_ns
        except FileNotFoundError:
            pass
        except Exception as e:  # noqa: BLE001
            log.error("config unreadable (%s), using defaults", e)
        return cfg

    def save_config(self):
        with self.lock:
            tmp = self.config_path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(self.config, f, indent=2)
            os.replace(tmp, self.config_path)
            self._cfg_mtime = os.stat(self.config_path).st_mtime_ns

    def _reload_if_edited(self):
        """Pick up hand edits of config.json made while the app runs (instead of overwriting them)."""
        try:
            m = os.stat(self.config_path).st_mtime_ns
        except FileNotFoundError:
            return
        if self._cfg_mtime is not None and m != self._cfg_mtime:
            try:
                with open(self.config_path) as f:
                    new = _merge(default_config(), _migrate(json.load(f)))
                new["software"] = [validate_software(x) for x in new["software"]]
            except Exception as e:  # noqa: BLE001
                self._cfg_mtime = m
                self.event("error", f"config.json was edited but is invalid, keeping the running config: {e}")
                return
            with self.lock:
                self.config = new
                self._cfg_mtime = m
            self.event("info", "config.json changed on disk, reloaded")

    def event(self, level: str, msg: str):
        try:
            self.store.add_event(level, msg)
        except Exception:  # noqa: BLE001
            log.exception("could not store event")
        getattr(log, "warning" if level != "info" else "info")(msg)

    def _on_write(self, **kw):
        try:
            self.store.add_write(**kw)
        except Exception:  # noqa: BLE001
            log.exception("could not log device write")

    def _maintenance_loop(self):
        last_flush = time.monotonic()
        while not self._stop.wait(30):
            try:
                if time.monotonic() - last_flush >= FLUSH_SECONDS:
                    last_flush = time.monotonic()
                    self.store.maintain()           # one disk transaction per flush interval
                self._reload_if_edited()
                if self.device.connected:
                    before = self.device.settings_raw
                    self.device.refresh_settings()          # read-only GET_FEATURE
                    if before is not None and self.device.settings_raw != before:
                        self.event("info", "Quadro settings changed outside this app (re-read from the device)")
            except Exception:  # noqa: BLE001
                log.exception("maintenance failed")

    # ------------------------------------------------------------ lifecycle
    def start(self):
        self.store.maintain()
        self.device.start()
        self._ctl_thread.start()
        self._maint_thread.start()

    def stop(self):
        self._stop.set()
        if self._ctl_thread.is_alive():
            self._ctl_thread.join(timeout=10)   # never race a last software write against the exit policy
        self._apply_exit_policy()
        self.device.stop()
        self.save_config()
        self.store.close()

    def _apply_exit_policy(self):
        sw = self.config["software"]
        if not any(s["enabled"] for s in sw) or not self.device.connected:
            return

        def mut(buf):
            for i, s in enumerate(sw):
                if not s["enabled"] or s["on_exit"] == "keep":
                    continue
                if s["on_exit"] == "power":
                    P.apply_fan_patch(buf, i, {"mode": "manual", "power": s["exit_power"]})
                else:
                    sensor = self.config["channels"][i]["sensor"]
                    P.apply_fan_patch(buf, i, {"mode": "curve", "source": sensor})
        try:
            self.device.modify(mut, reason="exit", backup=False)
            self._count_write()
            log.info("exit policy applied to software-controlled fans")
        except Exception as e:  # noqa: BLE001
            log.error("could not apply exit policy: %s", e)

    # ------------------------------------------------------------ readings
    def _on_status(self, st: dict):
        now = time.time()
        try:
            self._sync_pairing()          # before publishing the first status: nobody sees an unsynced pairing
        except Exception:  # noqa: BLE001
            log.exception("pairing sync failed")
        with self.lock:
            self.status, self.status_time = st, now
        if now - self._last_hist >= HISTORY_STEP:
            self._last_hist = now
            vals = {"flow": st["flow_lph"]}
            for i in range(4):
                vals[f"temp{i + 1}"] = st["temps"][i]
                vals[f"out{i + 1}"] = st["fans"][i]["output"]
                vals[f"rpm{i + 1}"] = st["fans"][i]["rpm"]
                vals[f"power{i + 1}"] = st["fans"][i]["power"]
            try:
                self.store.add_sample(now, vals)
            except Exception:  # noqa: BLE001
                log.exception("could not store history sample")
        try:
            self._check_alarms(st)
        except Exception:  # noqa: BLE001
            log.exception("alarm check failed")

    def host_sensors(self, max_age=4.0) -> dict:
        if time.monotonic() - self._host_time > max_age:
            try:
                self.host = host_sensors.scan()
            except Exception:  # noqa: BLE001
                log.exception("hwmon scan failed")
            self._host_time = time.monotonic()
        return self.host

    def readings(self) -> dict:
        r = {}
        st = self.status if time.time() - self.status_time < 10 else None
        if st:
            for i, v in enumerate(st["temps"]):
                r[f"q:temp{i + 1}"] = v
            for i, v in enumerate(st["soft"]):
                r[f"q:soft{i + 1}"] = v
            r["q:flow"] = st["flow_lph"]
        for sid, h in self.host_sensors().items():
            r[f"h:{sid}"] = h["value"]
        return r

    def source_catalog(self) -> list:
        cat = []
        ch = self.config["channels"]
        st = self.status or {}
        for i in range(4):
            cat.append({"id": f"q:temp{i + 1}", "group": "Quadro", "label": self.config["sensor_names"][i],
                        "value": (st.get("temps") or [None] * 4)[i]})
        for i in range(16):
            v = (st.get("soft") or [None] * 16)[i]
            if v is not None:
                cat.append({"id": f"q:soft{i + 1}", "group": "Quadro software sensors",
                            "label": self.config["soft_names"][i], "value": v})
        for sid, h in sorted(self.host_sensors().items()):
            cat.append({"id": f"h:{sid}", "group": f"Host · {h['chip']}", "label": h["label"], "value": h["value"]})
        return cat

    # ------------------------------------------------------------ device writes
    def _count_write(self):
        """Add device writes that really happened (modify() skips no-op writes) to the persistent counter."""
        with self.lock:
            new = self.device.writes - self._counted_writes
            self._counted_writes = self.device.writes
            self.config["stats"]["writes_total"] = self.config["stats"].get("writes_total", 0) + new

    def write_fans(self, patches: dict[int, dict], reason="edit") -> dict:
        def mut(buf):
            for i, patch in patches.items():
                P.apply_fan_patch(buf, i, patch)
        s = self.device.modify(mut, reason=reason)
        self._count_write()
        return s

    def set_device_fan(self, i: int, patch: dict) -> dict:
        """User sets a device-side mode/setup for fan i. Any device mode disables software control."""
        with self.lock:
            if "mode" in patch and self.config["software"][i]["enabled"]:
                self.config["software"][i]["enabled"] = False
                self.sw_state[i].update(target=None, applied=None, ref_t=None, note="")
                self.event("info", f"{self.fan_name(i)}: software curve disabled (device mode {patch['mode']})")
        s = self.write_fans({i: patch}, reason=f"fan{i + 1}")
        self.save_config()
        return s

    def commit(self, fans: dict[int, dict], software: dict[int, dict], global_patch: dict | None,
               pairing: dict[int, int] | None = None) -> dict:
        """Send everything staged in the UI as ONE device write, then switch software curves on/off.

        Nothing reaches the device if any part fails validation."""
        sw_new = {i: validate_software(sw) for i, sw in software.items()}
        pairing = {int(i): int(s) for i, s in (pairing or {}).items()}
        if any(not 0 <= i < 4 or not 0 <= s < 4 for i, s in pairing.items()):
            raise ValueError("pairing: fan and sensor must be 0-3")
        for i, patch in fans.items():
            if "mode" in patch and sw_new.get(i, {}).get("enabled"):
                raise ValueError(f"fan {i + 1}: a device mode and an enabled software curve were both staged")
        # dry run on a copy, so a bad value aborts before anything is written
        if self.device.settings_raw:
            probe = bytearray(self.device.settings_raw)
            for i, patch in fans.items():
                P.apply_fan_patch(probe, i, patch)
            if global_patch:
                P.apply_global_patch(probe, global_patch)

        def mut(buf):
            for i, patch in fans.items():
                P.apply_fan_patch(buf, i, patch)
            if global_patch:
                P.apply_global_patch(buf, global_patch)
        result = self.device.settings
        if fans or global_patch:
            result = self.device.modify(mut, reason="send")
            self._count_write()
        with self.lock:
            for i, patch in fans.items():
                if "mode" in patch and self.config["software"][i]["enabled"] and i not in sw_new:
                    self.config["software"][i]["enabled"] = False
                    self.event("info", f"{self.fan_name(i)}: software curve disabled (device mode {patch['mode']})")
            for i, sw in sw_new.items():
                self.config["software"][i] = sw
            for i, sensor in pairing.items():
                self.config["channels"][i]["sensor"] = sensor
            for i in set(fans) | set(sw_new):
                self.sw_state[i].update(ref_t=None, target=None, applied=None, last_write=0.0, note="")
        self.save_config()
        if any(sw["enabled"] for sw in sw_new.values()):
            self._control_tick(force=True)
        return self.device.settings or result

    # ------------------------------------------------------------ server-side send queue
    def get_pending(self) -> dict:
        return self.store.get_pending()

    def set_pending(self, data: dict, version: int | None) -> dict:
        data = {"fans": dict(data.get("fans") or {}), "software": dict(data.get("software") or {}),
                "global": data.get("global") or None, "pairing": dict(data.get("pairing") or {})}
        for k, v in data["pairing"].items():
            if str(k) not in ("0", "1", "2", "3") or v not in (0, 1, 2, 3):
                raise ValueError("queue: pairing must map fan 0-3 to sensor 0-3")
        for part in ("fans", "software"):
            for k in data[part]:
                if str(k) not in ("0", "1", "2", "3"):
                    raise ValueError(f"queue: bad fan index {k!r} (0-3)")
        return self.store.set_pending(data, version)

    def send_pending(self, version: int) -> dict:
        """Send the stored queue as one write; clear it only if the write succeeded."""
        q = self.store.get_pending()
        if q["version"] != version:
            raise VersionConflict(q["version"])
        d = q["data"]
        fans = {int(k): v for k, v in d["fans"].items()}
        software = {int(k): v for k, v in d["software"].items()}
        pairing = {int(k): v for k, v in (d.get("pairing") or {}).items()}
        if not fans and not software and not d.get("global") and not pairing:
            raise ValueError("nothing to send")
        settings = self.commit(fans, software, d.get("global"), pairing)
        self.store.set_pending(empty_pending(), q["version"])
        self.event("info", f"sent {len(set(fans) | set(software) | set(pairing))} fan(s)" + (" + calibration" if d.get("global") else ""))
        return settings

    def set_global(self, patch: dict) -> dict:
        s = self.device.modify(lambda buf: P.apply_global_patch(buf, patch), reason="global")
        self._count_write()
        self.save_config()
        return s

    def set_software(self, i: int, sw: dict) -> dict:
        sw = validate_software(sw)
        with self.lock:
            self.config["software"][i] = sw
            self.sw_state[i].update(ref_t=None, target=None, applied=None, last_write=0.0, note="")
        self.save_config()
        if sw["enabled"]:
            self._control_tick(force=True)
        return sw

    def fan_name(self, i):
        return self.config["channels"][i]["fan_name"]

    def sensor_name(self, j):
        return self.config["sensor_names"][j] if 0 <= j < 4 else f"source {j}"

    # ------------------------------------------------------------ sensor <-> fan pairing vs. the device
    def device_sources(self) -> list:
        """Per fan: the physical sensor (0-3) its on-device curve/PID follows, else None."""
        s = self.device.settings
        if not s:
            return [None] * 4
        return [f["source"] if f["mode"] in ("curve", "pid") and 0 <= f["source"] < 4 else None for f in s["fans"]]

    def _sync_pairing(self):
        """First connect: take the pairing from the Quadro. Later: forget 'ignore' choices that no longer apply."""
        src = self.device_sources()
        if not self.device.settings:
            return
        changed = False
        with self.lock:
            if not self.config.get("pairing_from_device_done"):
                for i, s in enumerate(src):
                    if s is not None and self.config["channels"][i]["sensor"] != s:
                        self.config["channels"][i]["sensor"] = s
                self.config["pairing_from_device_done"] = True
                changed = True
                self.event("info", "Channel pairing taken from the Quadro: " + ", ".join(
                    f"{self.fan_name(i)} ↔ {self.sensor_name(c['sensor'])}" for i, c in enumerate(self.config["channels"])))
            ign = self.config["pairing_ignored"]
            for k in list(ign):
                if src[int(k)] != ign[k]:
                    del ign[k]
                    changed = True
        if changed:
            self.save_config()

    def pairing_conflicts(self) -> list:
        src = self.device_sources()
        ign = self.config["pairing_ignored"]
        q = self.store.get_pending()["data"]
        out = []
        for i, s in enumerate(src):
            app = self.config["channels"][i]["sensor"]
            if s is None or s == app or ign.get(str(i)) == s:
                continue
            # already answered by a queued change (new source for the device, or new pairing for the app)
            staged = q["fans"].get(str(i), {})
            if staged.get("source") == app or (q.get("pairing") or {}).get(str(i)) == s \
                    or ("mode" in staged and staged["mode"] not in ("curve", "pid")):
                continue
            out.append({"fan": i, "device_sensor": s, "app_sensor": app})
        return out

    def resolve_pairing(self, i: int, action: str) -> dict:
        conflict = next((c for c in self.pairing_conflicts() if c["fan"] == i), None)
        if not conflict:
            raise ValueError("no pairing conflict for this fan")
        if action == "use_device":
            with self.lock:
                self.config["channels"][i]["sensor"] = conflict["device_sensor"]
            self.event("info", f"{self.fan_name(i)} now paired with {self.sensor_name(conflict['device_sensor'])} (as on the Quadro)")
        elif action == "keep_app":
            q = self.store.get_pending()
            data = q["data"]
            patch = data["fans"].get(str(i), {})
            patch["source"] = conflict["app_sensor"]
            data["fans"][str(i)] = patch
            self.store.set_pending(data, q["version"])
            self.event("info", f"{self.fan_name(i)}: queued source change to {self.sensor_name(conflict['app_sensor'])} — send it to apply")
        elif action == "ignore":
            with self.lock:
                self.config["pairing_ignored"][str(i)] = conflict["device_sensor"]
        else:
            raise ValueError("action must be use_device, keep_app or ignore")
        self.save_config()
        return {"conflicts": self.pairing_conflicts(), "pending": self.store.get_pending()}

    # ------------------------------------------------------------ software curves
    def _control_loop(self):
        while not self._stop.wait(2.0):
            try:
                self._control_tick()
            except Exception:  # noqa: BLE001
                log.exception("control tick failed")

    def _control_tick(self, force=False):
        with self._tick_lock:
            self._control_tick_locked(force)

    def _control_tick_locked(self, force=False):
        if self._stop.is_set():
            return
        sw_all = self.config["software"]
        if not any(s["enabled"] for s in sw_all) or not self.device.connected or not self.device.settings:
            return
        if not force and time.monotonic() < self._ctl_backoff:
            return
        r = self.readings()
        now = time.monotonic()
        dev = self.device.settings["fans"]
        patches = {}
        urgent = False
        for i, sw in enumerate(sw_all):
            stt = self.sw_state[i]
            if not sw["enabled"]:
                continue
            vals = [r.get(s) for s in sw["sources"]]
            vals = [v for v in vals if v is not None]
            if not vals:
                target, stt["input"], stt["note"] = sw["fail_power"], None, "sources unavailable → fail power"
                stt["ref_t"] = None
            else:
                t = max(vals) if sw["aggregate"] == "max" else sum(vals) / len(vals)
                stt["input"] = round(t, 2)
                ref = stt["ref_t"]
                if ref is not None and ref - sw["hysteresis"] < t < ref:
                    t_eff = ref  # falling, but inside hysteresis band: hold
                else:
                    t_eff = stt["ref_t"] = t
                target = round(interp(sw["points"], t_eff), 1)
                stt["note"] = ""
            stt["target"] = target
            applied = stt["applied"]
            in_manual = dev[i]["mode"] == "manual"
            if applied is not None and in_manual and abs(dev[i]["power"] - applied) >= 0.05:
                applied = stt["applied"] = dev[i]["power"]  # changed behind our back
            if applied is None or not in_manual:
                applied_dev = dev[i]["power"] if in_manual else None
                if applied_dev is None or abs(applied_dev - target) >= 0.05 or not in_manual:
                    patches[i] = target
                    urgent = True
                    continue
                stt["applied"] = applied = applied_dev
            diff = target - applied
            if abs(diff) < 0.05:
                continue
            due = now - stt["last_write"] >= sw["min_interval"]
            big = abs(diff) >= sw["step"]
            if diff >= 15 or target >= 100 > applied:
                urgent = True
                patches[i] = target
            elif (big and due) or force:
                patches[i] = target
        if not patches:
            return
        # piggy-back: one write anyway, so bring every enabled software fan to its target
        for i, sw in enumerate(sw_all):
            if sw["enabled"] and i not in patches and self.sw_state[i]["target"] is not None \
                    and self.sw_state[i]["applied"] != self.sw_state[i]["target"]:
                patches[i] = self.sw_state[i]["target"]
        try:
            self.write_fans({i: {"mode": "manual", "power": p} for i, p in patches.items()}, reason="software")
        except (WriteError, OSError, ValueError) as e:
            self.event("error", f"software curve write failed: {e}")
            self._ctl_backoff = time.monotonic() + 15
            return
        for i, p in patches.items():
            self.sw_state[i].update(applied=p, last_write=now)
        if urgent:
            log.info("software curve: urgent update %s", patches)

    # ------------------------------------------------------------ alarms
    def _check_alarms(self, st):
        a = self.config["alarms"]
        active = {}
        ch = self.config["channels"]
        for i in range(4):
            sensor = ch[i]["sensor"]
            t = st["temps"][sensor] if 0 <= sensor < 4 else None
            lim = a["temp_high"][i]
            if t is not None and lim is not None and t >= lim:
                active[f"temp{i}"] = f"{self.sensor_name(sensor)} at {t:.1f} °C (limit {lim} °C)"
            if a.get("sensor_missing") and 0 <= sensor < 4 and t is None:
                active[f"missing{i}"] = f"{self.sensor_name(sensor)} not connected"
            fan = st["fans"][i]
            mn = a["fan_min_rpm"][i]
            if mn is not None and fan["output"] >= 20 and fan["rpm"] < mn:
                self._stall_since[i] = self._stall_since[i] or time.monotonic()
                if time.monotonic() - self._stall_since[i] > 10:
                    active[f"fan{i}"] = f"{ch[i]['fan_name']} at {fan['rpm']} rpm with {fan['output']:.0f}% (min {mn})"
            else:
                self._stall_since[i] = None
        if a["flow_min"] is not None and st["flow_lph"] < a["flow_min"]:
            active["flow"] = f"Flow {st['flow_lph']:.1f} l/h (min {a['flow_min']})"
        now = time.time()
        repeat = max(1, float(a.get("repeat_minutes") or 60)) * 60
        for k, msg in active.items():
            prev = self.alarms.get(k)
            if prev is None or now - prev["notified"] > repeat:
                self._notify(f"{self.config['device_name']} alarm", msg, priority=8)
                self.event("alarm", msg)
                self.alarms[k] = {"msg": msg, "since": prev["since"] if prev else now, "notified": now}
            else:
                prev["msg"] = msg
        for k in [k for k in self.alarms if k not in active]:
            msg = self.alarms.pop(k)["msg"]
            self._notify(f"{self.config['device_name']} alarm cleared", msg, priority=3)
            self.event("info", f"cleared: {msg}")

    def test_notify(self):
        _send_notifications(dict(self.config["notify"]), f"{self.config['device_name']}: test", "Notifications work.", 5)

    def _notify(self, title, msg, priority=5):
        n = self.config["notify"]
        threading.Thread(target=_send_notifications, args=(dict(n), title, msg, priority), daemon=True).start()

    # ------------------------------------------------------------ profiles
    def save_profile(self, name: str) -> dict:
        s = self.device.settings
        if not s:
            raise WriteError("device not connected")
        prof = {"fans": [], "software": copy.deepcopy(self.config["software"])}
        for f in s["fans"]:
            prof["fans"].append({"mode": f["mode"] if f["mode"] in P.MODE_IDS else "manual",
                                 "power": f["power"], "source": f["source"],
                                 "pid": {k: f["pid"][k] for k in ("setpoint", "p", "i", "d", "dtn", "hysteresis")},
                                 "curve": {"points": f["curve"]["points"]},
                                 "setup": {k: f["setup"][k] for k in ("hold_min", "start_boost", "min_power",
                                                                      "max_power", "fallback_power", "max_rpm")}})
        with self.lock:
            self.config["profiles"][name] = prof
        self.save_config()
        return prof

    def apply_profile(self, name: str) -> dict:
        prof = self.config["profiles"].get(name)
        if not prof:
            raise KeyError(name)
        sw = [validate_software(s) for s in prof["software"]]
        patches = {}
        for i, f in enumerate(prof["fans"]):
            patch = copy.deepcopy(f)
            if sw[i]["enabled"]:
                patch.pop("mode", None)
            patches[i] = patch
        s = self.write_fans(patches, reason=f"profile-{name}"[:40])
        with self.lock:
            self.config["software"] = sw
            for stt in self.sw_state:
                stt.update(ref_t=None, target=None, applied=None, last_write=0.0)
        self.save_config()
        self._control_tick(force=True)
        return s




def _send_notifications(n, title, msg, priority):
    if n.get("gotify_url") and n.get("gotify_token"):
        try:
            url = n["gotify_url"].rstrip("/") + "/message?token=" + urllib.parse.quote(n["gotify_token"])
            body = json.dumps({"title": title, "message": msg, "priority": priority}).encode()
            urllib.request.urlopen(urllib.request.Request(url, body, {"Content-Type": "application/json"}), timeout=10)
        except Exception as e:  # noqa: BLE001
            log.warning("gotify notification failed: %s", e)
    if n.get("webhook_url"):
        try:
            body = json.dumps({"title": title, "message": msg, "priority": priority}).encode()
            urllib.request.urlopen(urllib.request.Request(n["webhook_url"], body,
                                                          {"Content-Type": "application/json"}), timeout=10)
        except Exception as e:  # noqa: BLE001
            log.warning("webhook notification failed: %s", e)

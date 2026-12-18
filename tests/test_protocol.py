import os
import struct
import time

import pytest

from quadrocontrol import protocol as P
from quadrocontrol.service import App, interp, validate_software
from quadrocontrol.transport import SimTransport


def test_crc_known_vector():
    # CRC-16/USB check value for "123456789" is 0xB4C8
    assert P.crc16_usb(b"123456789") == 0xB4C8


def test_default_settings_roundtrip():
    buf = P.default_settings()
    s = P.decode_settings(buf)
    assert len(s["fans"]) == 4
    assert s["fans"][0]["mode"] == "manual" and s["fans"][0]["power"] == 50.0
    assert s["fans"][0]["setup"]["start_boost"] and not s["fans"][0]["setup"]["hold_min"]
    assert s["flow_pulses"] == 169


def test_offsets_match_kernel_and_liquidctl():
    # kernel: quadro_ctrl_fan_offsets = 0x37,0x8c,0xe1,0x136 (power); liquidctl: 0x36.. (mode byte)
    assert [c + P.C_POWER for c in P.SE_CTRL] == [0x37, 0x8C, 0xE1, 0x136]
    assert P.SE_TEMP_OFFSETS == 0x0A and P.SE_FLOW_PULSES == 0x06
    assert all(b - a == 0x55 for a, b in zip(P.SE_CTRL, P.SE_CTRL[1:]))
    assert P.SE_CTRL[0] + 85 <= P.SE_CTRL[1]


def test_patch_curve_and_preserve_unknown_bytes():
    buf = P.default_settings()
    buf[0x3B0] = 0xAB  # some LED byte we don't know about
    P.seal_settings(buf)
    new = bytearray(buf)
    pts = [[20 + k * 2, min(100, k * 7)] for k in range(16)]
    P.apply_fan_patch(new, 2, {"mode": "curve", "source": 2, "curve": {"points": pts},
                               "setup": {"hold_min": True, "start_boost": False, "min_power": 10}})
    P.seal_settings(new)
    s = P.decode_settings(new)
    f = s["fans"][2]
    assert f["mode"] == "curve" and f["source"] == 2
    assert f["curve"]["points"][15] == [50.0, 100.0]
    assert f["setup"]["hold_min"] and not f["setup"]["start_boost"] and f["setup"]["min_power"] == 10
    assert new[0x3B0] == 0xAB
    changed = P.changed_offsets(buf, new)
    lo, hi = P.SE_FAN_SETUP + 2 * 9, P.SE_CTRL[2] + 85
    assert all((lo <= o < lo + 9) or (P.SE_CTRL[2] <= o < hi) for o in changed)
    # other fans untouched
    assert s["fans"][1] == P.decode_settings(buf)["fans"][1]


def test_patch_validation():
    buf = P.default_settings()
    with pytest.raises(ValueError):
        P.apply_fan_patch(buf, 0, {"power": 120})
    with pytest.raises(ValueError):
        P.apply_fan_patch(buf, 0, {"curve": {"points": [[30, 10]] * 15}})
    with pytest.raises(ValueError):
        P.apply_fan_patch(buf, 0, {"curve": {"points": [[40 - k, 10] for k in range(16)]}})
    with pytest.raises(ValueError):
        P.apply_fan_patch(buf, 0, {"setup": {"min_power": 80, "max_power": 50}})
    with pytest.raises(ValueError):
        P.apply_global_patch(buf, {"temp_offsets": [20, 0, 0, 0]})


def test_crc_mismatch_refused():
    buf = P.default_settings()
    buf[100] ^= 0xFF
    with pytest.raises(P.ProtocolError):
        P.decode_settings(buf)


def test_status_decode():
    sim = SimTransport()
    raw = sim.read_status()
    st = P.decode_status(raw)
    assert st["serial"] == "12345-54321" and st["firmware"] == 1033
    assert all(t is not None for t in st["temps"])
    assert st["soft"][0] is None and len(st["fans"]) == 4


def test_interp_and_software_validation():
    assert interp([[30, 20], [50, 100]], 40) == 60
    assert interp([[30, 20], [50, 100]], 10) == 20
    with pytest.raises(ValueError):
        validate_software({"points": [[50, 10], [30, 20]]})
    with pytest.raises(ValueError):
        validate_software({"points": [[30, 10]]})


def _app(tmp_path):
    a = App(lambda: SimTransport(), str(tmp_path))
    a.start()
    _wait_ready(a)
    return a


def _wait_ready(a, timeout=15.0):
    """Connected, first status published and first-connect pairing done (CI runners can be slow)."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if a.device.connected and a.status and a.config.get("pairing_from_device_done"):
            return
        time.sleep(0.05)
    raise AssertionError("app not ready in time")


def test_device_write_verify_and_backup(tmp_path):
    a = _app(tmp_path)
    try:
        a.set_device_fan(0, {"mode": "curve", "source": 0})
        assert a.device.settings["fans"][0]["mode"] == "curve"
        assert len(os.listdir(tmp_path / "backups")) == 1
        n = a.config["stats"]["writes_total"]
        a.set_device_fan(0, {"mode": "curve", "source": 0})   # no-op: nothing written, no backup
        assert a.config["stats"]["writes_total"] == n
        assert len(os.listdir(tmp_path / "backups")) == 1
    finally:
        a.stop()


def test_software_curve_and_exit_policy(tmp_path):
    a = _app(tmp_path)
    try:
        sw = {"enabled": True, "sources": ["q:temp1"], "points": [[0, 40], [100, 40]], "on_exit": "device_curve"}
        a.set_software(0, sw)
        f = a.device.settings["fans"][0]
        assert f["mode"] == "manual" and f["power"] == 40.0
        # a device mode switches software off
        a.set_device_fan(0, {"mode": "manual", "power": 30})
        assert not a.config["software"][0]["enabled"]
        a.set_software(1, dict(sw, sources=["h:does-not-exist"], fail_power=90))
        assert a.device.settings["fans"][1]["power"] == 90.0
    finally:
        a.stop()
    # exit policy: fan 2 (index 1) switched to the device curve on its paired sensor (temp2)
    f = a.device.settings["fans"][1]
    assert f["mode"] == "curve" and f["source"] == 1


def test_hysteresis_and_rate_limit(tmp_path):
    a = _app(tmp_path)
    try:
        temps = {"v": 41.0}
        a.readings = lambda: {"q:temp1": temps["v"]}
        a.set_software(0, {"enabled": True, "sources": ["q:temp1"], "points": [[30, 0], [50, 100]],
                           "hysteresis": 2, "step": 3, "min_interval": 30})
        assert a.device.settings["fans"][0]["power"] == 55.0
        w = a.device.writes
        temps["v"] = 39.5          # falling inside hysteresis -> hold
        a._control_tick()
        assert a.device.writes == w
        temps["v"] = 38.0          # below band, but min_interval not elapsed -> no write
        a._control_tick()
        assert a.device.writes == w
        a.sw_state[0]["last_write"] -= 31
        a._control_tick()
        assert a.device.settings["fans"][0]["power"] == 40.0
        temps["v"] = 45.0          # big rise -> immediate
        a._control_tick()
        assert a.device.settings["fans"][0]["power"] == 75.0
    finally:
        a.stop()


def test_commit_is_one_write_and_atomic(tmp_path):
    a = _app(tmp_path)
    try:
        w = a.device.writes
        pts = [[25 + k, 5 * k + 20] for k in range(16)]
        a.commit({0: {"mode": "curve", "source": 0, "curve": {"points": pts}}, 2: {"mode": "manual", "power": 35}},
                 {}, {"temp_offsets": [0.5, None, None, None]})
        assert a.device.writes == w + 1
        s = a.device.settings
        assert s["fans"][0]["mode"] == "curve" and s["fans"][2]["power"] == 35 and s["temp_offsets"][0] == 0.5
        before = bytes(a.device.settings_raw)
        with pytest.raises(ValueError):   # second fan invalid -> nothing written, first fan untouched
            a.commit({1: {"mode": "manual", "power": 10}, 3: {"power": 500}}, {}, None)
        assert a.device.writes == w + 1 and bytes(a.device.settings_raw) == before
        with pytest.raises(ValueError):
            a.commit({1: {"mode": "manual"}}, {1: {"enabled": True}}, None)
    finally:
        a.stop()


# ---------------------------------------------------------------- SQLite store
from quadrocontrol.db import Store, VersionConflict, empty_pending  # noqa: E402


def test_history_tiers_and_retention(tmp_path):
    st = Store(str(tmp_path / "q.db"))
    now = 1_800_000_000 - (1_800_000_000 % 900)
    # 3 days of 5 s samples already on disk with no roll-up yet (e.g. maintenance couldn't run for days):
    # roll-up must happen before pruning so nothing is lost. temp1 = minute-of-day.
    rows = []
    for k in range(3 * 24 * 720):
        ts = now - 3 * 86400 + k * 5
        rows.append([ts, (ts // 60) % 1440] + [None] * 3 + [50] + [None] * 12)
    st.db.executemany(f"INSERT INTO samples VALUES ({','.join('?' * 18)})", rows)
    st.maintain(now, prune=True)
    c = st.db.execute
    assert c("SELECT MIN(ts) FROM samples").fetchone()[0] >= now - 48 * 3600       # raw pruned to 48 h
    assert c("SELECT COUNT(*) FROM samples_1m").fetchone()[0] == 3 * 1440            # every minute rolled up
    assert c("SELECT COUNT(*) FROM samples_15m").fetchone()[0] == 3 * 96
    one = c("SELECT temp1 FROM samples_1m WHERE ts = ?", (now - 3600,)).fetchone()[0]
    assert one == ((now - 3600) // 60) % 1440                                       # averages are per bucket
    h = st.history(3600, 120, ["temp1"], now=now)
    assert h["tier"] == "samples" and len(h["t"]) <= 121
    h = st.history(7 * 86400, 500, ["temp1", "out1"], now=now)
    assert h["tier"] == "samples_1m" and h["series"]["out1"][0] == 50
    st.maintain(now + 60, prune=True)           # idempotent: no duplicates, nothing lost
    assert c("SELECT COUNT(*) FROM samples_1m").fetchone()[0] == 3 * 1440
    st.close()


def test_pending_queue_versions(tmp_path):
    st = Store(str(tmp_path / "q.db"))
    q = st.get_pending()
    assert q["data"] == empty_pending()
    q2 = st.set_pending({"fans": {"0": {"power": 30}}, "software": {}, "global": None}, q["version"])
    assert q2["version"] == q["version"] + 1
    with pytest.raises(VersionConflict):        # a second browser editing an old copy
        st.set_pending({"fans": {}, "software": {}, "global": None}, q["version"])
    st.close()


def test_send_pending_logs_and_clears(tmp_path):
    a = _app(tmp_path)
    try:
        q = a.set_pending({"fans": {"1": {"mode": "manual", "power": 33}}, "global": {"flow_pulses": 200}}, 0)
        a.send_pending(q["version"])
        assert a.device.settings["fans"][1]["power"] == 33 and a.device.settings["flow_pulses"] == 200
        assert a.get_pending()["data"] == empty_pending()
        w = a.store.writes(5)[0]
        assert w["ok"] and w["reason"] == "send" and set(w["areas"]) == {"fan2 control", "flow pulses"} and w["backup"]
        # a failing send keeps the queue
        q = a.set_pending({"fans": {"0": {"power": 999}}}, a.get_pending()["version"])
        with pytest.raises(ValueError):
            a.send_pending(q["version"])
        assert a.get_pending()["data"]["fans"] == {"0": {"power": 999}}
        with pytest.raises(VersionConflict):
            a.send_pending(q["version"] - 1)
    finally:
        a.stop()


def test_config_hand_edit_is_reloaded(tmp_path):
    import json as _json
    a = _app(tmp_path)
    try:
        a.save_config()
        cfg = _json.load(open(tmp_path / "config.json"))
        cfg["channels"][0]["name"] = "HDD bay"
        time.sleep(0.01)
        _json.dump(cfg, open(tmp_path / "config.json", "w"))
        a._reload_if_edited()
        assert a.config["channels"][0]["name"] == "HDD bay"
        open(tmp_path / "config.json", "w").write("{broken")
        a._reload_if_edited()
        assert a.config["channels"][0]["name"] == "HDD bay"   # invalid edit ignored, not crashed
    finally:
        a.stop()


# ---------------------------------------------------------------- sensor <-> fan pairing
def _app_with(tmp_path, patches):
    def factory():
        t = SimTransport()
        for i, p in patches.items():
            P.apply_fan_patch(t.settings, i, p)
        P.seal_settings(t.settings)
        return t
    a = App(factory, str(tmp_path))
    a.start()
    _wait_ready(a)
    return a


def test_first_connect_takes_pairing_from_device(tmp_path):
    a = _app_with(tmp_path, {2: {"mode": "curve", "source": 3}, 3: {"mode": "pid", "source": 2}})
    try:
        assert [c["sensor"] for c in a.config["channels"]] == [0, 1, 3, 2]
        assert a.pairing_conflicts() == []
        # not first time any more: a later device change is a conflict, not silently copied
        a.set_device_fan(0, {"mode": "curve", "source": 1})
        a._sync_pairing()
        assert a.config["channels"][0]["sensor"] == 0
        assert a.pairing_conflicts() == [{"fan": 0, "device_sensor": 1, "app_sensor": 0}]
    finally:
        a.stop()


def test_resolve_pairing_actions(tmp_path):
    a = _app_with(tmp_path, {})
    try:
        a.set_device_fan(0, {"mode": "curve", "source": 2})
        a.set_device_fan(1, {"mode": "curve", "source": 3})
        a.set_device_fan(2, {"mode": "pid", "source": 0})
        a.resolve_pairing(0, "use_device")
        assert a.config["channels"][0]["sensor"] == 2
        r = a.resolve_pairing(1, "keep_app")
        assert r["pending"]["data"]["fans"]["1"]["source"] == 1          # queued, not written
        assert a.device.settings["fans"][1]["source"] == 3
        assert all(c["fan"] != 1 for c in a.pairing_conflicts())      # queued answer: not asked again
        a.send_pending(r["pending"]["version"])
        assert a.device.settings["fans"][1]["source"] == 1
        a.resolve_pairing(2, "ignore")
        assert all(c["fan"] != 2 for c in a.pairing_conflicts())
        a.set_device_fan(2, {"mode": "pid", "source": 3})             # a different mismatch asks again
        a._sync_pairing()
        assert any(c["fan"] == 2 and c["device_sensor"] == 3 for c in a.pairing_conflicts())
        with pytest.raises(ValueError):
            a.resolve_pairing(3, "use_device")                        # no conflict there
    finally:
        a.stop()


def test_send_updates_pairing_with_source(tmp_path):
    a = _app_with(tmp_path, {})
    try:
        q = a.set_pending({"fans": {"0": {"mode": "curve", "source": 3}}, "pairing": {"0": 3}}, a.get_pending()["version"])
        a.send_pending(q["version"])
        assert a.config["channels"][0]["sensor"] == 3 and a.pairing_conflicts() == []
    finally:
        a.stop()


def test_old_config_sensor_names_migrated(tmp_path):
    import json as _json
    old = {"channels": [{"name": "A", "sensor_name": "Coolant", "fan_name": "F1", "sensor": 2},
                        {"name": "B", "sensor_name": "Air", "fan_name": "F2", "sensor": 0},
                        {"name": "C", "sensor_name": "Sensor 3", "fan_name": "F3", "sensor": 1},
                        {"name": "D", "sensor_name": "Sensor 4", "fan_name": "F4", "sensor": 3}]}
    _json.dump(old, open(tmp_path / "config.json", "w"))
    a = App(lambda: SimTransport(), str(tmp_path))
    assert a.config["sensor_names"] == ["Air", "Sensor 3", "Coolant", "Sensor 4"]
    assert all("sensor_name" not in c for c in a.config["channels"])
    a.store.close()


# ---------------------------------------------------------------- exhaustive decode/encode checks
import random  # noqa: E402

FAN_KEYS = ("mode", "power", "source", "pid", "curve", "setup")


def _patch_from_decoded(f):
    """Everything the app can edit, exactly as decoded."""
    p = {k: f[k] for k in ("power", "source")}
    if f["mode"] in P.MODE_IDS:
        p["mode"] = f["mode"]
    p["pid"] = {k: f["pid"][k] for k in ("setpoint", "p", "i", "d", "dtn", "hysteresis")}
    p["curve"] = {"points": f["curve"]["points"], "start": f["curve"]["start"]}
    p["setup"] = {k: f["setup"][k] for k in ("hold_min", "start_boost", "min_power", "max_power", "fallback_power", "max_rpm")}
    return p


def _random_report(rng):
    buf = bytearray(rng.randbytes(P.SETTINGS_LEN))
    buf[0] = P.SETTINGS_REPORT_ID
    for i in range(4):
        c, s = P.SE_CTRL[i], P.SE_FAN_SETUP + i * 9
        buf[c] = rng.choice([0, 1, 2, 3, 4, 7])                      # incl. modes the app doesn't edit
        struct.pack_into(">h", buf, c + P.C_SOURCE, rng.choice([-1, 0, 1, 2, 3, 4, 19]))
        for off in (c + P.C_POWER, s + 1, s + 3, s + 5):
            struct.pack_into(">h", buf, off, rng.randint(0, 10000))
        mn, mx = sorted(struct.unpack_from(">hh", buf, s + 1))
        struct.pack_into(">hh", buf, s + 1, mn, mx)
        struct.pack_into(">h", buf, s + 7, rng.randint(0, 20000))
        t = sorted(rng.randint(-2000, 12000) for _ in range(16))
        for k in range(16):
            struct.pack_into(">h", buf, c + P.C_CURVE_T + 2 * k, t[k])
            struct.pack_into(">h", buf, c + P.C_CURVE_P + 2 * k, rng.randint(0, 10000))
    for j in range(4):
        struct.pack_into(">h", buf, P.SE_TEMP_OFFSETS + 2 * j, rng.randint(-1500, 1500))
    struct.pack_into(">H", buf, P.SE_FLOW_PULSES, rng.randint(10, 1000))
    P.seal_settings(buf)
    return buf


def test_reencoding_every_decoded_field_changes_no_byte():
    """Decode a report, write every editable field back with its decoded value: the report must be identical.
    Proves each field is read from and written to the same bytes with the same scaling, and that nothing else moves."""
    rng = random.Random(1234)
    reports = [P.default_settings()] + [_random_report(rng) for _ in range(300)]
    for buf in reports:
        d = P.decode_settings(buf)
        new = bytearray(buf)
        for i, f in enumerate(d["fans"]):
            P.apply_fan_patch(new, i, _patch_from_decoded(f))
        P.apply_global_patch(new, {"flow_pulses": d["flow_pulses"], "temp_offsets": d["temp_offsets"]})
        P.seal_settings(new)
        assert bytes(new) == bytes(buf), P.changed_offsets(buf, new)[:10]


def test_each_field_lands_in_its_own_bytes_only():
    """Change one field at a time: exactly that field's bytes (plus CRC) change, and it decodes back."""
    base = P.default_settings()
    cases = [
        (2, {"mode": "pid"}, lambda f: f["mode"] == "pid", 2),
        (2, {"power": 42.42}, lambda f: f["power"] == 42.42, 2),
        (2, {"source": 3}, lambda f: f["source"] == 3, 2),
        (2, {"pid": {"setpoint": 41.5}}, lambda f: f["pid"]["setpoint"] == 41.5, 2),
        (2, {"pid": {"p": 1234}}, lambda f: f["pid"]["p"] == 1234, 2),
        (2, {"pid": {"i": 4321}}, lambda f: f["pid"]["i"] == 4321, 2),
        (2, {"pid": {"d": 77}}, lambda f: f["pid"]["d"] == 77, 2),
        (2, {"pid": {"dtn": 55}}, lambda f: f["pid"]["dtn"] == 55, 2),
        (2, {"pid": {"hysteresis": 0.37}}, lambda f: f["pid"]["hysteresis"] == 0.37, 2),
        (2, {"curve": {"start": 33.3}}, lambda f: f["curve"]["start"] == 33.3, 2),
        (2, {"setup": {"hold_min": True}}, lambda f: f["setup"]["hold_min"], 2),
        (2, {"setup": {"start_boost": False}}, lambda f: not f["setup"]["start_boost"], 2),
        (2, {"setup": {"min_power": 12.5}}, lambda f: f["setup"]["min_power"] == 12.5, 2),
        (2, {"setup": {"max_power": 87.5}}, lambda f: f["setup"]["max_power"] == 87.5, 2),
        (2, {"setup": {"fallback_power": 66.0}}, lambda f: f["setup"]["fallback_power"] == 66.0, 2),
        (2, {"setup": {"max_rpm": 1500}}, lambda f: f["setup"]["max_rpm"] == 1500, 2),
    ]
    for fan, patch, check, max_bytes in cases:
        new = bytearray(base)
        P.apply_fan_patch(new, fan, patch)
        P.seal_settings(new)
        d = P.decode_settings(new)
        assert check(d["fans"][fan]), patch
        changed = P.changed_offsets(base, new)
        assert 1 <= len(changed) <= max_bytes, (patch, changed)
        assert P.describe_areas(changed)[0].startswith("fan3"), (patch, P.describe_areas(changed))
        assert [d["fans"][k] for k in (0, 1, 3)] == [P.decode_settings(base)["fans"][k] for k in (0, 1, 3)]


def test_decoded_settings_reproduce_real_quadro_outputs():
    """Live data read from a real QUADRO (fw 1033): temps, decoded curves/sources/limits and the device's own
    controller and fan outputs. Recomputing from the decoded settings must give the device's numbers."""
    temps = [43.73, 41.53, 34.52, 32.16]
    sources = [0, 1, 3, 2]
    ctrl_out = [29.62, 39.57, 22.96, 37.12]
    fan_out = [33.13, 42.59, 26.81, 40.26]
    lin = [[30 + k, 10 + 6 * k] for k in range(16)]
    curves = [
        [[35.0, 10.0], [37.7, 16.0], [40.29, 22.0], [43.0, 28.0], [45.7, 34.0], [48.3, 40.0], [51.0, 46.0], [53.7, 52.0],
         [56.3, 58.0], [59.0, 64.0], [61.7, 70.0], [64.3, 76.0], [67.0, 82.0], [69.7, 88.0], [72.3, 94.0], [75.0, 100.0]],
        [[30.0, 10.0], [32.29, 16.0], [34.7, 22.0], [37.0, 28.0], [39.29, 34.0], [41.7, 40.0], [44.0, 46.0], [46.3, 52.0],
         [48.7, 58.0], [51.0, 64.0], [53.3, 70.0], [55.7, 76.0], [58.0, 82.0], [60.3, 88.0], [62.7, 94.0], [65.0, 100.0]],
        lin, lin]
    for i in range(4):
        c = interp(curves[i], temps[sources[i]])
        assert abs(c - ctrl_out[i]) < 0.02
        assert abs(5 + c * 0.95 - fan_out[i]) < 0.02          # min 5 %, max 100 %: scaled, not clamped


def test_simulator_matches_device_scaling(tmp_path):
    t = SimTransport()
    P.apply_fan_patch(t.settings, 0, {"mode": "manual", "power": 50, "setup": {"min_power": 20, "max_power": 80}})
    P.seal_settings(t.settings)
    for _ in range(8):
        st = P.decode_status(t.read_status(timeout=0.01))
    assert abs(st["fans"][0]["output"] - 50.0) < 0.5           # 20 + 50 % of 60
    assert abs(st["controller_out"][0] - 50.0) < 0.5


def test_external_change_is_detected_by_periodic_read(tmp_path):
    holder = {}

    def factory():
        holder["t"] = SimTransport()
        return holder["t"]
    a = App(factory, str(tmp_path))
    a.start()
    try:
        _wait_ready(a)
        w = a.device.writes
        t = holder["t"]                                         # someone else (e.g. aquasuite) changes fan 2
        P.apply_fan_patch(t.settings, 1, {"mode": "curve", "source": 3})
        P.seal_settings(t.settings)
        a.device.refresh_settings()                            # what the maintenance loop does every 30 s
        a._sync_pairing()
        assert a.device.settings["fans"][1]["source"] == 3
        assert a.pairing_conflicts() == [{"fan": 1, "device_sensor": 3, "app_sensor": 1}]
        assert a.device.writes == w                             # reading never writes
    finally:
        a.stop()



def test_samples_are_batched_and_visible_before_flush(tmp_path):
    st = Store(str(tmp_path / "q.db"))
    now = 1_800_000_000
    for k in range(10):
        st.add_sample(now - 50 + k * 5, {"temp1": 30 + k})
    assert st.db.execute("SELECT COUNT(*) FROM samples").fetchone()[0] == 0     # nothing written yet
    h = st.history(300, 600, ["temp1"], now=now)
    assert h["series"]["temp1"] == [30 + k for k in range(10)]                   # but already visible
    st.maintain(now)
    assert st.db.execute("SELECT COUNT(*) FROM samples").fetchone()[0] == 10     # one transaction
    assert st.history(300, 600, ["temp1"], now=now)["series"]["temp1"] == [30 + k for k in range(10)]
    st.add_sample(now + 5, {"temp1": 99})
    st.close()                                                                   # close flushes the rest
    st2 = Store(str(tmp_path / "q.db"))
    assert st2.db.execute("SELECT COUNT(*) FROM samples").fetchone()[0] == 11
    st2.close()


def test_history_merges_buffer_into_partly_written_bucket(tmp_path):
    st = Store(str(tmp_path / "q.db"))
    now = 1_800_000_000 - (1_800_000_000 % 60) + 55
    for k in range(6):                       # 6 samples in one minute: 3 on disk, 3 buffered
        st.add_sample(now - 25 + k * 5, {"temp1": 10.0 if k < 3 else 40.0})
        if k == 2:
            st.maintain(now - 15)
    h = st.history(60, 1, ["temp1"], now=now)  # one bucket covering all six
    assert h["series"]["temp1"] == [25.0]      # (3*10 + 3*40) / 6, weighted correctly
    st.close()

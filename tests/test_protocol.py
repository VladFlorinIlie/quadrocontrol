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


REF = os.environ.get("QUADRO_REF_DIR", "tests/data")


@pytest.mark.skipif(not os.path.exists(REF + "/quadro_control.bin"), reason="reference capture not present")
def test_reference_capture():
    s = P.decode_settings(open(REF + "/quadro_control.bin", "rb").read())
    assert s["flow_pulses"] == 169 and s["fans"][0]["setup"]["max_rpm"] == 2000
    st = P.decode_status(open(REF + "/quadro_sensors.bin", "rb").read())
    assert st["temps"][0] == 32.61 and st["fans"][1]["rpm"] == 1759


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
    for _ in range(50):
        if a.device.connected and a.status:
            break
        time.sleep(0.1)
    assert a.device.connected
    return a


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
    for k in range(3 * 24 * 720):               # 3 days of 5 s samples, temp1 = minute-of-day
        ts = now - 3 * 86400 + k * 5
        st.add_sample(ts, {"temp1": (ts // 60) % 1440, "out1": 50})
    st.maintain(now)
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
    st.maintain(now + 60)                       # idempotent: no duplicates, nothing lost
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

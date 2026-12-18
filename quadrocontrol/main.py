"""HTTP API + static web UI."""
from __future__ import annotations

import logging
import os
import time
from contextlib import asynccontextmanager

from fastapi import Body, FastAPI, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles

from . import protocol as P
from .device import WriteError
from .db import COLS, VersionConflict
from .service import App, _merge
from .transport import HidrawTransport, SimTransport

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")

CONFIG_DIR = os.environ.get("CONFIG_DIR", "/config")
SIM = os.environ.get("QUADRO_SIMULATE", "0") == "1"
HIDRAW = os.environ.get("QUADRO_HIDRAW") or None
WEB_DIR = os.path.join(os.path.dirname(__file__), "web")

app_core = App((lambda: SimTransport()) if SIM else (lambda: HidrawTransport(HIDRAW)), CONFIG_DIR, simulated=SIM)


@asynccontextmanager
async def lifespan(_):
    app_core.start()
    yield
    app_core.stop()


api = FastAPI(title="Quadro Control", lifespan=lifespan)


def _guard(fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except VersionConflict as e:
        raise HTTPException(409, str(e)) from e
    except (ValueError, KeyError) as e:
        raise HTTPException(400, str(e)) from e
    except (WriteError, P.ProtocolError, OSError) as e:
        raise HTTPException(503, f"device: {e}") from e


def _fan_index(n: int) -> int:
    if not 1 <= n <= 4:
        raise HTTPException(404, "fan must be 1..4")
    return n - 1


@api.get("/api/state")
def state():
    c = app_core
    d = c.device
    return {
        "time": time.time(),
        "simulated": c.simulated,
        "device": {"connected": d.connected, "error": d.error, "path": d.path, "kind": d.kind,
                   "writes_session": d.writes, "writes_total": c.config["stats"].get("writes_total", 0)},
        "status": c.status,
        "status_age": (time.time() - c.status_time) if c.status_time else None,
        "settings": d.settings,
        "software": c.config["software"],
        "software_state": c.sw_state,
        "channels": c.config["channels"],
        "alarms": list(c.alarms.values()),
        "events": c.store.events(30),
        "pending": c.get_pending(),
    }


@api.get("/api/history")
def history(minutes: int = 60, points: int = 600, series: str | None = None):
    minutes = max(1, min(minutes, 366 * 24 * 60))
    sel = series.split(",") if series else COLS
    return app_core.store.history(minutes * 60, max(10, min(points, 3000)), sel)


@api.get("/api/log")
def log_entries(limit: int = 100):
    limit = max(1, min(limit, 1000))
    return {"events": app_core.store.events(limit), "writes": app_core.store.writes(limit),
            "writes_24h": app_core.store.write_count(time.time() - 86400)}


@api.get("/api/pending")
def get_pending():
    return app_core.get_pending()


@api.put("/api/pending")
def put_pending(body: dict = Body(...)):
    """Replace the send queue. Pass the version you based your edit on; 409 if it changed meanwhile."""
    return _guard(app_core.set_pending, body.get("data") or {}, body.get("version"))


@api.post("/api/pending/send")
def send_pending(body: dict = Body(...)):
    return _guard(app_core.send_pending, int(body.get("version", -1)))


@api.get("/api/sources")
def sources():
    return app_core.source_catalog()


@api.post("/api/settings/refresh")
def refresh():
    return _guard(app_core.device.refresh_settings)


@api.put("/api/fans/{n}/device")
def put_fan_device(n: int, patch: dict = Body(...)):
    """Device-side settings for one fan: mode (manual|curve|pid), power, source, pid, curve, setup."""
    i = _fan_index(n)
    allowed = {"mode", "power", "source", "pid", "curve", "setup"}
    if set(patch) - allowed:
        raise HTTPException(400, f"unknown keys: {sorted(set(patch) - allowed)}")
    return _guard(app_core.set_device_fan, i, patch)


@api.put("/api/fans/{n}/software")
def put_fan_software(n: int, sw: dict = Body(...)):
    i = _fan_index(n)
    return _guard(app_core.set_software, i, sw)


@api.post("/api/commit")
def commit(body: dict = Body(...)):
    """Send all staged changes: {"fans": {"1": devicePatch}, "software": {"1": sw}, "global": {...}}."""
    allowed_fan = {"mode", "power", "source", "pid", "curve", "setup"}
    fans, software = {}, {}
    for k, patch in (body.get("fans") or {}).items():
        if set(patch) - allowed_fan:
            raise HTTPException(400, f"fan {k}: unknown keys {sorted(set(patch) - allowed_fan)}")
        fans[_fan_index(int(k))] = patch
    for k, sw in (body.get("software") or {}).items():
        software[_fan_index(int(k))] = sw
    g = body.get("global") or None
    if g and set(g) - {"temp_offsets", "flow_pulses"}:
        raise HTTPException(400, "global: only temp_offsets and flow_pulses")
    if not fans and not software and not g:
        raise HTTPException(400, "nothing to send")
    return _guard(app_core.commit, fans, software, g)


@api.put("/api/global")
def put_global(patch: dict = Body(...)):
    return _guard(app_core.set_global, patch)


@api.get("/api/config")
def get_config():
    cfg = dict(app_core.config)
    cfg["notify"] = dict(cfg["notify"], gotify_token="***" if cfg["notify"].get("gotify_token") else "")
    return cfg


@api.put("/api/config")
def put_config(patch: dict = Body(...)):
    """Names, sensor↔fan pairing, alarms, notification targets."""
    c = app_core
    allowed = {"device_name", "channels", "soft_names", "alarms", "notify"}
    if set(patch) - allowed:
        raise HTTPException(400, f"unknown keys: {sorted(set(patch) - allowed)}")
    if "notify" in patch and patch["notify"].get("gotify_token") == "***":
        patch["notify"].pop("gotify_token")
    new = _merge(c.config, patch)
    for ch in new["channels"]:
        if int(ch["sensor"]) not in range(4):
            raise HTTPException(400, "channel sensor must be 0..3")
        ch["sensor"] = int(ch["sensor"])
    for key in ("temp_high", "fan_min_rpm"):
        if len(new["alarms"][key]) != 4:
            raise HTTPException(400, f"alarms.{key} needs 4 entries")
    with c.lock:
        c.config = new
    c.save_config()
    return get_config()


@api.post("/api/notify/test")
def notify_test():
    n = app_core.config["notify"]
    if not (n.get("gotify_url") and n.get("gotify_token")) and not n.get("webhook_url"):
        raise HTTPException(400, "no notification target configured")
    app_core.test_notify()
    return {"ok": True}


@api.get("/api/profiles")
def list_profiles():
    return {k: {"software_fans": [i + 1 for i, s in enumerate(v["software"]) if s["enabled"]],
                "modes": [f["mode"] for f in v["fans"]]} for k, v in app_core.config["profiles"].items()}


@api.get("/api/profiles/{name}")
def get_profile(name: str):
    prof = app_core.config["profiles"].get(name)
    if not prof:
        raise HTTPException(404, "no such profile")
    return prof


@api.post("/api/profiles/{name}")
def save_profile(name: str):
    if not name.strip() or len(name) > 40:
        raise HTTPException(400, "profile name 1..40 chars")
    return _guard(app_core.save_profile, name.strip())


@api.post("/api/profiles/{name}/apply")
def apply_profile(name: str):
    return _guard(app_core.apply_profile, name)


@api.delete("/api/profiles/{name}")
def delete_profile(name: str):
    app_core.config["profiles"].pop(name, None)
    app_core.save_config()
    return {"ok": True}


@api.get("/api/backups")
def list_backups():
    d = app_core.device.backup_dir
    files = sorted((f for f in os.listdir(d) if f.endswith(".bin")), reverse=True)
    return [{"name": f, "size": os.path.getsize(os.path.join(d, f))} for f in files[:100]]


@api.get("/api/backups/current")
def download_current():
    raw = _guard(lambda: (app_core.device.refresh_settings(), app_core.device.settings_raw)[1])
    name = time.strftime("quadro-settings-%Y%m%d-%H%M%S.bin")
    return Response(raw, media_type="application/octet-stream",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@api.get("/api/backups/{name}")
def download_backup(name: str):
    path = os.path.join(app_core.device.backup_dir, os.path.basename(name))
    if not os.path.isfile(path):
        raise HTTPException(404)
    return FileResponse(path, filename=os.path.basename(path))


@api.post("/api/restore")
async def restore(file: UploadFile):
    raw = await file.read()
    if len(raw) < P.SETTINGS_LEN:
        raise HTTPException(400, "not a Quadro settings file (too short)")
    raw = raw[:P.SETTINGS_LEN]
    if raw[0] == 0x00:  # aquasuite XML 'settings' blobs start with 0x00 instead of the report id
        raw = bytes([P.SETTINGS_REPORT_ID]) + raw[1:]
    try:
        P.decode_settings(raw)
    except P.ProtocolError as e:
        raise HTTPException(400, str(e)) from e
    with app_core.lock:
        for s in app_core.config["software"]:
            s["enabled"] = False
    app_core.save_config()
    return _guard(app_core.device.restore, raw)


@api.get("/metrics", response_class=PlainTextResponse)
def metrics():
    st = app_core.status
    lines = ["# HELP quadro_up 1 if the Quadro is connected", "# TYPE quadro_up gauge",
             f"quadro_up {1 if app_core.device.connected else 0}",
             f"quadro_settings_writes_total {app_core.config['stats'].get('writes_total', 0)}"]
    if st:
        ch = app_core.config["channels"]
        for i in range(4):
            t = st["temps"][i]
            if t is not None:
                lines.append(f'quadro_temperature_celsius{{sensor="{i + 1}",name="{ch[i]["sensor_name"]}"}} {t}')
            f = st["fans"][i]
            lab = f'fan="{i + 1}",name="{ch[i]["fan_name"]}"'
            lines += [f"quadro_fan_rpm{{{lab}}} {f['rpm']}", f"quadro_fan_output_percent{{{lab}}} {f['output']}",
                      f"quadro_fan_voltage_volts{{{lab}}} {f['voltage']}", f"quadro_fan_current_amps{{{lab}}} {f['current']}",
                      f"quadro_fan_power_watts{{{lab}}} {f['power']}"]
        lines += [f"quadro_flow_lph {st['flow_lph']}", f"quadro_supply_volts {st['volt12']}",
                  f"quadro_alarms_active {len(app_core.alarms)}"]
    return "\n".join(lines) + "\n"


@api.get("/")
def index():
    return FileResponse(os.path.join(WEB_DIR, "index.html"))


api.mount("/static", StaticFiles(directory=WEB_DIR), name="static")


@api.middleware("http")
async def no_cache(request: Request, call_next):
    resp = await call_next(request)
    if request.url.path.startswith("/api"):
        resp.headers["Cache-Control"] = "no-store"
    return resp

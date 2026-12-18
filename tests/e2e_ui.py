"""End-to-end UI test against the built-in simulator (never real hardware).

    QUADRO_SIMULATE=1 CONFIG_DIR=/tmp/qc-e2e uvicorn quadrocontrol.main:api --port 8099 &
    python tests/e2e_ui.py http://127.0.0.1:8099 /path/to/chrome

Exits non-zero if any check fails.
"""
import asyncio
import base64
import json
import os
import sys
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

from playwright.async_api import async_playwright

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8099"
CHROME = sys.argv[2] if len(sys.argv) > 2 else None
AUTH = (os.environ.get("QUADRO_AUTH_USER", "admin"), os.environ["QUADRO_AUTH_PASSWORD"]) if os.environ.get("QUADRO_AUTH_PASSWORD") else None
HDR = {"Authorization": "Basic " + base64.b64encode(f"{AUTH[0]}:{AUTH[1]}".encode()).decode()} if AUTH else {}
RESULTS = []
HOOKS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail and not cond else ""))


def api(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(BASE + path, data, {"Content-Type": "application/json", **HDR}, method=method)
    with urllib.request.urlopen(r) as resp:
        raw = resp.read()
        return json.loads(raw) if resp.headers.get("content-type", "").startswith("application/json") else raw


class Hook(BaseHTTPRequestHandler):
    def do_POST(self):
        HOOKS.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
        self.send_response(200)
        self.end_headers()

    def log_message(self, *a):
        pass


async def main():
    hook = HTTPServer(("127.0.0.1", 8199), Hook)
    threading.Thread(target=hook.serve_forever, daemon=True).start()

    st = api("GET", "/api/state")
    assert st["simulated"], "refusing to run: target is not the simulator"

    async with async_playwright() as p:
        b = await p.chromium.launch(executable_path=CHROME, args=["--no-sandbox"]) if CHROME else await p.chromium.launch()
        ctx = await b.new_context(viewport={"width": 1600, "height": 1000},
                                  http_credentials={"username": AUTH[0], "password": AUTH[1]} if AUTH else None)
        pg = await ctx.new_page()
        errors = []
        pg.on("pageerror", lambda e: errors.append(str(e)))
        pg.on("dialog", lambda d: asyncio.ensure_future(d.accept()))
        await pg.goto(BASE)
        await pg.wait_for_timeout(3000)

        # ---------------------------------------------------------------- overview
        check("overview: 4 channel cards", await pg.locator(".ch").count() == 4)
        txt = await pg.inner_text("#ch0")
        check("overview: card shows temperature and rpm", "°C" in txt and "rpm" in txt, txt[:80])
        check("overview: live chart drawn", await pg.evaluate("document.getElementById('ov-chart').width > 0"))
        await pg.click("#ov-range button[data-min='60']")
        await pg.wait_for_timeout(500)
        check("overview: range switch works", await pg.evaluate("ovMin") == 60)

        # ---------------------------------------------------------------- editor: manual, queued only
        w0 = api("GET", "/api/state")["device"]["writes_total"]
        await pg.click("#ch0 .edit")
        await pg.wait_for_timeout(400)
        await pg.click("#ed-modes button[data-mode=manual]")
        await pg.fill("#man-power", "37.5")
        await pg.click("#ed-apply")
        await pg.wait_for_timeout(1200)
        s = api("GET", "/api/state")
        check("queue: manual change queued, not written", s["device"]["writes_total"] == w0 and s["pending"]["data"]["fans"].get("0", {}).get("power") == 37.5)
        check("queue: send button counts it", "(1)" in await pg.inner_text("#send-btn"))
        check("queue: card shows unsent tag", "unsent" in await pg.inner_text("#ch0"))

        # editor reopen shows queued value; undo works
        await pg.click("#ch0 .edit")
        await pg.wait_for_timeout(400)
        check("editor: reopens with queued value", await pg.input_value("#man-power") == "37.5")
        check("editor: undo button visible", await pg.is_visible("#ed-revert"))
        await pg.click("#ed-revert")
        await pg.wait_for_timeout(1000)
        check("editor: undo clears the fan from the queue", "0" not in api("GET", "/api/pending")["data"]["fans"])
        await pg.click("#ed-close")

        # ---------------------------------------------------------------- editor: curve + quick fill + pairing
        await pg.click("#ch1 .edit")
        await pg.wait_for_timeout(400)
        await pg.click("#ed-modes button[data-mode=curve]")
        await pg.select_option("#cv-source", "3")
        check("editor: pairing offer appears for a different source", await pg.is_visible("#ed-pair"))
        await pg.fill("#qf-t0", "28")
        await pg.fill("#qf-p0", "15")
        await pg.fill("#qf-t1", "48")
        await pg.fill("#qf-p1", "95")
        await pg.click("#qf-apply")
        pts = await pg.evaluate("cvEd.pts")
        check("editor: quick fill makes 16 increasing points", len(pts) == 16 and pts[0] == [28, 15] and pts[-1] == [48, 95]
              and all(a[0] < b[0] for a, b in zip(pts, pts[1:])))
        await pg.click("summary:has-text('Point table')")
        await pg.fill("#cv-table input[data-k='5'][data-f='1']", "44")
        await pg.dispatch_event("#cv-table input[data-k='5'][data-f='1']", "change")
        check("editor: point table edits the curve", (await pg.evaluate("cvEd.pts[5]"))[1] == 44)
        await pg.fill("#su-min", "12")
        await pg.uncheck("#su-boost")
        await pg.click("#ed-apply")
        await pg.wait_for_timeout(1000)

        # ---------------------------------------------------------------- editor: PID
        await pg.click("#ch2 .edit")
        await pg.wait_for_timeout(400)
        await pg.click("#ed-modes button[data-mode=pid]")
        await pg.fill("#pid-setpoint", "38.5")
        await pg.fill("#pid-p", "1500")
        await pg.fill("#pid-hyst", "0.4")
        await pg.click("#ed-apply")
        await pg.wait_for_timeout(1000)

        # ---------------------------------------------------------------- editor: validation
        await pg.click("#ch3 .edit")
        await pg.wait_for_timeout(400)
        await pg.fill("#su-min", "90")
        await pg.fill("#su-max", "50")
        await pg.click("#ed-apply")
        await pg.wait_for_timeout(300)
        check("editor: rejects min > max", "Minimum power" in await pg.inner_text("#ed-msg") and await pg.is_visible("#editor"))
        await pg.click("#ed-close")

        # ---------------------------------------------------------------- calibration queued
        await pg.click("nav button[data-page=settings]")
        await pg.wait_for_timeout(1200)
        await pg.fill("#offsets input[data-j='2']", "-0.75")
        await pg.fill("#flow-pulses", "200")
        await pg.click("#save-global")
        await pg.wait_for_timeout(1000)
        await pg.click("nav button[data-page=overview]")
        await pg.wait_for_timeout(1200)

        # ---------------------------------------------------------------- review + send (one write)
        await pg.click("#send-btn")
        await pg.wait_for_timeout(600)
        review = await pg.inner_text("#review-list")
        check("review: lists curve, PID, limits, pairing, calibration",
              all(x in review for x in ("Curve controller", "Target 38.5", "min power: 5 → 12", "start boost: true → false",
                                        "channel pairing", "offset: 0 → -0.75", "flow pulses/litre: 169 → 200")), review)
        await pg.click("#rv-send")
        await pg.wait_for_timeout(2500)
        s = api("GET", "/api/state")
        f = s["settings"]["fans"]
        check("send: exactly one device write", s["device"]["writes_total"] == w0 + 1, s["device"]["writes_total"] - w0)
        check("send: fan 2 curve with source temp4 and custom point", f[1]["mode"] == "curve" and f[1]["source"] == 3 and f[1]["curve"]["points"][5][1] == 44)
        check("send: fan 2 limits", f[1]["setup"]["min_power"] == 12 and f[1]["setup"]["start_boost"] is False)
        check("send: fan 3 PID", f[2]["mode"] == "pid" and f[2]["pid"]["setpoint"] == 38.5 and f[2]["pid"]["p"] == 1500 and f[2]["pid"]["hysteresis"] == 0.4)
        check("send: calibration", s["settings"]["temp_offsets"][2] == -0.75 and s["settings"]["flow_pulses"] == 200)
        check("send: pairing updated with the source", s["channels"][1]["sensor"] == 3)
        check("send: queue empty", api("GET", "/api/pending")["data"]["fans"] == {})
        log = api("GET", "/api/log")
        check("log: write recorded with areas and backup", log["writes"][0]["ok"] and log["writes"][0]["backup"]
              and {"fan2 control", "fan2 limits", "fan3 control", "temp offsets", "flow pulses"} <= set(log["writes"][0]["areas"]), log["writes"][0])

        # ---------------------------------------------------------------- discard
        await pg.click("#ch3 .edit")
        await pg.wait_for_timeout(400)
        await pg.click("#ed-modes button[data-mode=manual]")
        await pg.fill("#man-power", "61")
        await pg.click("#ed-apply")
        await pg.wait_for_timeout(1000)
        await pg.click("#discard-btn")
        await pg.wait_for_timeout(1200)
        check("discard: queue cleared, nothing written", api("GET", "/api/pending")["data"]["fans"] == {}
              and api("GET", "/api/state")["device"]["writes_total"] == w0 + 1)

        # ---------------------------------------------------------------- pairing conflicts (external change via API)
        api("POST", "/api/commit", {"fans": {"1": {"mode": "curve", "source": 2}, "3": {"mode": "curve", "source": 0},
                                             "4": {"mode": "curve", "source": 1}}})
        await pg.wait_for_timeout(2500)
        bar = await pg.inner_text("#pairing-bar")
        check("conflicts: banner asks for 3 fans", bar.count("on the Quadro its controller follows") == 3, bar)
        await pg.click("#pairing-bar button[data-fan='1'][data-act='use_device']")
        await pg.wait_for_timeout(1500)
        check("conflicts: 'use Quadro's' updates the pairing", api("GET", "/api/state")["channels"][0]["sensor"] == 2)
        await pg.click("#pairing-bar button[data-fan='3'][data-act='keep_app']")
        await pg.wait_for_timeout(1500)
        q = api("GET", "/api/pending")
        check("conflicts: 'keep app' queues a source change", q["data"]["fans"].get("2", {}).get("source") == 2)
        await pg.click("#pairing-bar button[data-fan='4'][data-act='ignore']")
        await pg.wait_for_timeout(1500)
        check("conflicts: banner empty after answering all", api("GET", "/api/state")["pairing_conflicts"] == [])
        await pg.click("#discard-btn")
        await pg.wait_for_timeout(1000)
        check("conflicts: discarding the queued fix asks again", len(api("GET", "/api/state")["pairing_conflicts"]) == 1)

        # ---------------------------------------------------------------- software curve
        await pg.click("#ch1 .edit")
        await pg.wait_for_timeout(600)
        await pg.click("#ed-modes button[data-mode=software]")
        boxes = pg.locator("#sw-sources input[type=checkbox]")
        check("software: sources listed", await boxes.count() >= 4)
        await pg.evaluate("swEd.set([[0, 33], [100, 33]])")
        await pg.click("#ed-apply")
        await pg.wait_for_timeout(800)
        await pg.click("#send-btn")
        await pg.wait_for_timeout(500)
        await pg.click("#rv-send")
        await pg.wait_for_timeout(4000)
        s = api("GET", "/api/state")
        check("software: enabled and writing manual 33 %", s["software"][1]["enabled"] and s["settings"]["fans"][1]["mode"] == "manual"
              and s["settings"]["fans"][1]["power"] == 33.0, s["settings"]["fans"][1])
        check("software: card shows software curve", "Software curve" in await pg.inner_text("#ch1"))

        # ---------------------------------------------------------------- settings: names + alarms + notifications
        await pg.click("nav button[data-page=settings]")
        await pg.wait_for_timeout(1200)
        await pg.fill("#pairing input[data-i='0'][data-f='name']", "Front")
        await pg.fill("#pairing input[data-i='0'][data-f='fan_name']", "Front fans")
        await pg.fill("#sensor-names input[data-j='2']", "Drive cage")
        await pg.click("#save-pairing")
        await pg.wait_for_timeout(1000)
        cfg = api("GET", "/api/config")
        check("settings: channel + sensor names saved", cfg["channels"][0]["name"] == "Front" and cfg["sensor_names"][2] == "Drive cage")
        await pg.fill("#n-webhook", "http://127.0.0.1:8199/hook")
        await pg.click("#save-notify")
        await pg.wait_for_timeout(800)
        await pg.click("#test-notify")
        await pg.wait_for_timeout(1500)
        check("notify: test webhook delivered", any("test" in h.get("title", "") for h in HOOKS), HOOKS)
        await pg.fill("#alarms input[data-k='temp_high'][data-i='0']", "1")
        await pg.click("#save-alarms")
        await pg.wait_for_timeout(4000)
        s = api("GET", "/api/state")
        check("alarms: high temperature raised", any("limit 1" in a["msg"] for a in s["alarms"]), s["alarms"])
        check("alarms: notification sent", any("alarm" in h.get("title", "") for h in HOOKS), HOOKS)
        await pg.fill("#alarms input[data-k='temp_high'][data-i='0']", "")
        await pg.click("#save-alarms")
        await pg.wait_for_timeout(3000)
        check("alarms: cleared + notified", not api("GET", "/api/state")["alarms"] and any("cleared" in h.get("title", "") for h in HOOKS))

        # ---------------------------------------------------------------- profiles
        await pg.click("nav button[data-page=profiles]")
        await pg.wait_for_timeout(1000)
        await pg.fill("#prof-name", "Test")
        await pg.click("#prof-save")
        await pg.wait_for_timeout(1000)
        check("profiles: saved", "Test" in api("GET", "/api/profiles"))
        api("POST", "/api/commit", {"fans": {"3": {"mode": "manual", "power": 70}}})
        await pg.wait_for_timeout(1500)
        w1 = api("GET", "/api/state")["device"]["writes_total"]
        await pg.click("[data-apply='Test']")
        await pg.wait_for_timeout(2000)
        q = api("GET", "/api/pending")["data"]
        check("profiles: load queues the difference only", list(q["fans"]) == ["2"] and api("GET", "/api/state")["device"]["writes_total"] == w1, q)
        await pg.click("#discard-btn")
        await pg.wait_for_timeout(800)
        await pg.click("[data-del='Test']")
        await pg.wait_for_timeout(1000)
        check("profiles: deleted", "Test" not in api("GET", "/api/profiles"))
        check("backups: listed", await pg.locator("#backups tr").count() >= 1)
        raw = api("GET", "/api/backups/current")
        check("backups: current download is a 961-byte report", isinstance(raw, bytes) and len(raw) == 961 and raw[0] == 3)

        # ---------------------------------------------------------------- history, log, metrics, size
        await pg.click("nav button[data-page=history]")
        await pg.wait_for_timeout(1200)
        for m in ("15", "10080", "525600"):
            await pg.click(f"#hist-range button[data-min='{m}']")
            await pg.wait_for_timeout(500)
        check("history: all ranges load without errors", not errors, errors)
        await pg.click("nav button[data-page=log]")
        await pg.wait_for_timeout(1000)
        check("log page: writes table filled", await pg.locator("#log-writes tr").count() > 2)
        metrics = urllib.request.urlopen(urllib.request.Request(BASE + "/metrics", headers=HDR)).read().decode()
        if AUTH:
            try:
                urllib.request.urlopen(BASE + "/api/state")
                check("auth: API refuses requests without credentials", False)
            except urllib.error.HTTPError as e:
                check("auth: API refuses requests without credentials", e.code == 401)
        check("metrics: exported", "quadro_fan_rpm" in metrics and "quadro_up 1" in metrics)
        await pg.select_option("#ui-scale", "1.5")
        await pg.wait_for_timeout(400)
        check("size: 150 % applied", await pg.evaluate("document.documentElement.style.zoom") == "1.5")
        await pg.select_option("#ui-scale", "auto")

        check("no JavaScript errors", not errors, errors)
        await b.close()
    hook.shutdown()
    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    sys.exit(1 if failed else 0)


asyncio.run(main())

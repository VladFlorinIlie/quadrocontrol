"use strict";
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const COLORS = ["#3fa7ff", "#ff8a3d", "#3ecf8e", "#c77dff"];
const MODE_HINT = {
  manual: "Fixed output, stored and run by the Quadro itself.",
  curve: "16-point curve stored and run by the Quadro itself — keeps working if this app or the server stops.",
  pid: "The Quadro regulates the fan to hold the sensor at a target temperature (on-device PID).",
  software: "Curve computed by this app from any Quadro or host sensor (CPU, NVMe, …). The Quadro only receives the resulting power.",
};
let conflictSig = null;
let S = null, CFG = null, SOURCES = [], SPARK = null, sparkTime = 0;

async function api(method, url, body) {
  const opt = { method, headers: {} };
  if (body !== undefined) { opt.headers["Content-Type"] = "application/json"; opt.body = JSON.stringify(body); }
  const r = await fetch(url, opt);
  const txt = await r.text();
  let data = null; try { data = txt ? JSON.parse(txt) : null; } catch { data = txt; }
  if (!r.ok) throw new Error((data && data.detail) ? (typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail)) : r.statusText);
  return data;
}
const fmt = (v, d = 1) => (v === null || v === undefined || Number.isNaN(v)) ? "–" : Number(v).toFixed(d);
const esc = s => String(s).replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
function flash(el, text, cls = "ok") { el.textContent = text; el.className = "msg " + cls; if (cls === "ok") setTimeout(() => { if (el.textContent === text) el.textContent = ""; }, 4000); }

function sensorLabel(j) {
  return (S && S.sensor_names && S.sensor_names[j]) || `Sensor ${j + 1}`;
}
function srcLabel(src) {
  if (src < 0) return "no sensor";
  if (src < 4) return sensorLabel(src);
  const k = src - 4; return (CFG && CFG.soft_names[k]) || `Software sensor ${k + 1}`;
}
function swSourceLabel(id) {
  const s = SOURCES.find(x => x.id === id); if (s) return s.label;
  const m = id.match(/^q:temp(\d)$/); if (m) return sensorLabel(+m[1] - 1);
  return id.replace(/^h:/, "");
}
function modeText(i, f = S.settings && S.settings.fans[i], sw = S.software[i]) {
  if (sw.enabled) return `<b>Software curve</b> · ${sw.aggregate}(${sw.sources.map(swSourceLabel).map(esc).join(", ")})`;
  if (!f) return "";
  if (f.mode === "manual") return `<b>Manual</b> · ${fmt(f.power, 0)} %`;
  if (f.mode === "curve") return `<b>Curve controller</b> · ${esc(srcLabel(f.source))}`;
  if (f.mode === "pid") return `<b>Target ${fmt(f.pid.setpoint, 1)} °C</b> · ${esc(srcLabel(f.source))}`;
  return `<b>Mode ${f.mode_raw}</b> (set by aquasuite, not editable here)`;
}

// ------------------------------------------------------------------ staged changes ("Send to Quadro")
// The queue lives on the server (SQLite), so every browser sees the same one. Each edit replaces it with
// the version it was based on; if another browser changed it meanwhile the server answers 409 and we reload.
let PENDING = emptyPending(), PENDING_VERSION = null, pendingBusy = 0, saveChain = Promise.resolve();
function emptyPending() { return { fans: {}, software: {}, global: null, pairing: {} }; }
function syncPending(q) {           // called from poll with the server's queue
  // versions only go up: ignore a poll answer that left the server before our last save landed
  if (pendingBusy || !q || (PENDING_VERSION !== null && q.version <= PENDING_VERSION)) return;
  PENDING = { ...emptyPending(), ...q.data }; PENDING_VERSION = q.version;
  migrateLocalQueue();
}
function migrateLocalQueue() {      // queues from the previous version lived in this browser's localStorage
  let old = null;
  try { old = JSON.parse(localStorage.getItem("qc-pending")); localStorage.removeItem("qc-pending"); } catch { /* ignore */ }
  if (!old || !old.fans || pendingCount() > 0) return;
  if (Object.keys(old.fans).length || Object.keys(old.software || {}).length || old.global) {
    PENDING = { ...emptyPending(), ...old }; prunePending(); savePending();
  }
}
function savePending() {
  renderPending();
  const data = clone(PENDING);
  pendingBusy++;
  saveChain = saveChain.then(async () => {
    try {
      const q = await api("PUT", "/api/pending", { data, version: PENDING_VERSION });
      PENDING_VERSION = q.version;
    } catch (e) {
      const q = await api("GET", "/api/pending").catch(() => null);
      if (q) { PENDING = { ...emptyPending(), ...q.data }; PENDING_VERSION = q.version; }
      alert(`Could not save the queue: ${e.message}\nThe current queue was reloaded — please redo your last change.`);
    } finally { pendingBusy--; renderPending(); if (S) render(); }
  });
  return saveChain;
}
const clone = o => JSON.parse(JSON.stringify(o));
function deepAssign(dst, src) {
  for (const [k, v] of Object.entries(src)) {
    if (v && typeof v === "object" && !Array.isArray(v) && dst[k] && typeof dst[k] === "object") deepAssign(dst[k], v);
    else dst[k] = clone(v);
  }
  return dst;
}
function effFan(i) { const f = clone(S.settings.fans[i]); return PENDING.fans[i] ? deepAssign(f, PENDING.fans[i]) : f; }
function effSw(i) {
  if (PENDING.software[i]) return PENDING.software[i];
  if (PENDING.fans[i] && PENDING.fans[i].mode) return { ...S.software[i], enabled: false };
  return S.software[i];
}
function effGlobal() {
  const g = { temp_offsets: [...S.settings.temp_offsets], flow_pulses: S.settings.flow_pulses };
  if (PENDING.global) {
    if (PENDING.global.flow_pulses !== undefined) g.flow_pulses = PENDING.global.flow_pulses;
    (PENDING.global.temp_offsets || []).forEach((v, j) => { if (v !== null) g.temp_offsets[j] = v; });
  }
  return g;
}
const plain = html => html.replace(/<[^>]+>/g, "");
const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
function describeFan(i) {
  const cur = S.settings.fans[i], f = effFan(i), csw = S.software[i], sw = effSw(i), out = [];
  const from = plain(modeText(i, cur, csw)), to = plain(modeText(i, f, sw));
  if (from !== to) out.push(`${from} → ${to}`);
  if (!sw.enabled && f.mode === "curve" && !same(cur.curve.points, f.curve.points)) out.push("curve points changed");
  if (!sw.enabled && f.mode === "pid") {
    for (const k of ["p", "i", "d", "dtn", "hysteresis"]) if (cur.pid[k] !== f.pid[k]) out.push(`PID ${k}: ${cur.pid[k]} → ${f.pid[k]}`);
  }
  if (sw.enabled) {
    for (const k of ["points", "hysteresis", "step", "min_interval", "fail_power", "on_exit", "exit_power"])
      if (!same(csw[k], sw[k])) out.push(k === "points" ? "software curve points changed" : `${k.replace("_", " ")}: ${csw[k]} → ${sw[k]}`);
  }
  const pr = (PENDING.pairing || {})[i];
  if (pr !== undefined && pr !== S.channels[i].sensor) out.push(`channel pairing: ${sensorLabel(S.channels[i].sensor)} → ${sensorLabel(pr)}`);
  const L = { min_power: "min power", max_power: "max power", fallback_power: "fallback power", max_rpm: "max rpm", hold_min: "hold minimum", start_boost: "start boost" };
  for (const [k, label] of Object.entries(L)) if (cur.setup[k] !== f.setup[k]) out.push(`${label}: ${cur.setup[k]} → ${f.setup[k]}`);
  return out;
}
function describeGlobal() {
  const cur = { temp_offsets: S.settings.temp_offsets, flow_pulses: S.settings.flow_pulses }, g = effGlobal(), out = [];
  g.temp_offsets.forEach((v, j) => { if (v !== cur.temp_offsets[j]) out.push(`${sensorLabel(j)} offset: ${cur.temp_offsets[j]} → ${v} K`); });
  if (g.flow_pulses !== cur.flow_pulses) out.push(`flow pulses/litre: ${cur.flow_pulses} → ${g.flow_pulses}`);
  return out;
}
function prunePending() {   // drop staged entries that no longer change anything
  if (!S || !S.settings) return;
  for (const i of pendingFans())
    if (!describeFan(i).length) { delete PENDING.fans[i]; delete PENDING.software[i]; delete PENDING.pairing[i]; }
  if (PENDING.global && !describeGlobal().length) PENDING.global = null;
}
function pendingFans() {
  return [...new Set([...Object.keys(PENDING.fans), ...Object.keys(PENDING.software), ...Object.keys(PENDING.pairing || {})].map(Number))].sort();
}
function pendingCount() { return pendingFans().length + (PENDING.global ? 1 : 0); }
function renderConflicts() {
  const list = (S && S.pairing_conflicts) || [];
  const bar = $("#pairing-bar");
  bar.classList.toggle("hidden", !list.length);
  bar.innerHTML = list.map(c => {
    const ch = S.channels[c.fan];
    return `<div class="conflict"><span><b>${esc(ch.fan_name)}</b> (${esc(ch.name)}): on the Quadro its controller follows
      <b>${esc(sensorLabel(c.device_sensor))}</b>, but the app pairs it with <b>${esc(sensorLabel(c.app_sensor))}</b>.</span>
      <button data-fan="${c.fan + 1}" data-act="use_device" class="primary">Use the Quadro's: ${esc(sensorLabel(c.device_sensor))}</button>
      <button data-fan="${c.fan + 1}" data-act="keep_app">Keep ${esc(sensorLabel(c.app_sensor))} (queue change for the Quadro)</button>
      <button data-fan="${c.fan + 1}" data-act="ignore" class="ghost-btn">Ignore</button></div>`;
  }).join("");
  $$("#pairing-bar button").forEach(b => b.onclick = async () => {
    b.disabled = true;
    try { await api("POST", "/api/pairing/resolve", { fan: +b.dataset.fan, action: b.dataset.act }); PENDING_VERSION = null; S = await api("GET", "/api/state"); syncPending(S.pending); render(); }
    catch (e) { alert(e.message); b.disabled = false; }
  });
}
function renderPending() {
  const n = S && S.settings ? pendingCount() : 0;
  $("#send-btn").disabled = !n;
  $("#send-btn").textContent = n ? `Send to Quadro (${n})` : "Send to Quadro";
  $("#discard-btn").classList.toggle("hidden", !n);
  $("#pending-bar").classList.toggle("hidden", !n);
  $("#pending-text").textContent = n ? `${n} unsent change${n > 1 ? "s" : ""} — nothing reaches the Quadro until you press Send.` : "";
}
$("#discard-btn").onclick = () => {
  if (!confirm("Discard all unsent changes?")) return;
  PENDING = emptyPending(); savePending(); render(); if ($("#page-settings").classList.contains("active")) loadSettingsPage();
};
$("#send-btn").onclick = $("#pending-review").onclick = async () => {
  prunePending(); await savePending();
  const items = pendingFans().map(i => `<li><b>${esc(S.channels[i].name)} · ${esc(S.channels[i].fan_name)}</b><ul>${describeFan(i).map(d => `<li>${esc(d)}</li>`).join("")}</ul></li>`);
  if (PENDING.global) items.push(`<li><b>Sensor calibration</b><ul>${describeGlobal().map(d => `<li>${esc(d)}</li>`).join("")}</ul></li>`);
  if (!items.length) return;
  $("#review-list").innerHTML = items.join("");
  $("#rv-msg").textContent = "";
  $("#review").classList.remove("hidden");
};
$("#rv-cancel").onclick = () => $("#review").classList.add("hidden");
$("#rv-send").onclick = async () => {
  const btn = $("#rv-send");
  btn.disabled = true; flash($("#rv-msg"), "Sending…", "");
  try {
    await saveChain;
    await api("POST", "/api/pending/send", { version: PENDING_VERSION });
    PENDING_VERSION = null;   // take the (now empty) queue from the next poll
    flash($("#rv-msg"), "Sent and verified ✓");
    S = await api("GET", "/api/state"); render();
    setTimeout(() => $("#review").classList.add("hidden"), 800);
    if ($("#page-settings").classList.contains("active")) loadSettingsPage();
  } catch (e) { flash($("#rv-msg"), e.message + " — nothing was changed on the device.", "err"); }
  btn.disabled = false;
};

// ------------------------------------------------------------------ UI size (per browser)
let UI_SCALE = "auto";
try { UI_SCALE = localStorage.getItem("qc-scale") || "auto"; } catch { /* ignore */ }
function uiScale() {
  if (UI_SCALE !== "auto") return +UI_SCALE;
  return Math.min(2, Math.max(1, Math.round(window.innerWidth / 1600 * 4) / 4));
}
function applyScale() {
  document.documentElement.style.zoom = uiScale();
  // vh is zoomed too; charts size against this zoom-corrected unit instead
  document.documentElement.style.setProperty("--vh", `${window.innerHeight / uiScale() / 100}px`);
  $("#ui-scale").value = UI_SCALE;
  sparkTime = 0; ovTime = 0;
}
$("#ui-scale").onchange = e => { UI_SCALE = e.target.value; try { localStorage.setItem("qc-scale", UI_SCALE); } catch { /* ignore */ } applyScale(); if (S) render(); };
window.addEventListener("resize", () => applyScale());

// ------------------------------------------------------------------ navigation
$$("nav button").forEach(b => b.onclick = () => showPage(b.dataset.page));
function showPage(p) {
  $$("nav button").forEach(b => b.classList.toggle("active", b.dataset.page === p));
  $$(".page").forEach(s => s.classList.toggle("active", s.id === "page-" + p));
  if (p === "history") loadHistory();
  if (p === "settings") loadSettingsPage();
  if (p === "profiles") loadProfilesPage();
  if (p === "log") loadLogPage();
}

// ------------------------------------------------------------------ polling
async function poll() {
  try {
    S = await api("GET", "/api/state");
    if (!CFG) CFG = await api("GET", "/api/config");
    syncPending(S.pending);
    render();
  } catch (e) {
    $("#devstatus").innerHTML = `<span class="dot" style="background:var(--bad)"></span>app unreachable`;
  }
  setTimeout(poll, 1500);
}

function render() {
  const d = S.device, st = S.status;
  $("#devname").textContent = (CFG && CFG.device_name) || "Quadro";
  const live = d.connected && S.status_age !== null && S.status_age < 5;
  $("#devstatus").innerHTML = `<span class="dot" style="background:${live ? "var(--ok)" : "var(--bad)"}"></span>` +
    (d.connected ? `${esc(d.kind === d.path ? d.kind : `${d.kind} ${d.path || ""}`)}${st ? ` · ${st.serial} · fw ${st.firmware}` : ""}` : "disconnected");
  const ban = $("#banner");
  if (!d.connected) {
    ban.className = "banner";
    ban.innerHTML = `Quadro not connected: ${esc(d.error || "…")}<br><small>Is the USB device still passed through to the Windows VM? ` +
      `Is <code>/dev/hidraw*</code> available inside the container (privileged or device mapping)?</small>`;
  } else if (S.simulated) {
    ban.className = "banner sim"; ban.textContent = "Simulator mode (QUADRO_SIMULATE=1) — no real hardware is being controlled.";
  } else ban.className = "banner hidden";
  if (!st) return;

  // top strip
  const alarms = S.alarms || [];
  $("#strip").innerHTML = [
    ["Flow", `${fmt(st.flow_lph, 1)} l/h`], ["Supply", `${fmt(st.volt12, 2)} V`],
    ["Total fan power", `${fmt(st.fans.reduce((a, f) => a + f.power, 0), 2)} W`],
    ["Device writes", `${d.writes_total}`],
  ].map(([k, v]) => `<div class="pill"><div class="k">${k}</div><div class="v">${v}</div></div>`).join("") +
    alarms.map(a => `<div class="pill alarm"><div class="k">Alarm</div><div class="v">${esc(a.msg)}</div></div>`).join("");

  // channel cards
  const wrap = $("#channels");
  if (wrap.children.length !== 4) {
    wrap.innerHTML = [0, 1, 2, 3].map(i => `
      <div class="ch" id="ch${i}" style="--cc:${COLORS[i]}">
        <div class="ch-head"><span class="name"></span><button class="edit">Edit</button></div>
        <div class="ch-pair">
          <div><div class="sub sname"></div><div class="big temp"></div></div>
          <div class="link">→</div>
          <div class="fan"><div class="sub fname"></div><div class="big rpm"></div></div>
        </div>
        <div class="bar"><div class="outbar"></div></div>
        <div class="details"></div>
        <canvas class="spark"></canvas>
        <div class="spark-key"><span><i class="solid"></i>temperature</span><span><i class="dotted"></i>fan output</span><span class="win">last 30 min</span></div>
        <div class="mode"><span class="mtext"></span><span class="sw"></span></div>
      </div>`).join("");
    $$(".ch .edit").forEach((b, i) => b.onclick = () => openEditor(i));
  }
  for (let i = 0; i < 4; i++) {
    const card = $("#ch" + i), ch = S.channels[i], j = ch.sensor, f = st.fans[i], t = st.temps[j];
    $(".name", card).textContent = ch.name;
    $(".sname", card).textContent = sensorLabel(j);
    $(".fname", card).textContent = ch.fan_name;
    $(".temp", card).innerHTML = t === null ? `<small>not connected</small>` : `${fmt(t, 1)}<small> °C</small>`;
    $(".rpm", card).innerHTML = `${f.rpm}<small> rpm</small>`;
    $(".outbar", card).style.width = `${Math.max(0, Math.min(100, f.output))}%`;
    $(".details", card).innerHTML = `<span>${fmt(f.output, 1)} %</span><span>${fmt(f.voltage, 2)} V</span><span>${fmt(f.current * 1000, 0)} mA</span><span>${fmt(f.power, 2)} W</span>`;
    const staged = S.settings && pendingFans().includes(i);
    $(".mtext", card).innerHTML = S.settings ? modeText(i, effFan(i), effSw(i)) + (staged ? ' <span class="tag">unsent</span>' : "") : "";
    const sws = S.software_state[i];
    $(".sw", card).textContent = S.software[i].enabled ? (sws.note || (sws.target !== null ? `→ ${fmt(sws.target, 0)} %` : "")) : "";
    card.classList.toggle("alarm", alarms.some(a => a.msg.includes(sensorLabel(j)) || a.msg.includes(ch.fan_name)));
  }
  renderPending();
  if (conflictSig !== JSON.stringify(S.pairing_conflicts)) { conflictSig = JSON.stringify(S.pairing_conflicts); renderConflicts(); }
  renderSparks();
  renderOverviewChart();
  $("#events").innerHTML = (S.events || []).slice().reverse().map(e =>
    `<div class="${e.level}">${new Date(e.time * 1000).toLocaleString()} · ${esc(e.msg)}</div>`).join("") || "<div>No events.</div>";
  if (!$("#editor").classList.contains("hidden")) renderEditorLive();
}

let ovMin = 360, ovData = null, ovTime = 0;
$$("#ov-range button").forEach(b => b.onclick = () => { ovMin = +b.dataset.min; ovTime = 0; $$("#ov-range button").forEach(x => x.classList.toggle("active", x === b)); renderOverviewChart(); });
async function renderOverviewChart() {
  if (!$("#page-overview").classList.contains("active")) return;
  if (Date.now() - ovTime > 15000) {
    ovTime = Date.now();
    try { ovData = await api("GET", `/api/history?minutes=${ovMin}&points=500`); } catch { return; }
  }
  if (!ovData) return;
  const series = [];
  for (let i = 0; i < 4; i++) {
    const j = S.channels[i].sensor;
    series.push({ data: ovData.series["temp" + (j + 1)], color: COLORS[i], axis: "l" });
    series.push({ data: ovData.series["out" + (i + 1)], color: COLORS[i], axis: "r", dash: [4, 3] });
  }
  drawChart($("#ov-chart"), ovData.t, series, { lunit: "°C", runit: "% fan output" });
  $("#ov-legend").innerHTML = `<span class="key"><i class="solid"></i>temperature (°C, left)</span><span class="key"><i class="dotted"></i>fan output (%, right)</span>` + S.channels.map((c, i) => `<span><i style="background:${COLORS[i]}"></i>${esc(sensorLabel(c.sensor))} / ${esc(c.fan_name)}</span>`).join("");
}

async function renderSparks() {
  if (Date.now() - sparkTime > 15000) {
    sparkTime = Date.now();
    try { SPARK = await api("GET", "/api/history?minutes=30&points=180"); } catch { return; }
  }
  if (!SPARK) return;
  for (let i = 0; i < 4; i++) {
    const j = S.channels[i].sensor;
    drawChart($("#ch" + i + " canvas.spark"), SPARK.t, [
      { data: SPARK.series["temp" + (j + 1)], color: COLORS[i], axis: "l" },
      { data: SPARK.series["out" + (i + 1)], color: "#8b95a3", axis: "r", dash: [3, 3] },
    ], { compact: true });
  }
}

// ------------------------------------------------------------------ charts
function setupCanvas(c) {
  const dpr = (window.devicePixelRatio || 1) * uiScale(), w = c.clientWidth, h = c.clientHeight;
  if (c.width !== Math.round(w * dpr) || c.height !== Math.round(h * dpr)) { c.width = Math.round(w * dpr); c.height = Math.round(h * dpr); }
  const g = c.getContext("2d"); g.setTransform(dpr, 0, 0, dpr, 0, 0); g.clearRect(0, 0, w, h);
  return [g, w, h];
}
function niceRange(vals, pad, floor0) {
  const v = vals.filter(x => x !== null && !Number.isNaN(x));
  if (!v.length) return [0, 1];
  let lo = Math.min(...v), hi = Math.max(...v);
  if (hi - lo < 2) { lo -= 1; hi += 1; }
  lo = Math.floor(lo - pad); hi = Math.ceil(hi + pad);
  if (floor0) lo = Math.max(0, lo);
  return [lo, hi];
}
function drawChart(c, t, series, o = {}) {
  const [g, w, h] = setupCanvas(c);
  const compact = !!o.compact, padL = compact ? 2 : 42, padR = compact ? 2 : 42, padT = compact ? 6 : 22, padB = compact ? 2 : 22;
  const n = t.length; if (n < 2) return;
  const t0 = t[0], t1 = t[n - 1];
  const L = series.filter(s => s.axis === "l"), R = series.filter(s => s.axis === "r");
  const [lmin, lmax] = o.lrange || niceRange(L.flatMap(s => s.data), 1, o.lfloor0);
  const [rmin, rmax] = o.rrange || [0, 100];
  const X = v => padL + (v - t0) / Math.max(1, t1 - t0) * (w - padL - padR);
  const Y = (v, ax) => { const [a, b] = ax === "r" ? [rmin, rmax] : [lmin, lmax]; return padT + (1 - (v - a) / (b - a || 1)) * (h - padT - padB); };
  if (!compact) {
    g.strokeStyle = "#2a313b"; g.fillStyle = "#8b95a3"; g.font = "11px system-ui"; g.lineWidth = 1;
    for (let k = 0; k <= 4; k++) {
      const y = padT + k / 4 * (h - padT - padB);
      g.beginPath(); g.moveTo(padL, y); g.lineTo(w - padR, y); g.stroke();
      g.textAlign = "right"; g.fillText(fmt(lmax - k / 4 * (lmax - lmin), 0), padL - 6, y + 4);
      if (R.length) { g.textAlign = "left"; g.fillText(fmt(rmax - k / 4 * (rmax - rmin), 0), w - padR + 6, y + 4); }
    }
    g.font = "600 11px system-ui"; g.fillStyle = "#c3cad3";
    if (o.lunit) { g.textAlign = "left"; g.fillText(o.lunit, 4, 12); }
    if (o.runit && R.length) { g.textAlign = "right"; g.fillText(o.runit, w - 4, 12); }
    g.font = "11px system-ui"; g.fillStyle = "#8b95a3";
    g.textAlign = "center";
    const span = t1 - t0;
    for (let k = 0; k <= 6; k++) {
      const tv = t0 + k / 6 * span, d = new Date(tv * 1000);
      const lab = span > 3 * 86400 ? d.toLocaleDateString([], { day: "numeric", month: "short" })
        : span > 20 * 3600 ? d.toLocaleString([], { weekday: "short", hour: "2-digit", minute: "2-digit" })
        : d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
      g.fillText(lab, X(tv), h - 6);
    }
  }
  for (const s of series) {
    g.strokeStyle = s.color; g.lineWidth = compact ? 1.5 : 1.8; g.setLineDash(s.dash || []);
    g.beginPath(); let pen = false;
    for (let k = 0; k < n; k++) {
      const v = s.data[k]; if (v === null || v === undefined) { pen = false; continue; }
      const x = X(t[k]), y = Y(v, s.axis);
      if (pen) g.lineTo(x, y); else { g.moveTo(x, y); pen = true; }
    }
    g.stroke(); g.setLineDash([]);
  }
}

// ------------------------------------------------------------------ curve editor
class CurveEditor {
  constructor(canvas, { fixed = null, color = "#3fa7ff", onChange = () => {} } = {}) {
    this.c = canvas; this.fixed = fixed; this.color = color; this.onChange = onChange;
    this.pts = []; this.marker = null; this.drag = -1; this.x0 = 15; this.x1 = 70;
    canvas.addEventListener("pointerdown", e => this.down(e));
    canvas.addEventListener("pointermove", e => this.move(e));
    canvas.addEventListener("pointerup", () => this.up());
    canvas.addEventListener("pointercancel", () => this.up());
    canvas.addEventListener("dblclick", e => this.add(e));
    canvas.addEventListener("contextmenu", e => { e.preventDefault(); this.remove(e); });
  }
  set(points) {
    this.pts = points.map(p => [+p[0], +p[1]]);
    const ts = this.pts.map(p => p[0]);
    this.x0 = Math.min(15, Math.floor((Math.min(...ts) - 5) / 5) * 5);
    this.x1 = Math.max(60, Math.ceil((Math.max(...ts) + 5) / 5) * 5);
    this.draw();
  }
  geom() { const w = this.c.clientWidth, h = this.c.clientHeight; return { w, h, l: 44, r: 14, t: 12, b: 26 }; }
  px(t, p) { const g = this.geom(); return [g.l + (t - this.x0) / (this.x1 - this.x0) * (g.w - g.l - g.r), g.t + (1 - p / 100) * (g.h - g.t - g.b)]; }
  val(x, y) { const g = this.geom(); return [this.x0 + (x - g.l) / (g.w - g.l - g.r) * (this.x1 - this.x0), (1 - (y - g.t) / (g.h - g.t - g.b)) * 100]; }
  pos(e) {   // getBoundingClientRect/clientX are zoomed, clientWidth is not
    const r = this.c.getBoundingClientRect(), k = this.c.clientWidth / (r.width || 1);
    return [(e.clientX - r.left) * k, (e.clientY - r.top) * k];
  }
  nearest(x, y, max = 12) {
    let best = -1, bd = max * max;
    this.pts.forEach((p, k) => { const [px, py] = this.px(...p); const d = (px - x) ** 2 + (py - y) ** 2; if (d < bd) { bd = d; best = k; } });
    return best;
  }
  down(e) { const [x, y] = this.pos(e); this.drag = this.nearest(x, y); if (this.drag >= 0) this.c.setPointerCapture(e.pointerId); }
  move(e) {
    const [x, y] = this.pos(e);
    if (this.drag < 0) { this.c.style.cursor = this.nearest(x, y) >= 0 ? "grab" : "crosshair"; return; }
    let [t, p] = this.val(x, y);
    const k = this.drag, lo = k > 0 ? this.pts[k - 1][0] : this.x0, hi = k < this.pts.length - 1 ? this.pts[k + 1][0] : this.x1;
    t = Math.round(Math.min(hi, Math.max(lo, t)) * 10) / 10;
    p = Math.round(Math.min(100, Math.max(0, p)) * 2) / 2;
    this.pts[k] = [t, p]; this.draw(); this.onChange(this.pts);
  }
  up() { this.drag = -1; }
  add(e) {
    if (this.fixed || this.pts.length >= 16) return;
    const [x, y] = this.pos(e); let [t, p] = this.val(x, y);
    t = Math.round(t * 10) / 10; p = Math.round(Math.min(100, Math.max(0, p)) * 2) / 2;
    if (this.pts.some(q => q[0] === t)) return;
    this.pts.push([t, p]); this.pts.sort((a, b) => a[0] - b[0]); this.draw(); this.onChange(this.pts);
  }
  remove(e) {
    if (this.fixed || this.pts.length <= 2) return;
    const [x, y] = this.pos(e), k = this.nearest(x, y); if (k < 0) return;
    this.pts.splice(k, 1); this.draw(); this.onChange(this.pts);
  }
  setMarker(t, p) { this.marker = (t === null || t === undefined) ? null : [t, p]; this.draw(); }
  draw() {
    const [g, w, h] = setupCanvas(this.c), G = this.geom();
    g.font = "11px system-ui"; g.strokeStyle = "#2a313b"; g.fillStyle = "#8b95a3"; g.lineWidth = 1;
    for (let p = 0; p <= 100; p += 20) { const [, y] = this.px(this.x0, p); g.beginPath(); g.moveTo(G.l, y); g.lineTo(w - G.r, y); g.stroke(); g.textAlign = "right"; g.fillText(p + "%", G.l - 6, y + 4); }
    for (let t = Math.ceil(this.x0 / 5) * 5; t <= this.x1; t += 5) { const [x] = this.px(t, 0); g.beginPath(); g.moveTo(x, G.t); g.lineTo(x, h - G.b); g.stroke(); g.textAlign = "center"; g.fillText(t + "°", x, h - 8); }
    if (!this.pts.length) return;
    const first = this.px(this.x0, this.pts[0][1]), last = this.px(this.x1, this.pts[this.pts.length - 1][1]);
    g.beginPath(); g.moveTo(...first); this.pts.forEach(p => g.lineTo(...this.px(...p))); g.lineTo(...last);
    g.strokeStyle = this.color; g.lineWidth = 2; g.stroke();
    g.lineTo(last[0], h - G.b); g.lineTo(first[0], h - G.b); g.closePath(); g.fillStyle = this.color + "22"; g.fill();
    this.pts.forEach((p, k) => { const [x, y] = this.px(...p); g.beginPath(); g.arc(x, y, k === this.drag ? 6 : 4.5, 0, 7); g.fillStyle = "#0f1216"; g.fill(); g.strokeStyle = this.color; g.lineWidth = 2; g.stroke(); });
    if (this.marker) {
      const [mt, mp] = this.marker, [x] = this.px(Math.min(this.x1, Math.max(this.x0, mt)), 0);
      g.strokeStyle = "#f5b942"; g.setLineDash([4, 4]); g.beginPath(); g.moveTo(x, G.t); g.lineTo(x, h - G.b); g.stroke(); g.setLineDash([]);
      if (mp !== null && mp !== undefined) { const [, y] = this.px(mt, mp); g.beginPath(); g.arc(x, y, 5, 0, 7); g.fillStyle = "#f5b942"; g.fill(); }
      g.fillStyle = "#f5b942"; g.textAlign = "left"; g.fillText(`${fmt(mt, 1)} °C`, x + 6, G.t + 12);
    }
  }
}

// ------------------------------------------------------------------ channel editor
let ED = { i: 0, mode: "manual" };
const cvEd = new CurveEditor($("#cv-canvas"), { fixed: 16, onChange: pts => renderPointTable(pts) });
const swEd = new CurveEditor($("#sw-canvas"), { color: "#3ecf8e" });

function sourceOptions(sel, current) {
  const opts = [];
  for (let j = 0; j < 4; j++) opts.push([j, sensorLabel(j) === `Sensor ${j + 1}` ? sensorLabel(j) : `${sensorLabel(j)} (temp ${j + 1})`]);
  const soft = (S.status && S.status.soft) || [];
  for (let k = 0; k < 16; k++) if (soft[k] !== null || current === k + 4) opts.push([k + 4, (CFG.soft_names[k] || `Software sensor ${k + 1}`)]);
  sel.innerHTML = opts.map(([v, l]) => `<option value="${v}">${esc(l)}</option>`).join("");
  sel.value = String(current);
}

async function openEditor(i) {
  if (!S.settings) return alert("Device settings not loaded yet.");
  try { SOURCES = await api("GET", "/api/sources"); } catch { SOURCES = []; }
  ED = { i, mode: null };
  const f = effFan(i), sw = effSw(i), ch = S.channels[i], paired = ch.sensor;
  $("#ed-title").textContent = `${ch.name} — ${sensorLabel(ch.sensor)} → ${ch.fan_name}`;
  $("#ed-msg").textContent = "";
  cvEd.color = COLORS[i];
  // manual
  $("#man-power").value = f.power; $("#man-val").textContent = `${fmt(f.power, 0)} %`;
  // curve (default source = paired sensor if none set)
  const src = f.source >= 0 ? f.source : paired;
  sourceOptions($("#cv-source"), f.mode === "curve" ? src : paired);
  cvEd.set(f.curve.points); renderPointTable(cvEd.pts);
  // pid
  sourceOptions($("#pid-source"), f.mode === "pid" ? src : paired);
  for (const k of ["setpoint", "p", "i", "d", "dtn"]) $("#pid-" + k).value = f.pid[k];
  $("#pid-hyst").value = f.pid.hysteresis;
  // software
  renderSwSources(sw.sources);
  $("#sw-agg").value = sw.aggregate; $("#sw-hyst").value = sw.hysteresis; $("#sw-step").value = sw.step;
  $("#sw-interval").value = sw.min_interval; $("#sw-fail").value = sw.fail_power; $("#sw-exit").value = sw.on_exit; $("#sw-exitpow").value = sw.exit_power;
  // setup
  $("#su-min").value = f.setup.min_power; $("#su-max").value = f.setup.max_power; $("#su-fallback").value = f.setup.fallback_power;
  $("#su-rpm").value = f.setup.max_rpm; $("#su-hold").checked = f.setup.hold_min; $("#su-boost").checked = f.setup.start_boost;
  $("#ed-revert").classList.toggle("hidden", !pendingFans().includes(i));
  $("#ed-pair-check").checked = true;
  $("#editor").classList.remove("hidden");
  setMode(sw.enabled ? "software" : (MODE_HINT[f.mode] ? f.mode : "manual"));
  swEd.set(sw.points);
  renderEditorLive();
}
function renderSwSources(selected) {
  const groups = {};
  for (const s of SOURCES) (groups[s.group] = groups[s.group] || []).push(s);
  $("#sw-sources").innerHTML = Object.entries(groups).map(([gname, list]) => `<div class="grp">${esc(gname)}</div>` +
    list.map(s => `<label><input type="checkbox" value="${esc(s.id)}" ${selected.includes(s.id) ? "checked" : ""}> ${esc(s.label)}<span class="v">${fmt(s.value, 1)} °</span></label>`).join("")).join("");
}
function setMode(m) {
  ED.mode = m;
  $$("#ed-modes button").forEach(b => b.classList.toggle("active", b.dataset.mode === m));
  $$(".ed-pane").forEach(p => p.classList.toggle("active", p.dataset.pane === m));
  $("#ed-modehint").textContent = MODE_HINT[m];
  updatePairHint();
  requestAnimationFrame(() => { cvEd.draw(); swEd.draw(); renderEditorLive(); });
}
$$("#ed-modes button").forEach(b => b.onclick = () => setMode(b.dataset.mode));
$("#man-power").oninput = e => $("#man-val").textContent = `${fmt(e.target.value, 1)} %`;
$("#ed-close").onclick = $("#ed-cancel").onclick = () => $("#editor").classList.add("hidden");
$("#cv-source").onchange = () => { renderEditorLive(); updatePairHint(); };
$("#pid-source").onchange = () => updatePairHint();
function editorSource() {
  if (ED.mode === "curve") return +$("#cv-source").value;
  if (ED.mode === "pid") return +$("#pid-source").value;
  return null;
}
function updatePairHint() {
  const src = editorSource(), ch = S.channels[ED.i];
  const show = src !== null && src >= 0 && src < 4 && src !== ch.sensor;
  $("#ed-pair").classList.toggle("hidden", !show);
  if (show) $("#ed-pair-text").textContent = `Also pair ${ch.name} with ${sensorLabel(src)} (card, alarms, history) — currently ${sensorLabel(ch.sensor)}`;
}

function renderPointTable(pts) {
  $("#cv-table").innerHTML = pts.map((p, k) => `<div>${k + 1}. <input type="number" step="0.1" data-k="${k}" data-f="0" value="${p[0]}">°C <input type="number" step="0.5" data-k="${k}" data-f="1" value="${p[1]}">%</div>`).join("");
  $$("#cv-table input").forEach(inp => inp.onchange = () => {
    const k = +inp.dataset.k, f = +inp.dataset.f; cvEd.pts[k][f] = +inp.value; cvEd.draw();
  });
}
$("#qf-apply").onclick = () => {
  const t0 = +$("#qf-t0").value, p0 = +$("#qf-p0").value, t1 = +$("#qf-t1").value, p1 = +$("#qf-p1").value, e = +$("#qf-shape").value;
  if (!(t1 > t0)) return flash($("#ed-msg"), "Quick fill: end temperature must be above start.", "err");
  const pts = [];
  for (let k = 0; k < 16; k++) { const x = k / 15; pts.push([Math.round((t0 + (t1 - t0) * x) * 10) / 10, Math.round((p0 + (p1 - p0) * Math.pow(x, e)) * 2) / 2]); }
  cvEd.set(pts); renderPointTable(pts);
};

function renderEditorLive() {
  if (!S || !S.status) return;
  const i = ED.i, st = S.status, f = st.fans[i], ch = S.channels[i], sws = S.software_state[i];
  const temp = st.temps[ch.sensor];
  const dev = S.settings.fans[i], ctl = (st.controller_out || [])[i];
  let html = `<span>${esc(sensorLabel(ch.sensor))}: <b>${fmt(temp, 1)} °C</b></span><span>${esc(ch.fan_name)}: <b>${f.rpm} rpm</b> · <b>${fmt(f.output, 1)} %</b></span><span>Now: ${modeText(i)}</span>`;
  if (ctl !== undefined && dev.mode !== "manual")
    html += `<span>Controller <b>${fmt(ctl, 1)} %</b> → fan ${fmt(f.output, 1)} % (scaled into ${fmt(dev.setup.min_power, 0)}–${fmt(dev.setup.max_power, 0)} %)</span>`;
  if (!MODE_HINT[dev.mode]) html += `<span class="warnline">This fan is in a mode this app can't edit (mode ${dev.mode_raw}, set in aquasuite). Queuing a change here replaces it.</span>`;
  if (S.software[i].enabled) html += `<span>Software: input <b>${fmt(sws.input, 1)}</b> → target <b>${fmt(sws.target, 0)} %</b> (written ${fmt(sws.applied, 0)} %) ${esc(sws.note || "")}</span>`;
  $("#ed-live").innerHTML = html;
  if (ED.mode === "curve") {
    const src = +$("#cv-source").value, t = src < 4 ? st.temps[src] : st.soft[src - 4];
    const live = (st.controller_out || [])[i];
    cvEd.setMarker(t, S.settings.fans[i].mode === "curve" && +$("#cv-source").value === S.settings.fans[i].source ? live : null);
  } else if (ED.mode === "software") {
    swEd.setMarker(S.software[i].enabled ? sws.input : null, S.software[i].enabled ? f.output : null);
  }
}

function setupPatch() {
  return { min_power: +$("#su-min").value, max_power: +$("#su-max").value, fallback_power: +$("#su-fallback").value,
    max_rpm: +$("#su-rpm").value, hold_min: $("#su-hold").checked, start_boost: $("#su-boost").checked };
}
$("#ed-apply").onclick = () => {
  const i = ED.i, msg = $("#ed-msg");
  const setup = setupPatch();
  try {
    if (+setup.min_power > +setup.max_power) throw new Error("Minimum power must be ≤ maximum power.");
    delete PENDING.software[i];
    if (ED.mode === "manual") PENDING.fans[i] = { mode: "manual", power: +$("#man-power").value, setup };
    else if (ED.mode === "curve") PENDING.fans[i] = { mode: "curve", source: +$("#cv-source").value, curve: { points: clone(cvEd.pts) }, setup };
    else if (ED.mode === "pid") PENDING.fans[i] = { mode: "pid", source: +$("#pid-source").value, setup,
      pid: { setpoint: +$("#pid-setpoint").value, p: +$("#pid-p").value, i: +$("#pid-i").value, d: +$("#pid-d").value, dtn: +$("#pid-dtn").value, hysteresis: +$("#pid-hyst").value } };
    else {
      const sources = $$("#sw-sources input:checked").map(x => x.value);
      if (!sources.length) throw new Error("Pick at least one source sensor.");
      PENDING.fans[i] = { setup };
      PENDING.software[i] = { enabled: true, sources, aggregate: $("#sw-agg").value, points: clone(swEd.pts),
        hysteresis: +$("#sw-hyst").value, step: +$("#sw-step").value, min_interval: +$("#sw-interval").value,
        fail_power: +$("#sw-fail").value, on_exit: $("#sw-exit").value, exit_power: +$("#sw-exitpow").value };
    }
  } catch (e) { return flash(msg, e.message, "err"); }
  PENDING.pairing = PENDING.pairing || {};
  const src = editorSource();
  if (src !== null && src < 4 && src !== S.channels[i].sensor && $("#ed-pair-check").checked) PENDING.pairing[i] = src;
  else delete PENDING.pairing[i];
  prunePending(); savePending(); render();
  $("#editor").classList.add("hidden");
};
$("#ed-revert").onclick = () => {
  delete PENDING.fans[ED.i]; delete PENDING.software[ED.i]; delete (PENDING.pairing || {})[ED.i]; savePending(); render(); openEditor(ED.i);
};

// ------------------------------------------------------------------ history page
let histMin = 60;
const HIST_SERIES = [];
for (let i = 0; i < 4; i++) {
  HIST_SERIES.push({ key: `temp${i + 1}`, label: () => sensorLabel(i), color: COLORS[i], axis: "l", on: true });
  HIST_SERIES.push({ key: `out${i + 1}`, label: () => `${S.channels[i].fan_name} %`, color: COLORS[i], axis: "r", dash: [4, 3], on: true });
}
$$("#hist-range button").forEach(b => b.onclick = () => { histMin = +b.dataset.min; $$("#hist-range button").forEach(x => x.classList.toggle("active", x === b)); loadHistory(); });
async function loadHistory() {
  if (!S) return;
  const h = await api("GET", `/api/history?minutes=${histMin}&points=800`);
  $("#hist-legend").innerHTML = `<span class="key"><i class="solid"></i>temperature (°C, left)</span><span class="key"><i class="dotted"></i>fan output (%, right)</span>` + HIST_SERIES.map((s, k) => `<label><input type="checkbox" data-k="${k}" ${s.on ? "checked" : ""}><i class="${s.dash ? "dotted" : "solid"}" style="--c:${s.color}"></i>${esc(s.label())}</label>`).join("");
  $$("#hist-legend input").forEach(cb => cb.onchange = () => { HIST_SERIES[+cb.dataset.k].on = cb.checked; loadHistory(); });
  drawChart($("#hist-main"), h.t, HIST_SERIES.filter(s => s.on).map(s => ({ data: h.series[s.key], color: s.color, axis: s.axis, dash: s.dash })),
    { lunit: "°C", runit: "% fan output" });
  drawChart($("#hist-rpm"), h.t, [0, 1, 2, 3].map(i => ({ data: h.series[`rpm${i + 1}`], color: COLORS[i], axis: "l" })), { lfloor0: true, lunit: "rpm" });
}
setInterval(() => { if ($("#page-history").classList.contains("active")) loadHistory(); }, 15000);
window.addEventListener("resize", () => { if ($("#page-history").classList.contains("active")) loadHistory(); sparkTime = 0; });

// ------------------------------------------------------------------ settings page
async function loadSettingsPage() {
  CFG = await api("GET", "/api/config");
  $("#cfg-devname").value = CFG.device_name;
  $("#pairing").innerHTML = `<tr><th>Channel</th><th>Fan output</th><th>Fan name</th><th>Paired sensor</th></tr>` +
    CFG.channels.map((c, i) => `<tr><td><input type="text" data-i="${i}" data-f="name" value="${esc(c.name)}"></td>
      <td class="hint">Fan ${i + 1}</td>
      <td><input type="text" data-i="${i}" data-f="fan_name" value="${esc(c.fan_name)}"></td>
      <td><select data-i="${i}" data-f="sensor">${[0, 1, 2, 3].map(j => `<option value="${j}" ${c.sensor === j ? "selected" : ""}>${esc(CFG.sensor_names[j])} (temp ${j + 1})</option>`).join("")}</select></td></tr>`).join("");
  $("#sensor-names").innerHTML = `<tr><th>Input</th><th>Sensor name</th><th>Reading</th></tr>` + [0, 1, 2, 3].map(j =>
    `<tr><td class="hint">Temp ${j + 1}</td><td><input type="text" data-j="${j}" value="${esc(CFG.sensor_names[j])}"></td>
     <td>${fmt(S && S.status && S.status.temps[j], 1)} °C</td></tr>`).join("");
  const s = S && S.settings ? effGlobal() : null;
  $("#offsets").innerHTML = `<tr><th>Sensor</th><th>Reading</th><th>Offset (K)</th></tr>` + [0, 1, 2, 3].map(j =>
    `<tr><td>${esc(sensorLabel(j))} <span class="hint">(temp ${j + 1})</span></td><td>${fmt(S && S.status && S.status.temps[j], 2)} °C</td>
     <td><input type="number" step="0.01" min="-15" max="15" data-j="${j}" value="${s ? s.temp_offsets[j] : 0}"></td></tr>`).join("");
  $("#flow-pulses").value = s ? s.flow_pulses : "";
  const a = CFG.alarms;
  $("#alarms").innerHTML = `<tr><th>Channel</th><th>Temp high (°C)</th><th>Fan below (rpm)</th></tr>` + CFG.channels.map((c, i) =>
    `<tr><td>${esc(c.name)}</td><td><input type="number" step="0.5" data-k="temp_high" data-i="${i}" value="${a.temp_high[i] ?? ""}"></td>
     <td><input type="number" data-k="fan_min_rpm" data-i="${i}" value="${a.fan_min_rpm[i] ?? ""}"></td></tr>`).join("");
  $("#al-missing").checked = a.sensor_missing; $("#al-flow").value = a.flow_min ?? ""; $("#al-repeat").value = a.repeat_minutes;
  $("#n-gotify").value = CFG.notify.gotify_url; $("#n-token").value = CFG.notify.gotify_token; $("#n-webhook").value = CFG.notify.webhook_url;
  $("#softnames").innerHTML = CFG.soft_names.map((n, k) => `<input type="text" data-k="${k}" value="${esc(n)}">`).join("");
  const st = S && S.status, d = S && S.device;
  $("#devinfo").innerHTML = st ? [["Serial", st.serial], ["Firmware", st.firmware], ["Power cycles", st.power_cycles],
    ["Runtime", `${Math.round(st.runtime_s / 3600)} h`], ["Access", `${d.kind} ${d.path}`], ["Settings writes (total)", d.writes_total]]
    .map(([k, v]) => `<dt>${k}</dt><dd>${esc(v)}</dd>`).join("") : "<dt>Status</dt><dd>not connected</dd>";
}
async function saveCfg(patch, btn) {
  try { CFG = await api("PUT", "/api/config", patch); btn.textContent = "Saved ✓"; } catch (e) { alert(e.message); }
  setTimeout(() => btn.textContent = btn.dataset.label || "Save", 1500);
}
$("#save-pairing").onclick = e => {
  const ch = CFG.channels.map(c => ({ ...c }));
  $$("#pairing [data-i]").forEach(el => { const i = +el.dataset.i, f = el.dataset.f; ch[i][f] = f === "sensor" ? +el.value : el.value; });
  const names = [...CFG.sensor_names]; $$("#sensor-names input").forEach(el => names[+el.dataset.j] = el.value);
  saveCfg({ channels: ch, sensor_names: names, device_name: $("#cfg-devname").value }, e.target);
};
$("#save-alarms").onclick = e => {
  const a = { temp_high: [null, null, null, null], fan_min_rpm: [null, null, null, null] };
  $$("#alarms input").forEach(el => a[el.dataset.k][+el.dataset.i] = el.value === "" ? null : +el.value);
  a.sensor_missing = $("#al-missing").checked; a.flow_min = $("#al-flow").value === "" ? null : +$("#al-flow").value; a.repeat_minutes = +$("#al-repeat").value || 60;
  saveCfg({ alarms: a }, e.target);
};
$("#save-notify").onclick = e => saveCfg({ notify: { gotify_url: $("#n-gotify").value, gotify_token: $("#n-token").value, webhook_url: $("#n-webhook").value } }, e.target);
$("#test-notify").onclick = async e => { try { await api("POST", "/api/notify/test"); e.target.textContent = "Sent ✓"; } catch (x) { alert(x.message); } setTimeout(() => e.target.textContent = "Send test", 1500); };
$("#save-softnames").onclick = e => saveCfg({ soft_names: $$("#softnames input").map(x => x.value) }, e.target);
$("#save-global").onclick = e => {
  const offs = [null, null, null, null]; $$("#offsets input").forEach(el => offs[+el.dataset.j] = +el.value);
  PENDING.global = { temp_offsets: offs, flow_pulses: +$("#flow-pulses").value };
  prunePending(); savePending();
  e.target.textContent = PENDING.global ? "Queued ✓" : "No change"; setTimeout(() => e.target.textContent = "Queue changes", 1500);
};
$("#refresh-settings").onclick = async () => { try { await api("POST", "/api/settings/refresh"); loadSettingsPage(); } catch (x) { alert(x.message); } };

// ------------------------------------------------------------------ log page
async function loadLogPage() {
  const L = await api("GET", "/api/log?limit=200");
  $("#log-writes-24h").textContent = L.writes_24h;
  $("#log-writes").innerHTML = `<tr><th>Time</th><th>Reason</th><th>Changed</th><th>Bytes</th><th>Backup before</th></tr>` +
    (L.writes.map(w => `<tr class="${w.ok ? "" : "bad"}"><td>${new Date(w.time * 1000).toLocaleString()}</td><td>${esc(w.reason)}</td>
      <td>${esc(w.areas.join(", "))}${w.ok ? "" : ` <span class="tag">failed: ${esc(w.error || "")}</span>`}</td><td>${w.changed}</td>
      <td>${w.backup ? `<a href="/api/backups/${encodeURIComponent(w.backup)}">download</a>` : "–"}</td></tr>`).join("")
      || `<tr><td colspan="5" class="hint">No device writes yet.</td></tr>`);
  $("#log-events").innerHTML = L.events.map(e =>
    `<div class="${e.level}">${new Date(e.time * 1000).toLocaleString()} · ${esc(e.level)} · ${esc(e.msg)}</div>`).join("") || "<div>No events.</div>";
}

// ------------------------------------------------------------------ profiles & backups
async function loadProfilesPage() {
  const profs = await api("GET", "/api/profiles");
  $("#profiles").innerHTML = Object.entries(profs).map(([name, p]) => `<tr><td><b>${esc(name)}</b></td>
    <td class="hint">${p.modes.map((m, i) => p.software_fans.includes(i + 1) ? "software" : m).join(" · ")}</td>
    <td><button data-apply="${esc(name)}">Load</button> <button class="danger" data-del="${esc(name)}">Delete</button></td></tr>`).join("") || `<tr><td class="hint">No profiles yet.</td></tr>`;
  $$("[data-apply]").forEach(b => b.onclick = async () => {
    try {
      const prof = await api("GET", `/api/profiles/${encodeURIComponent(b.dataset.apply)}`);
      prof.fans.forEach((f, i) => {
        const sw = prof.software[i];
        if (sw.enabled) { const p = clone(f); delete p.mode; PENDING.fans[i] = p; PENDING.software[i] = clone(sw); }
        else { PENDING.fans[i] = clone(f); delete PENDING.software[i]; }
      });
      prunePending(); savePending(); render();
      b.textContent = pendingCount() ? "Loaded — review & send" : "Already active";
    } catch (e) { alert(e.message); }
  });
  $$("[data-del]").forEach(b => b.onclick = async () => { if (!confirm(`Delete profile "${b.dataset.del}"?`)) return; await api("DELETE", `/api/profiles/${encodeURIComponent(b.dataset.del)}`); loadProfilesPage(); });
  const backups = await api("GET", "/api/backups");
  $("#backups").innerHTML = backups.slice(0, 30).map(b => `<tr><td>${esc(b.name)}</td><td><a class="button" href="/api/backups/${encodeURIComponent(b.name)}">Download</a></td></tr>`).join("") || `<tr><td class="hint">No backups yet (one is made before the first write).</td></tr>`;
}
$("#prof-save").onclick = async () => {
  const n = $("#prof-name").value.trim(); if (!n) return;
  try { await api("POST", `/api/profiles/${encodeURIComponent(n)}`); $("#prof-name").value = ""; loadProfilesPage(); } catch (e) { alert(e.message); }
};
$("#restore-file").onchange = async e => {
  const f = e.target.files[0]; if (!f) return;
  if (!confirm(`Restore device settings from ${f.name}? Software curves will be switched off.`)) return;
  const fd = new FormData(); fd.append("file", f);
  const r = await fetch("/api/restore", { method: "POST", body: fd });
  alert(r.ok ? "Restored ✓" : "Restore failed: " + ((await r.json()).detail || r.statusText));
  e.target.value = ""; loadProfilesPage();
};

applyScale();
poll();

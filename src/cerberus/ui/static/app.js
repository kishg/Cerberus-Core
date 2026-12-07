// Cerberus UI. No framework, no build step. Every value from the server is
// inserted with textContent (event summaries are data, not markup).
"use strict";

const SVGNS = "http://www.w3.org/2000/svg";
const NOW_POLL_MS = 5000;
const HISTORY_POLL_MS = 60000;
const state = { view: null, range: "24h", tz: undefined, unit: "F", nowTimer: null, histTimer: null, lastHistory: null, noteDrafts: {} };

// ---------------------------------------------------------------- helpers

function el(tag, attrs = {}, text) {
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, v);
  if (text !== undefined) n.textContent = text;
  return n;
}
function svg(tag, attrs = {}) {
  const n = document.createElementNS(SVGNS, tag);
  for (const [k, v] of Object.entries(attrs)) {
    // CSS variables go in style, not presentation attributes: var() in an
    // SVG attribute is not portable (Safari), and in style it also follows
    // a theme change live.
    if ((k === "fill" || k === "stroke") && String(v).startsWith("var(")) n.style.setProperty(k, v);
    else n.setAttribute(k, v);
  }
  return n;
}
function fmtNum(v, d = 0) {
  return v === null || v === undefined ? "–" : Number(v).toLocaleString(undefined, { minimumFractionDigits: d, maximumFractionDigits: d });
}
// Equipment temperatures arrive in °C and air in °F; both show in the owner's
// unit (Settings > Display), which every view's JSON carries as temp_unit.
function fmtTempC(c) {
  if (c === null || c === undefined) return "–";
  return state.unit === "C" ? `${fmtNum(c, 0)}°C` : `${fmtNum(c * 9 / 5 + 32, 0)}°F`;
}
function fmtTempF(f) {
  if (f === null || f === undefined) return "–";
  return state.unit === "F" ? `${fmtNum(f, 0)}°F` : `${fmtNum((f - 32) * 5 / 9, 0)}°C`;
}
function airPts(pts) {
  return state.unit === "F" ? pts : (pts || []).map(([t, f]) => [t, f === null ? null : (f - 32) * 5 / 9]);
}
function fmtTime(ts, opts) {
  const o = Object.assign({ timeZone: state.tz }, opts);
  try { return new Intl.DateTimeFormat(undefined, o).format(new Date(ts * 1000)); }
  catch (_) { delete o.timeZone; return new Intl.DateTimeFormat(undefined, o).format(new Date(ts * 1000)); }
}
const hhmm = (ts) => fmtTime(ts, { hour: "numeric", minute: "2-digit" });
const dayTime = (ts) => fmtTime(ts, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
const dayOnly = (ts) => fmtTime(ts, { month: "short", day: "numeric" });

function ago(ts, now) {
  const s = Math.max(0, now - ts);
  if (s < 90) return `${s} s ago`;
  if (s < 5400) return `${Math.round(s / 60)} min ago`;
  if (s < 172800) return `${Math.round(s / 3600)} h ago`;
  return `${Math.round(s / 86400)} days ago`;
}

// Status icons: shape carries the meaning, so color is never alone.
function statusIcon(kind) {
  const s = svg("svg", { width: 14, height: 14, viewBox: "0 0 14 14", "aria-hidden": "true" });
  if (kind === "good") {
    s.append(svg("circle", { cx: 7, cy: 7, r: 6.5, fill: "var(--good)" }),
             svg("path", { d: "M4 7.2l2 2 4-4.2", fill: "none", stroke: "#fff", "stroke-width": 1.6, "stroke-linecap": "round", "stroke-linejoin": "round" }));
  } else if (kind === "warning") {
    s.append(svg("path", { d: "M7 1l6.2 11.5H.8z", fill: "var(--warning)" }),
             svg("path", { d: "M7 5v3.6M7 10.4v.1", stroke: "#0b0b0b", "stroke-width": 1.6, "stroke-linecap": "round" }));
  } else if (kind === "critical") {
    s.append(svg("circle", { cx: 7, cy: 7, r: 6.5, fill: "var(--critical)" }),
             svg("path", { d: "M4.6 4.6l4.8 4.8M9.4 4.6l-4.8 4.8", stroke: "#fff", "stroke-width": 1.6, "stroke-linecap": "round" }));
  } else if (kind === "info") {
    s.append(svg("circle", { cx: 7, cy: 7, r: 6.5, fill: "var(--text-2)" }),
             svg("path", { d: "M7 6.2v3.8M7 4v.1", stroke: "var(--surface)", "stroke-width": 1.6, "stroke-linecap": "round" }));
  } else {
    s.append(svg("circle", { cx: 7, cy: 7, r: 4, fill: "var(--muted)" }));
  }
  return s;
}
function statusLine(node, kind, text) {
  node.replaceChildren(statusIcon(kind), el("span", {}, text));
}

// The API's base, from <meta name="cerberus-api">: same-origin "/api/v1" by
// default, another origin when wrapped as a native app or behind the relay.
const API = (document.querySelector('meta[name="cerberus-api"]')?.content || "/api/v1").replace(/\/$/, "");
const TOKEN_KEY = "cerberus.token";
// localStorage, not sessionStorage: a phone stays signed in across closed
// tabs and home-screen relaunches (the session itself lasts 30 days from
// last use, server side; signing out or a new PIN ends it).
function token() { try { return localStorage.getItem(TOKEN_KEY); } catch (_) { return null; } }
function setToken(t) {
  try { if (t) localStorage.setItem(TOKEN_KEY, t); else localStorage.removeItem(TOKEN_KEY); } catch (_) {}
  if (typeof renderSigninButton === "function") renderSigninButton();
}

// ---------------------------------------------------------------- sign in, from anywhere
// One PIN box for the whole UI: the top bar's Sign in and every "Sign in to ..." hint beside an
// action open it, and the screen you're on refreshes in place with its buttons. Setting the first
// PIN stays on Settings (it can only be done on the box itself).
let pinIsSet = true;
function renderSigninButton() {
  const b = document.getElementById("signin-btn");
  if (!b) return;
  const signed = !!token();
  b.textContent = signed ? "Sign out" : "Sign in";
  b.setAttribute("aria-label", signed ? "Signed in. Sign out" : "Sign in to make changes");
}
function refreshView() {
  setView(state.view);
  pollNow();
}
function openSignin(why) {
  if (!pinIsSet) { location.hash = "#settings"; return; }
  const d = document.getElementById("signin-dialog");
  document.getElementById("signin-why").textContent = why ? `Enter the settings PIN ${why}.` : "Enter the settings PIN to make changes.";
  document.getElementById("signin-msg").textContent = "";
  document.getElementById("signin-msg").className = "msg";
  const pin = document.getElementById("signin-pin");
  pin.value = "";
  if (typeof d.showModal === "function") d.showModal(); else d.setAttribute("open", "");
  pin.focus();
}
function closeSignin() {
  const d = document.getElementById("signin-dialog");
  if (typeof d.close === "function") d.close(); else d.removeAttribute("open");
}
// "Sign in to add a note": a link-styled button that opens the PIN box, then the rest as text.
function signinHint(action, cls = "signin-hint") {
  const p = el(cls.includes("inline") ? "span" : "p", { class: cls });
  const b = el("button", { type: "button", class: "link-btn signin-link" }, "Sign in");
  b.addEventListener("click", () => openSignin(action));
  p.append(b, document.createTextNode(` ${action}.`));
  return p;
}

async function getJSON(path) {
  const t = token();
  const r = await fetch(API + path, { cache: "no-store", headers: t ? { Authorization: `Bearer ${t}` } : {} });
  if (!r.ok) throw new Error(`${path}: HTTP ${r.status}`);
  return r.json();
}
async function postJSON(path, body) {
  const t = token();
  const r = await fetch(API + path, {
    method: "POST", cache: "no-store", body: JSON.stringify(body),
    headers: Object.assign({ "Content-Type": "application/json" }, t ? { Authorization: `Bearer ${t}` } : {}),
  });
  let data = {};
  try { data = await r.json(); } catch (_) {}
  if (!r.ok) { const e = new Error(data.error || `HTTP ${r.status}`); e.code = data.code; throw e; }
  return data;
}

// ---------------------------------------------------------------- Now

// Idle shut-off (cerberus.inverter_idle): what it's doing, and the button that
// turns the inverter back on from charger-only. VE.Bus Mode 1 = charger only.
const inverterReq = { at: 0, error: null };

function renderInverter(ac, idle, d) {
  const card = document.getElementById("inverter");
  const chargerOnly = ac && ac.mode === 1;
  card.hidden = !(chargerOnly || (idle && (idle.enabled || idle.off_by_idle)));
  if (card.hidden) return;
  const line = document.getElementById("inverter-status"), action = document.getElementById("inverter-action");
  action.replaceChildren();
  if (chargerOnly) {
    const why = idle && idle.off_by_idle
      ? `Charger-only since ${hhmm(idle.off_ts)}: AC was idle${idle.morning_on ? ` · back on at ${idle.morning_on}` : ""}`
      : "Charger-only (set by hand or another app)";
    statusLine(line, "info", why);
    const waiting = Date.now() - inverterReq.at < 90000;
    if (inverterReq.error) action.append(el("p", { class: "detail" }, inverterReq.error));
    if (!token()) {
      action.append(signinHint("to turn the inverter on from here", "detail"));
    } else {
      const btn = el("button", { type: "button", class: "btn" }, waiting ? "Turning on…" : "Turn inverter on");
      btn.disabled = waiting;
      btn.addEventListener("click", async () => {
        inverterReq.error = null;
        try { await postJSON("/inverter/on", {}); inverterReq.at = Date.now(); }
        catch (err) { inverterReq.error = `Couldn't ask for it: ${err.message}`; }
        renderInverter(ac, idle, d);
      });
      action.append(btn);
    }
    return;
  }
  inverterReq.at = 0;
  if (!idle || !idle.enabled) return statusLine(line, "good", ac && ac.mode === 3 ? "On" : "–");
  const rule = `under ${fmtNum(idle.threshold_w, 0)} W for ${fmtNum(idle.minutes, 0)} min`;
  if (idle.pending) statusLine(line, "info", "Switching…");
  else if (ac && ac.shore_connected) statusLine(line, "good", "On · shore power, idle shut-off waits");
  else if (idle.quiet) statusLine(line, "good", `On · quiet hours, idle shut-off paused`);
  else if (idle.hold_until) statusLine(line, "good", `On · idle shut-off resumes at ${hhmm(idle.hold_until)}`);
  else if (idle.idle_s !== null) statusLine(line, "warning",
    `On · idle ${Math.floor(idle.idle_s / 60)} of ${fmtNum(idle.minutes, 0)} min, then charger-only`);
  else statusLine(line, "good", `On · charger-only when AC is ${rule}`);
}

// A tile with a chart behind it links to that chart on History (CHARTS ids).
function tile(label, value, detail, chart) {
  const t = chart ? el("a", { class: "card tile linked", href: "#history", "aria-label": `${label}: ${value}, show history` })
    : el("div", { class: "card tile" });
  t.append(el("div", { class: "label" }, label), el("div", { class: "value" }, value));
  if (detail) t.append(el("div", { class: "detail" }, detail));
  if (chart) t.addEventListener("click", () => { state.focusChart = chart; });
  return t;
}

// Why the DC loads figure is blank (api.dc_loads).
const DC_LOADS_WHY = { engine: "Engine running: alternator charging isn't measured",
  inverter: "Waiting for the inverter's current", unmeasured: "Something charging the batteries isn't measured" };

// The GX link when it's down (cerberus.gxlink, #66), in words: since when, whether Victron's cloud is
// filling in, and why when the box can tell. Null while the link is up, or from a collector before #66.
const GX_HINT = {
  no_answer: "Nothing answers at the Cerbo's address: it's off, or not on this network. Check its power, and its Wi-Fi or cable.",
  refused: "Something answers at the Cerbo's address but refuses MQTT. Check the Cerbo's Settings > Services > MQTT, or that the address is still the Cerbo's.",
  silent: "The box is connected to the Cerbo, but the Cerbo sends nothing. Restarting the Cerbo usually clears it.",
};
function gxMessage(d) {
  const snap = d.snapshot || {}, gx = snap.gx;
  if (!gx || gx.lan !== "down") return null;
  const when = (ts) => fmtTime(ts, { year: "numeric", month: "numeric", day: "numeric" }) === fmtTime(d.now, { year: "numeric", month: "numeric", day: "numeric" }) ? hhmm(ts) : dayTime(ts);
  const since = gx.lan_last ? `since ${when(gx.lan_last)}` : "since the box started";
  const times = [snap.bank?.ts, snap.solar?.ts, snap.ac?.ts].filter(Boolean);
  const last = times.length ? `last reading ${when(Math.max(...times))}` : "no readings yet";
  let short, full;
  if (gx.fallback === "delivering") {
    short = "Via Victron's cloud · live";
    full = `Cerbo not reachable on this network ${since} · using Victron's cloud · live`;
  } else if (gx.fallback === "waiting" || gx.fallback === "connecting") {
    short = `Cerbo offline ${since}`;
    full = `Cerbo not reachable on this network ${since} · trying Victron's cloud · ${last}`;
  } else if (gx.fallback === "no_data") {
    short = `Cerbo offline ${since}`;
    full = `Cerbo offline ${since} · Victron's cloud has nothing from it either · ${last}`;
  } else {
    short = `Cerbo offline ${since}`;
    full = `Cerbo offline ${since} · ${gx.fallback === "no_token" ? "cloud fallback has no VRM token" : "cloud fallback off"} · ${last}`;
  }
  // Through the cloud it's plainly on: then the only question is this network.
  const hint = gx.fallback === "delivering" && gx.cause === "no_answer"
    ? "The Cerbo is online but not on this network. Check its Wi-Fi or cable to the box's network." : GX_HINT[gx.cause] || null;
  return { short, full, hint };
}

function renderGx(m) {
  const box = document.getElementById("gx");
  if (!box) return;
  box.hidden = !m;
  if (m) box.replaceChildren(el("div", {}, m.full), ...(m.hint ? [el("div", { class: "hint" }, m.hint)] : []));
}

function renderNow(d) {
  state.tz = d.tz || undefined;
  state.unit = d.temp_unit || state.unit;
  const snap = d.snapshot || {};
  const bank = snap.bank, solar = snap.solar, ac = snap.ac;
  const status = document.getElementById("status");
  const gx = d.collector_up ? gxMessage(d) : null;
  renderGx(gx);
  if (!d.collector_up) statusLine(status, "critical", snap.ts ? `Collector stopped, last seen ${ago(snap.ts, d.now)}` : "Collector not running");
  else if (gx) statusLine(status, "warning", gx.short);
  else if (!d.cerbo_online) statusLine(status, "warning", "Cerbo offline");
  else if (!d.live) statusLine(status, "warning", bank ? `Battery data ${ago(bank.ts, d.now)}` : "No battery data yet");
  else statusLine(status, "good", `Live · ${hhmm(d.now)}`);

  document.getElementById("soc").textContent = bank ? `${fmtNum(bank.soc, 0)}%` : "–";
  const tr = d.soc_trust;
  statusLine(document.getElementById("trust"), tr.trusted ? "good" : "warning", tr.note);

  const tiles = document.getElementById("tiles");
  tiles.replaceChildren();
  if (bank) {
    const i = bank.current;
    const dir = i === null ? "" : i > 0.5 ? "Charging" : i < -0.5 ? "Discharging" : "Idle";
    tiles.append(tile("Net current", `${i > 0 ? "+" : ""}${fmtNum(i, 1)} A`, `${dir} · ${fmtNum(bank.power, 0)} W`, "net-current"));
    tiles.append(tile("Bank voltage", `${fmtNum(bank.voltage, 2)} V`, bank.source === "monitor" ? "Battery monitor" : `${bank.packs.length} packs`, "bank-voltage"));
    const tte = d.time_to_empty_h;
    tiles.append(tile("Time to empty", tte === null ? "–" : `${fmtNum(tte, tte < 10 ? 1 : 0)} h`,
      tte !== null ? "At the current draw" : dir === "Charging" ? "Charging" : dir === "Idle" ? "Not discharging" : "Capacity unknown", "bank-charge"));
  }
  if (solar) tiles.append(tile("Solar", `${fmtNum(solar.pv_w, 0)} W`, `${solar.state || "–"} · today ${fmtNum(solar.yield_today_kwh * 1000, 0)} Wh`, "solar-power"));
  if (ac) tiles.append(tile("AC load", `${fmtNum(ac.consumption_w, 0)} W`,
    `${ac.shore_connected ? "Shore power" : "Inverter"}${ac.inverter_state ? " · " + ac.inverter_state : ""}`, "ac-load"));
  renderInverter(ac, snap.inverter_idle, d);
  const dl = d.dc_loads;
  if (dl) tiles.append(tile("DC loads", dl.a === null ? "–" : `${fmtNum(dl.w, 0)} W`,
    dl.a === null ? DC_LOADS_WHY[dl.reason] : `${fmtNum(dl.a, 1)} A · worked out`, "dc-loads"));
  if (d.cabin) tiles.append(tile("Cabin", fmtTempF(d.cabin.air_temp_f), `${fmtNum(d.cabin.humidity_pct, 0)}% humidity · ${ago(d.cabin.ts, d.now)}`, "temperature"));
  if (d.outside) tiles.append(tile("Outside", fmtTempF(d.outside.air_temp_f), `${fmtNum(d.outside.humidity_pct, 0)}% humidity · forecast`, "temperature"));

  const tbody = document.querySelector("#packs tbody");
  tbody.replaceChildren();
  for (const p of (bank ? bank.packs : [])) {
    const tr = el("tr");
    tr.append(el("td", {}, bank.source === "monitor" ? "Bank" : `Pack ${p.id}`),
      el("td", {}, `${fmtNum(p.soc, 0)}%`), el("td", {}, `${fmtNum(p.voltage, 2)} V`),
      el("td", {}, `${fmtNum(p.current, 1)} A`), el("td", {}, fmtTempC(p.temperature_c)));
    tbody.append(tr);
  }

  const list = document.getElementById("open-findings");
  list.replaceChildren();
  if (!d.findings.length) {
    const li = el("li");
    li.append(statusIcon("good"), el("div", { class: "what" }, "Nothing needs attention."));
    list.append(li);
  }
  if (d.known_count) {
    const li = el("li"), what = el("div", { class: "what" });
    what.append(el("a", { href: "#findings" }, `${d.known_count} marked known`));
    li.append(statusIcon("info"), what);
    list.append(li);
  }
  if (d.needs_note_count) {
    const li = el("li"), what = el("div", { class: "what" });
    what.append(el("a", { href: "#findings" }, `${d.needs_note_count} cleared: add what fixed ${d.needs_note_count === 1 ? "it" : "them"}`));
    li.append(statusIcon("info"), what);
    list.append(li);
  }
  for (const f of d.findings) {
    const li = el("li"), what = el("div", { class: "what" }), a = el("a", { href: `#findings` }, numTitle(f));
    what.append(a);
    li.append(statusIcon(SEV[f.severity].icon), what,
      el("div", { class: "when" }, f.first_seen ? `since ${dayOnly(f.first_seen)}` : ""));
    list.append(li);
  }
}

// ---------------------------------------------------------------- Chassis

const CHECK_LABEL = { coolant_low: "Coolant level", brake_fluid_low: "Brake fluid",
  washer_low: "Washer fluid", engine_light: "Engine light" };
// Lock status code (Mercedes doorlockstatusvehicle).
const LOCK_LABEL = { 0: "Unlocked", 1: "Locked inside", 2: "Locked", 3: "Partly unlocked" };

function renderChassis(d) {
  state.tz = d.tz || undefined;
  state.unit = d.temp_unit || state.unit;
  const v = d.vehicle || {}, tiles = document.getElementById("chassis-tiles");
  tiles.replaceChildren();
  const eng = v.engine;
  const asOf = (x) => (eng && eng.state !== "off" ? "Live" : `As of ${ago(x.ts, d.now)}`);
  if (eng) {
    const label = { off: "Off", idling: "Idling", driving: "Driving" }[eng.state] || "–";
    tiles.append(tile("Engine", label, eng.state === "off" ? `Last ran ${ago(eng.ts, d.now)}`
      : eng.state === "driving" ? `${fmtNum(eng.speed_mph, 0)} mph · ${fmtNum(eng.rpm, 0)} rpm` : `${fmtNum(eng.rpm, 0)} rpm`));
  }
  if (v.chassis || d.starter_battery) {
    const sb = d.starter_battery;
    tiles.append(tile("Chassis battery", v.chassis ? `${fmtNum(v.chassis.voltage, 2)} V` : "–",
      [v.chassis ? (v.chassis.linked ? "Joined to the house bank" : "Separate from the house bank") : null,
       sb ? `Van's check: ${sb.label}` : null].filter(Boolean).join(" · ")));
  }
  if (v.fuel) tiles.append(tile("Fuel", `${fmtNum(v.fuel.pct, 0)}%`,
    asOf(v.fuel) + (v.fuel.range_mi != null ? ` · ${fmtNum(v.fuel.range_mi, 0)} mi range` : "")));
  if (v.def) tiles.append(tile("DEF (AdBlue)", `${fmtNum(v.def.pct, 0)}%`, asOf(v.def)));
  if (v.odometer) tiles.append(tile("Odometer", `${fmtNum(v.odometer.mi, 0)} mi`, asOf(v.odometer)));
  if (d.service_due) {
    const mi = d.service_due.value;
    tiles.append(tile("Next service", mi > 0 ? `${fmtNum(mi, 0)} mi` : "Due now", `As of ${ago(d.service_due.ts, d.now)}`));
  }
  if (d.lock_state) tiles.append(tile("Doors", LOCK_LABEL[d.lock_state.value] || "–", `As of ${ago(d.lock_state.ts, d.now)}`));

  const checks = document.getElementById("chassis-checks");
  checks.replaceChildren();
  for (const f of d.findings) {
    const li = el("li"), what = el("div", { class: "what" });
    what.append(el("a", { href: "#findings" }, f.title));
    li.append(statusIcon(f.status === "resolved" ? "good" : SEV[f.severity].icon), what,
      el("div", { class: "when" }, f.first_seen ? `since ${dayOnly(f.first_seen)}` : ""));
    checks.append(li);
  }
  for (const [k, w] of Object.entries(d.warnings || {})) {
    const li = el("li");
    li.append(statusIcon(w.on ? "warning" : "good"),
      el("div", { class: "what" }, `${CHECK_LABEL[k] || k}: ${w.on ? "warning" : "OK"}`),
      el("div", { class: "when" }, ago(w.ts, d.now)));
    checks.append(li);
  }
  document.getElementById("chassis-checks-card").hidden = !checks.children.length;

  const ty = d.tyres, tyreBox = document.getElementById("chassis-tyres");
  tyreBox.replaceChildren();
  document.getElementById("chassis-tyres-card").hidden = !ty;
  if (ty) {
    tyreBox.append(tyreDiagram(ty));
    const newest = Math.max(...["fl", "fr", "rl", "rr"].map((p) => (ty[p] ? ty[p].ts : 0)));
    document.getElementById("chassis-tyres-sub").textContent =
      `${ty.warning ? "Tyre-pressure warning on. " : ""}Last reported ${ago(newest, d.now)} (the van sends pressures after driving).`;
  }

  const db = document.querySelector("#chassis-drives tbody");
  db.replaceChildren();
  for (const r of d.drives) {
    const tr = el("tr");
    tr.append(el("td", {}, `${dayOnly(r.start_ts)} ${hhmm(r.start_ts)}`),
      el("td", {}, `${fmtNum((r.end_ts - r.start_ts) / 60, 0)} min`),
      el("td", {}, r.miles == null ? "–" : fmtNum(r.miles, 0)),
      el("td", {}, r.alt_ah == null ? "–" : `${fmtNum(r.alt_ah, 0)} Ah`),
      el("td", {}, r.peak_bank_v == null ? "–" : `${fmtNum(r.peak_bank_v, 2)} V`),
      el("td", {}, fmtTempC(r.coolant_max_c)));
    db.append(tr);
  }
  renderRecalls(d.recalls, d.now);
  document.getElementById("chassis-empty").hidden = !!(tiles.children.length || d.drives.length || ty || d.recalls);
  renderServiceLog(d);
}

// NHTSA safety recalls for the VIN's make, model and year (cerberus.recalls). NHTSA's API can't say
// whether one is still open on this VIN, so the card shows the VIN to copy into NHTSA's search.
const RECALL_NEW_S = 30 * 86400;
function renderRecalls(r, now) {
  const card = document.getElementById("recalls-card");
  card.hidden = !r;
  if (!r) return;
  const list = document.getElementById("recalls-list"), sub = document.getElementById("recalls-sub");
  list.replaceChildren();
  document.getElementById("recalls-vin-link").href = r.vin_page;
  document.getElementById("recalls-vin").textContent = r.vin;
  document.getElementById("recalls-vin-copy").onclick = async (e) => {
    e.target.textContent = (await copyText(r.vin)) ? "Copied" : "Select it to copy";
  };
  const v = r.vehicle, what = v ? `${v.year} ${v.make} ${v.model}${v.series ? ` ${v.series}` : ""}` : `VIN ${r.vin}`;
  const signedIn = !!token(), msg = document.getElementById("recalls-msg");
  const mark = async (campaigns, checked) => {
    msg.hidden = true;
    try { await postJSON("/recalls/checked", { campaigns, checked }); loadChassis(); }
    catch (err) { msg.textContent = err.message; msg.hidden = false; }
  };
  const unchecked = r.recalls.filter((x) => !x.marked_ts).map((x) => x.campaign);
  const all = document.getElementById("recalls-all");
  all.hidden = !(signedIn && unchecked.length);
  all.onclick = () => mark(unchecked, true);
  const parts = [];
  if (!r.checked_ts) parts.push(`Not checked yet for ${what}. Cerberus asks NHTSA once it's online.`);
  else if (r.ok_ts) parts.push(`${r.recalls.length ? `${r.recalls.length} recall${r.recalls.length === 1 ? "" : "s"}` : "No recalls"} listed for the ${what}, from NHTSA ${ago(r.ok_ts, now)}.`);
  if (r.error) parts.push(r.error);
  if (r.recalls.length && !unchecked.length) parts.push("You've checked them all for this van.");
  else if (r.recalls.length) parts.push(`NHTSA lists them for the model; a dealer may already have done some on this van.${
    unchecked.length < r.recalls.length ? ` ${unchecked.length} not checked yet.` : ""}`);
  sub.textContent = parts.join(" ");
  const hint = document.getElementById("recalls-signin");
  hint.replaceChildren();
  if (!signedIn && r.recalls.length) hint.append(signinHint("to mark recalls checked after looking the VIN up"));
  for (const x of r.recalls) {
    const urgent = !x.marked_ts && (x.park_it || x.park_outside);
    const li = el("li", { class: "recall" }), body = el("div", { class: "what" });
    const head = el("div", {}, x.component || "Recall");
    if (!x.marked_ts && x.first_seen && now - x.first_seen < RECALL_NEW_S) head.append(el("span", { class: "tag" }, "New"));
    if (x.park_it) head.append(el("span", { class: "tag" }, "Don't drive"));
    else if (x.park_outside) head.append(el("span", { class: "tag" }, "Park outside"));
    const det = el("details", {});
    det.append(el("summary", {}, `Campaign ${x.campaign}${x.over_the_air ? " · fixed over the air" : ""}`));
    for (const [label, text] of [["", x.summary], ["Risk: ", x.consequence], ["Fix: ", x.remedy]]) {
      if (text) det.append(el("p", {}, label + text));
    }
    body.append(head, det);
    const when = el("div", { class: "when" }, x.date ? dayOnlyDate(x.date) : "");
    if (x.marked_ts) when.append(el("div", {}, `Checked ${dayOnly(x.marked_ts)}`));
    if (signedIn) {
      const b = el("button", { type: "button", class: "link-btn" }, x.marked_ts ? "Undo" : "Mark checked");
      b.addEventListener("click", () => mark([x.campaign], !x.marked_ts));
      const row = el("div", {}); row.append(b); when.append(row);
    }
    li.append(statusIcon(x.marked_ts ? "good" : urgent ? "critical" : "warning"), body, when);
    list.append(li);
  }
}
// "2022-10-21" as "Oct 21, 2022", without shifting the day by the time zone.
function dayOnlyDate(iso) {
  const [y, m, d] = iso.split("-").map(Number);
  return new Intl.DateTimeFormat(undefined, { month: "short", day: "numeric", year: "numeric", timeZone: "UTC" })
    .format(new Date(Date.UTC(y, m - 1, d)));
}

// ---------------------------------------------------------------- Service log
// The owner's service items and the chassis's own events (cerberus.service_log).
// The list is rebuilt on every poll; the form is not, so typing survives it.

const SVC_SHOWN = 10;
const SVC_ICON = { service: "good", dtc_set: "warning", dtc_pending: "info", dtc_cleared: "good",
  mil_on: "warning", mil_off: "good", service_reset: "info" };
const svc = { all: false, form: null, last: null };

function localDay(ts) {
  const o = { year: "numeric", month: "2-digit", day: "2-digit", timeZone: state.tz };
  const d = ts ? new Date(ts * 1000) : new Date();
  try { return new Intl.DateTimeFormat("en-CA", o).format(d); }
  catch (_) { delete o.timeZone; return new Intl.DateTimeFormat("en-CA", o).format(d); }
}
const dayYear = (ts) => fmtTime(ts, { month: "short", day: "numeric", year: "numeric" });

function renderServiceLog(d) {
  svc.last = d;
  const log = d.service_log || { items: [], categories: {} };
  const signed = !!token();
  const add = document.getElementById("svc-add");
  add.hidden = !signed || !!svc.form;
  add.onclick = () => openServiceForm(d, null);
  const sub = document.getElementById("svc-sub");
  sub.replaceChildren();
  if (!signed) {
    sub.append(signinHint("to add service items: oil, tyres, brakes, repairs", "signin-hint inline"));
  } else if (!log.items.length) {
    sub.textContent = "Nothing yet. Add the work done on the van; trouble codes, the engine light and service resets appear here by themselves.";
  }
  sub.hidden = !sub.childNodes.length;

  const ul = document.getElementById("svc-list");
  ul.replaceChildren();
  const shown = svc.all ? log.items : log.items.slice(0, SVC_SHOWN);
  for (const it of shown) ul.append(serviceItem(it, log, signed, d));
  const more = document.getElementById("svc-more");
  more.hidden = log.items.length <= SVC_SHOWN;
  more.textContent = svc.all ? "Show fewer" : `Show all ${log.items.length}`;
  more.onclick = () => { svc.all = !svc.all; renderServiceLog(d); };
}

function serviceItem(it, log, signed, d) {
  const li = el("li"), what = el("div", { class: "what" });
  what.append(el("div", { class: "svc-title" }, it.title));
  const body = it.kind === "service" ? it.text
    : it.kind === "dtc_cleared" ? "Cleared by a scan tool or the dealer, or by the engine after clean drives. Cerberus never clears codes."
    : it.detail;
  if (body) what.append(el("div", { class: "svc-text" }, body));
  const meta = [it.odometer_mi != null ? `${fmtNum(it.odometer_mi, 0)} mi` : null,
    it.shop || null, it.cost != null ? fmtNum(it.cost, 2) : null].filter(Boolean);
  if (meta.length) what.append(el("div", { class: "svc-meta" }, meta.join(" · ")));
  if (signed && it.kind === "service") {
    const edit = el("button", { type: "button", class: "link-btn" }, "Edit");
    edit.addEventListener("click", () => openServiceForm(d, it));
    const del = el("button", { type: "button", class: "link-btn" }, "Delete");
    del.addEventListener("click", async () => {
      del.disabled = true;
      try { await postJSON("/service/delete", { id: it.id }); loadChassis(); }
      catch (err) { del.disabled = false; del.textContent = err.message; }
    });
    what.append(el("div"), edit, del);
  }
  // A reset with no item logged near it: offer to say what the service was.
  if (signed && it.kind === "service_reset" && !log.items.some((o) => o.kind === "service"
      && Math.abs(o.ts - it.ts) < 7 * 86400)) {
    const b = el("button", { type: "button", class: "link-btn" }, "Log what was done");
    b.addEventListener("click", () => openServiceForm(d, null,
      { date: localDay(it.ts), odometer_mi: it.odometer_mi }));
    what.append(el("div"), b);
  }
  li.append(statusIcon(SVC_ICON[it.kind] || "info"), what,
    el("div", { class: "when" }, dayYear(it.ts)));
  return li;
}

function openServiceForm(d, entry, preset) {
  const box = document.getElementById("svc-form");
  const cats = (d.service_log || {}).categories || {};
  const v = entry || Object.assign({ date: localDay(), category: "oil", text: "", shop: "", cost: null,
    odometer_mi: d.vehicle && d.vehicle.odometer ? d.vehicle.odometer.mi : null }, preset || {});
  const field = (label, input) => { const l = el("label", { class: "svc-field" }); l.append(el("span", {}, label), input); return l; };
  const date = el("input", { type: "date", max: localDay(), required: "" }); date.value = v.date;
  const cat = el("select");
  for (const [k, name] of Object.entries(cats)) cat.append(el("option", { value: k }, name));
  cat.value = v.category;
  const odo = el("input", { type: "number", inputmode: "numeric", min: "0", step: "1" });
  odo.value = v.odometer_mi != null ? Math.round(v.odometer_mi) : "";
  const text = el("textarea", { rows: "2", maxlength: "1000", class: "note-text",
    placeholder: "e.g. Oil and filter, 5W-30; rotated tyres" });
  text.value = v.text;
  const shop = el("input", { type: "text", maxlength: "120", placeholder: "Optional" }); shop.value = v.shop || "";
  const cost = el("input", { type: "number", inputmode: "decimal", min: "0", step: "0.01", placeholder: "Optional" });
  cost.value = v.cost != null ? v.cost : "";
  const save = el("button", { type: "button", class: "btn" }, entry ? "Save changes" : "Save");
  const cancel = el("button", { type: "button", class: "btn quiet" }, "Cancel");
  const msg = el("div", { class: "msg", role: "status" });
  const close = () => { svc.form = null; box.hidden = true; box.replaceChildren(); renderServiceLog(svc.last); };
  cancel.addEventListener("click", close);
  save.addEventListener("click", async () => {
    save.disabled = true; msg.className = "msg"; msg.textContent = "";
    const body = { date: date.value, category: cat.value, text: text.value, shop: shop.value,
      odometer_mi: odo.value === "" ? null : Number(odo.value), cost: cost.value === "" ? null : Number(cost.value) };
    try {
      await postJSON(entry ? "/service/update" : "/service", entry ? Object.assign({ id: entry.id }, body) : body);
      close(); loadChassis();
    } catch (err) {
      save.disabled = false; msg.className = "msg err"; msg.textContent = err.message;
      if (/sign in/i.test(err.message)) setToken(null);
    }
  });
  const grid = el("div", { class: "svc-grid" });
  grid.append(field("Day", date), field("Kind", cat), field("Odometer (mi)", odo),
    field("Shop", shop), field("Cost", cost));
  const row = el("div", { class: "note-row" });
  row.append(save, cancel);
  box.replaceChildren(grid, field("What was done", text), row, msg);
  box.hidden = false;
  svc.form = entry ? entry.id : "new";
  document.getElementById("svc-add").hidden = true;
  text.focus();
}

// The van from above, front at the top, each tyre's pressure beside it.
const TYRE_SPOTS = [
  { pos: "fl", name: "Front left", y: 62, side: -1 },
  { pos: "fr", name: "Front right", y: 62, side: 1 },
  { pos: "rl", name: "Rear left", y: 204, side: -1 },
  { pos: "rr", name: "Rear right", y: 204, side: 1 },
];

function tyreDiagram(ty) {
  const psi = (t) => (t ? `${fmtNum(t.value, 0)} psi` : "–");
  const s = svg("svg", {
    class: "tyre-diagram", viewBox: "0 0 300 300", role: "img",
    "aria-label": "Tyre pressures from above: " + TYRE_SPOTS.map(({ pos, name }) =>
      `${name.toLowerCase()} ${psi(ty[pos])}${ty[pos] && ty[pos].low_from != null ? " (low)" : ""}`).join(", "),
  });
  const label = (x, y, anchor, cls, fill, text) => {
    const t = svg("text", { x, y, "text-anchor": anchor, class: cls, fill });
    t.textContent = text;
    return t;
  };
  s.append(label(150, 14, "middle", "tyre-note", "var(--text-2)", "Front"),
    svg("rect", { x: 105, y: 22, width: 90, height: 266, rx: 24, fill: "var(--grid)", stroke: "var(--axis)", "stroke-width": 1.5 }),
    svg("path", { d: "M117 86q33-14 66 0l-6 24q-27-9-54 0z", fill: "var(--axis)" }));
  for (const { pos, name, y, side } of TYRE_SPOTS) {
    const t = ty[pos], low = !!t && t.low_from != null;
    const x = side < 0 ? 85 : 215, anchor = side < 0 ? "end" : "start";
    s.append(svg("rect", { x: side < 0 ? 93 : 195, y, width: 12, height: 44, rx: 3, fill: low ? "var(--warning)" : "var(--text-2)" }),
      label(x, y + 18, anchor, "tyre-psi", "var(--text)", psi(t)),
      label(x, y + 35, anchor, "tyre-note", "var(--text-2)", name));
    if (low) s.append(label(x, y + 51, anchor, "tyre-note", "var(--text)", `Low, was ${fmtNum(t.low_from, 0)}`));
  }
  return s;
}

async function loadChassis() {
  try { renderChassis(await getJSON("/chassis")); } catch (err) { console.error(err); }
}

// ---------------------------------------------------------------- Findings

const SEV = {
  urgent: { icon: "critical", label: "Urgent" },
  attention: { icon: "warning", label: "Needs attention" },
  info: { icon: "info", label: "For information" },
};

function findingCard(f) {
  const resolved = f.status === "resolved", known = !resolved && !!f.known;
  const card = el("section", { class: `card finding${resolved ? " resolved" : ""}${known ? " known" : ""}` });
  const sev = el("div", { class: "sev" });
  sev.append(statusIcon(resolved ? "good" : known ? "info" : SEV[f.severity].icon),
    el("span", {}, resolved ? "Resolved" : known ? `Known · ${SEV[f.severity].label.toLowerCase()}` : SEV[f.severity].label));
  if (f.first_seen) {
    const a = dayOnly(f.first_seen), b = f.last_seen ? dayOnly(f.last_seen) : a;
    sev.append(el("span", { class: "since" }, resolved ? (a === b ? a : `${a} – ${b}`) : `since ${a}`));
  }
  const todo = el("p", { class: "todo" });
  todo.append(el("b", {}, "What to do: "), document.createTextNode(f.action));
  card.append(sev, el("h2", {}, numTitle(f)), el("p", {}, f.explain), todo);
  if (f.state === "fix_noted") {
    const line = el("div", { class: "trust" });
    statusLine(line, "info", "Fix noted: waiting for the data to confirm it");
    card.insertBefore(line, todo);
  }
  const ev = f.evidence;
  if (ev && ev.kind === "series" && ev.points.length) {
    const key = el("div", { class: "legend" });
    const series = el("span"), si = el("i"), lim = el("span"), li = el("i");
    si.style.background = "var(--series-1)";
    series.append(si, document.createTextNode(ev.label));
    key.append(series);
    if (ev.limit !== null && ev.limit !== undefined) {
      li.style.background = "var(--text-2)"; li.style.height = "1px";
      lim.append(li, document.createTextNode(`${ev.limit_label || "Limit"} ${fmtNum(ev.limit, 0)}${ev.unit}`));
      key.append(lim);
    }
    const box = el("div", { class: "chart", tabindex: "0" });
    card.append(key, box);
    // Laid out after insertion, so the chart can measure its width.
    const marks = (f.notes || []).map((n) => n.ts);
    const last = ev.points[ev.points.length - 1][0];
    requestAnimationFrame(() => lineChart(box, [{ name: ev.label, color: "--series-1", pts: ev.points }],
      { t0: ev.points[0][0], now: Math.max(last, ...marks), bucket: 86400,
        unit: ev.unit, decimals: 0, limit: ev.limit, label: ev.label, marks }));
  } else if (ev && ev.kind === "events" && ev.items.length) {
    const ul = el("ul", { class: "events" });
    for (const [t, text] of ev.items.slice().reverse()) {
      const li = el("li");
      li.append(el("div", { class: "what" }, text), el("div", { class: "when" }, dayTime(t)));
      ul.append(li);
    }
    card.append(ul);
  }
  card.append(notesBlock(f));
  return card;
}

// "#14 Title": each occurrence of a finding is numbered for good (findings_log).
function numTitle(f) { return f.num ? `#${f.num} ${f.title}` : f.title; }

// The owner's notes on a finding: what they know that the data can't show
// ("tightened the lugs"). The server uses the latest to say what changed since.
// A resolution says what fixed one numbered occurrence; Co-Pilot learns from those.
function noteItem(n, onDelete) {
  const li = el("li"), what = el("div", { class: "what" }, n.text);
  if (n.kind === "resolution") what.append(el("span", { class: "src known-tag" }, "What fixed it"));
  if (n.known) what.append(el("span", { class: "src known-tag" }, "Marked known"));
  li.append(what, el("div", { class: "when" }, dayTime(n.ts)));
  if (onDelete) {
    const tog = el("button", { type: "button", class: "link-btn" }, n.known ? "Flag again" : "Mark known");
    tog.addEventListener("click", async () => {
      tog.disabled = true;
      try { await postJSON("/notes/known", { id: n.id, known: !n.known }); loadFindings(); }
      catch (err) { tog.disabled = false; tog.textContent = err.message; }
    });
    li.append(tog);
    const del = el("button", { type: "button", class: "link-btn", "aria-label": `Delete note from ${dayTime(n.ts)}` }, "Delete");
    del.addEventListener("click", async () => {
      del.disabled = true;
      try { await postJSON("/notes/delete", { id: n.id }); loadFindings(); }
      catch (err) { del.disabled = false; del.textContent = err.message; }
    });
    li.append(del);
  }
  return li;
}

function notesBlock(f) {
  const box = el("div", { class: "notes" });
  const signed = !!token();
  box.append(el("h3", {}, "Your notes"));
  if (f.notes && f.notes.length) {
    const ul = el("ul", { class: "events" });
    f.notes.slice().reverse().forEach((n) => ul.append(noteItem(n, signed)));
    box.append(ul);
  }
  if (!signed) {
    box.append(signinHint("to add a note: what you checked or changed, so Cerberus can show whether it helped", "help"));
    return box;
  }
  // Cleared by the data with no resolution yet: the form asks what fixed it.
  const asking = f.state === "needs_note";
  const draft = f.num ? `#${f.num}` : f.key;
  const ta = el("textarea", { rows: "2", maxlength: "1000", class: "note-text", "data-key": draft,
    "aria-label": `${asking ? "What fixed" : "Note on"}: ${numTitle(f)}`,
    placeholder: asking ? "What caused it, and what fixed it?" : "e.g. Tightened the charge controller's battery lugs" });
  ta.value = state.noteDrafts[draft] || "";
  ta.addEventListener("input", () => { state.noteDrafts[draft] = ta.value; });
  const btn = el("button", { type: "button", class: "btn quiet" }, asking ? "Save what fixed it" : "Add note");
  const msg = el("div", { class: "msg", role: "status" });
  const knownBox = el("input", { type: "checkbox" });
  const knownLbl = el("label", { class: "known-opt" });
  knownLbl.append(knownBox, document.createTextNode(
    " Known: stop flagging this until it happens again"));
  const fixBox = el("input", { type: "checkbox" });
  const fixLbl = el("label", { class: "known-opt" });
  fixLbl.append(fixBox, document.createTextNode(
    " This is what fixed it: the data confirms it when the finding clears"));
  const save = async (text, resolution, b) => {
    b.disabled = true; msg.className = "msg"; msg.textContent = "";
    try {
      await postJSON("/notes", { key: f.key, title: f.title, text, num: f.num || null,
        kind: resolution ? "resolution" : "note", known: !resolution && knownBox.checked });
      delete state.noteDrafts[draft];
      loadFindings();
    } catch (err) {
      b.disabled = false; msg.className = "msg err"; msg.textContent = err.message;
      if (/sign in/i.test(err.message)) setToken(null);
    }
  };
  btn.addEventListener("click", () => { if (ta.value.trim()) save(ta.value, asking || fixBox.checked, btn); });
  const row = el("div", { class: "note-row" });
  row.append(ta, btn);
  box.append(row);
  if (asking) {
    const unknown = el("button", { type: "button", class: "link-btn" }, "Cleared on its own / don't know");
    unknown.addEventListener("click", () => save("Cleared on its own; cause not known.", true, unknown));
    box.append(unknown);
  } else if (f.status === "open") {
    box.append(knownLbl);
    if (f.num) box.append(fixLbl);
  }
  box.append(msg);
  return box;
}

// An occurrence the data cleared long enough ago that its finding is no longer
// worked out: shown from the log, still waiting for what fixed it.
function occurrenceCard(r) {
  const card = el("section", { class: "card finding resolved" });
  const sev = el("div", { class: "sev" });
  sev.append(statusIcon("good"), el("span", {}, "Cleared"),
    el("span", { class: "since" }, `${dayOnly(r.opened_ts)} – ${dayOnly(r.cleared_ts)}`));
  card.append(sev, el("h2", {}, numTitle(r)), el("p", {}, r.explain || ""));
  card.append(notesBlock({ ...r, status: "resolved" }));
  return card;
}

function closedList(rows) {
  const c = el("section", { class: "card notes" }), ul = el("ul", { class: "events" });
  for (const r of rows) {
    const li = el("li"), what = el("div", { class: "what" });
    what.append(el("b", {}, `${numTitle(r)}: `), document.createTextNode(r.resolution ? r.resolution.text : ""));
    li.append(what, el("div", { class: "when" }, `${dayOnly(r.opened_ts)} – ${dayOnly(r.cleared_ts)}`));
    ul.append(li);
  }
  c.append(ul);
  return c;
}

function renderFindings(d) {
  state.tz = d.tz || state.tz;
  state.unit = d.temp_unit || state.unit;
  const holder = document.getElementById("findings");
  holder.replaceChildren();
  const open = d.findings.filter((f) => f.status === "open" && !f.known);
  const known = d.findings.filter((f) => f.status === "open" && f.known);
  const done = d.findings.filter((f) => f.status === "resolved");
  if (!open.length) {
    const c = el("section", { class: "card" });
    const line = el("div", { class: "trust" });
    statusLine(line, "good", "Nothing needs attention right now.");
    c.append(line);
    holder.append(c);
  }
  open.forEach((f) => holder.append(findingCard(f)));
  if (known.length) {
    holder.append(el("div", { class: "section-label" }, "Known: flagged again if they happen again"));
    known.forEach((f) => holder.append(findingCard(f)));
  }
  if (!d.numbered && done.length) {
    holder.append(el("div", { class: "section-label" }, "Recently resolved"));
    done.forEach((f) => holder.append(findingCard(f)));
  }
  // Cleared by the data; each stays here until the owner says what fixed it.
  const awaiting = d.awaiting || [];
  if (awaiting.length) {
    holder.append(el("div", { class: "section-label" }, "Cleared: add what fixed it"));
    for (const r of awaiting) {
      const f = done.find((x) => x.num === r.num);
      holder.append(f ? findingCard(f) : occurrenceCard(r));
    }
  }
  if ((d.closed || []).length) {
    holder.append(el("div", { class: "section-label" }, "Closed"));
    holder.append(closedList(d.closed));
  }
  // Notes whose finding has gone (resolved more than two weeks ago): kept, not lost.
  const other = d.other_notes || [];
  if (other.length) {
    holder.append(el("div", { class: "section-label" }, "Notes on earlier findings"));
    const c = el("section", { class: "card notes" }), ul = el("ul", { class: "events" });
    for (const n of other) {
      const li = noteItem(n, !!token());
      li.firstChild.prepend(el("b", {}, `${n.title || n.key}: `));
      ul.append(li);
    }
    c.append(ul);
    holder.append(c);
  }
}

async function loadFindings() {
  // Not while a note is being typed: the re-render would take its focus.
  if (document.activeElement && document.activeElement.classList.contains("note-text")) return;
  try { renderFindings(await getJSON("/findings")); }
  catch (err) { console.error(err); }
}

// ---------------------------------------------------------------- Storage mode

// The owner says the van is stored (cerberus.storage): a banner while it is, the
// suggestion when it looks stored, and a nudge when the expected end has passed.
function renderStorage(s) {
  const box = document.getElementById("storage");
  if (!box) return;
  box.replaceChildren();
  const signedIn = !!token();
  const act = (label, body) => {
    const b = el("button", { type: "button", class: "btn quiet" }, label);
    b.addEventListener("click", async () => {
      try { renderStorage((await postJSON("/storage", body)).storage); }
      catch (err) { box.append(el("span", { class: "msg" }, err.message)); }
    });
    return b;
  };
  if (s.on) {
    const since = s.since ? new Date(s.since * 1000).toLocaleDateString() : "";
    let text = `In storage${since ? ` since ${since}` : ""}${s.by === "cloud" ? " (set from Cerberus Cloud)" : ""}`;
    if (s.until) text += s.due_passed ? `. It was due to end ${s.until}: back on the road?` : `, until ${s.until}`;
    text += ". Gaps are expected; battery and temperature warnings stay on.";
    box.append(el("span", {}, text));
    box.append(signedIn ? act("End storage", { on: false }) : signinHint("to end storage mode", "signin-hint inline"));
  } else if (s.suggest) {
    box.append(el("span", {}, `${s.suggest} Is the van in storage?`));
    box.append(signedIn ? act("Yes, it's stored", { on: true }) : signinHint("to turn storage mode on", "signin-hint inline"));
  } else if (s.ended_reason && s.ended_reason.startsWith("drive") && s.changed_at &&
             Date.now() / 1000 - s.changed_at < 86400) {
    box.append(el("span", {}, `Storage ended when the van moved (${s.ended_reason.slice(7)}).`));
  }
  box.hidden = !box.children.length;
}

async function pollNow() {
  getJSON("/storage").then(renderStorage).catch(() => {});
  try { renderNow(await getJSON("/now")); }
  catch (err) {
    // A box not set up yet has no database, so /now fails; say so, not "unreachable".
    let setUp = true;
    try { setUp = (await getJSON("/about")).set_up !== false; } catch (_) {}
    statusLine(document.getElementById("status"), setUp ? "critical" : "info",
      setUp ? "UI cannot reach its server" : "Not set up yet");
    if (setUp) console.error(err);
  }
}

// ---------------------------------------------------------------- charts

function niceTicks(lo, hi, n = 4) {
  if (lo === hi) { lo -= 1; hi += 1; }
  const raw = (hi - lo) / n, mag = Math.pow(10, Math.floor(Math.log10(raw)));
  const step = [1, 2, 2.5, 5, 10].map((m) => m * mag).find((s) => s >= raw);
  // Outer ticks round outward past the data: the first at or below lo, the
  // last at or above hi, or a 99.6% peak draws above a top gridline of 80.
  const ticks = [], first = Math.floor(lo / step), last = Math.ceil(hi / step - 1e-9);
  for (let k = first; k <= last; k++) ticks.push(+(k * step).toFixed(10));
  return { ticks, lo: ticks[0], hi: ticks[ticks.length - 1], step };
}
// Tick labels carry as many decimals as the tick step needs, so 13.0 / 13.2 /
// 13.4 never collapse to "13 13 13"; compact from 1,000 up.
function tickLabel(v, step) {
  if (Math.abs(v) >= 1000 && step >= 100) return `${+(v / 1000).toFixed(1)}K`;
  const digits = (String(+step.toPrecision(6)).split(".")[1] || "").length;   // 0.25 -> 2, 0.5 -> 1
  return v.toFixed(digits);
}
function xTickLabel(ts, span) {
  return span <= 2 * 86400 ? hhmm(ts) : dayOnly(ts);
}

// X ticks on round van-local times: every 6 h up to two days, else local
// midnights thinned to at most maxTicks. Walks whole hours, so a DST day
// still lands on its real midnight.
let hourFmt = null, hourFmtTz = null;
function localHour(ts) {
  if (!hourFmt || hourFmtTz !== state.tz) {
    try { hourFmt = new Intl.DateTimeFormat("en-US", { hour: "numeric", hourCycle: "h23", timeZone: state.tz }); }
    catch (_) { hourFmt = new Intl.DateTimeFormat("en-US", { hour: "numeric", hourCycle: "h23" }); }
    hourFmtTz = state.tz;
  }
  return Number(hourFmt.format(new Date(ts * 1000))) % 24;
}
function timeTicks(t0, t1, maxTicks) {
  const short = t1 - t0 <= 2 * 86400, out = [];
  for (let t = Math.ceil(t0 / 3600) * 3600; t <= t1; t += 3600) {
    const h = localHour(t);
    if (short ? h % 6 === 0 : h === 0) out.push(t);
  }
  const every = Math.max(1, Math.ceil(out.length / maxTicks));
  return out.filter((_, i) => i % every === 0);
}

function chartCard(title, sub, legend) {
  const card = el("section", { class: "card" });
  const head = el("div", { class: "chart-head" });
  const titles = el("div");
  titles.append(el("h2", {}, title), el("p", { class: "sub" }, sub));
  const toggle = el("button", { class: "table-toggle", type: "button", "aria-expanded": "false" }, "Table");
  head.append(titles, toggle);
  card.append(head);
  if (legend && legend.length > 1) {
    const lg = el("div", { class: "legend" });
    for (const s of legend) { const sp = el("span"); const i = el("i"); i.style.background = `var(${s.color})`; sp.append(i, document.createTextNode(s.name)); lg.append(sp); }
    card.append(lg);
  }
  const box = el("div", { class: "chart", tabindex: "0" });
  const tableWrap = el("div", { class: "table-wrap", hidden: "" });
  card.append(box, tableWrap);
  toggle.addEventListener("click", () => {
    const open = tableWrap.hidden;
    tableWrap.hidden = !open;
    toggle.setAttribute("aria-expanded", String(open));
    toggle.textContent = open ? "Chart only" : "Table";
  });
  return { card, box, tableWrap };
}

function fillTable(wrap, headers, rows) {
  const t = el("table"), th = el("tr");
  for (const h of headers) th.append(el("th", {}, h));
  t.append(el("thead"), el("tbody"));
  t.tHead.append(th);
  for (const r of rows.slice().reverse()) {
    const tr = el("tr");
    for (const c of r) tr.append(el("td", {}, c));
    t.tBodies[0].append(tr);
  }
  wrap.replaceChildren(t);
}

// series: [{name, color (css var), pts: [[t, v], ...]}]
function lineChart(box, series, o) {
  const W = box.clientWidth || 320, H = box.clientHeight || 180;
  const m = { l: 40, r: 52, t: 16, b: 22 };
  const all = series.flatMap((s) => s.pts.filter((p) => p[1] !== null));
  box.replaceChildren();
  if (!all.length) { box.append(el("p", { class: "empty" }, "No data in this range.")); return; }
  // One window for every chart (set by the range filter), so they line up.
  const t0 = o.t0, t1 = o.now;
  let lo = Math.min(...all.map((p) => p[1])), hi = Math.max(...all.map((p) => p[1]));
  if (o.zero) { lo = Math.min(lo, 0); hi = Math.max(hi, 0); }
  if (o.limit !== undefined && o.limit !== null) { lo = Math.min(lo, o.limit); hi = Math.max(hi, o.limit); }
  const y = niceTicks(lo, hi);
  const X = (t) => m.l + (t - t0) / Math.max(1, t1 - t0) * (W - m.l - m.r);
  const Y = (v) => m.t + (y.hi - v) / (y.hi - y.lo) * (H - m.t - m.b);
  const s = svg("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": o.label });

  for (const v of y.ticks) {
    s.append(svg("line", { class: v === 0 && o.zero ? "baseline" : "grid", x1: m.l, x2: W - m.r, y1: Y(v), y2: Y(v) }));
    const tx = svg("text", { x: m.l - 6, y: Y(v) + 4, "text-anchor": "end" }); tx.textContent = tickLabel(v, y.step); s.append(tx);
  }
  for (const t of timeTicks(t0, t1, W < 420 ? 4 : 7)) {
    const x = X(t);
    const tx = svg("text", { x, y: H - 6, "text-anchor": x < m.l + 24 ? "start" : x > W - m.r - 24 ? "end" : "middle" });
    tx.textContent = xTickLabel(t, t1 - t0); s.append(tx);
  }

  // A threshold the finding is judged against: a solid hairline in secondary
  // ink (never dashed, never a status color). Its label lives in the key row
  // above the chart, because data can cross the line anywhere.
  if (o.limit !== undefined && o.limit !== null) {
    s.append(svg("line", { class: "limit", x1: m.l, x2: W - m.r, y1: Y(o.limit), y2: Y(o.limit) }));
  }
  // The owner's notes: a vertical hairline at each, so "before" and "after"
  // a fix they wrote down can be read straight off the chart.
  for (const t of o.marks || []) {
    if (t < t0 || t > t1) continue;
    s.append(svg("line", { class: "note-mark", x1: X(t), x2: X(t), y1: m.t, y2: H - m.b }));
    const tx = svg("text", { class: "note-label", x: X(t) + 3, y: m.t - 4 }); tx.textContent = "Note"; s.append(tx);
  }

  // A line breaks across a real outage, not between samples that are merely
  // sparser than the bucket: weather arrives every 15 min, so against 5-min
  // buckets every point would start its own one-point (invisible) segment.
  // The threshold follows each series' own typical spacing.
  function gapFor(pts) {
    const ts = pts.filter((p) => p[1] !== null).map((p) => p[0]);
    const dts = ts.slice(1).map((t, i) => t - ts[i]).sort((a, b) => a - b);
    const typical = dts.length ? dts[dts.length >> 1] : 0;
    return Math.max(o.bucket, typical) * 2.5;
  }
  const ends = [];
  for (const sr of series) {
    const gap = gapFor(sr.pts);
    let d = "", prev = null;
    for (const [t, v] of sr.pts) {
      if (v === null) { prev = null; continue; }
      d += `${prev === null || t - prev > gap ? "M" : "L"}${X(t).toFixed(1)},${Y(v).toFixed(1)}`;
      prev = t;
    }
    s.append(svg("path", { class: "line", d, stroke: `var(${sr.color})` }));
    const last = sr.pts.filter((p) => p[1] !== null).pop();
    if (last) ends.push({ sr, last });
  }
  // Direct end labels only when they cannot collide; otherwise the legend and
  // tooltip carry identity (never nudge labels off their lines).
  const labelEnds = ends.length < 2 || Math.abs(Y(ends[0].last[1]) - Y(ends[1].last[1])) >= 14;
  for (const { sr, last } of ends) {
    s.append(svg("circle", { cx: X(last[0]), cy: Y(last[1]), r: 4, fill: `var(${sr.color})`, stroke: "var(--surface)", "stroke-width": 2 }));
    if (labelEnds) {
      const tx = svg("text", { class: "end-label", x: X(last[0]) + 8, y: Y(last[1]) + 4 });
      tx.textContent = `${fmtNum(last[1], o.decimals)}${o.unit}`; s.append(tx);
    }
  }

  const cross = svg("line", { class: "crosshair", y1: m.t, y2: H - m.b, visibility: "hidden" });
  s.append(cross);
  box.append(s);
  const tip = el("div", { class: "tip" });
  box.append(tip);

  const times = [...new Set(all.map((p) => p[0]))].sort((a, b) => a - b);
  const lookup = series.map((sr) => new Map(sr.pts.map((p) => [p[0], p[1]])));
  let idx = times.length - 1;
  function show(i) {
    idx = Math.max(0, Math.min(times.length - 1, i));
    const t = times[idx], x = X(t);
    cross.setAttribute("x1", x); cross.setAttribute("x2", x); cross.setAttribute("visibility", "visible");
    tip.replaceChildren(el("div", { class: "t" }, (t1 - t0) <= 2 * 86400 ? dayTime(t) : (o.bucket >= 86400 ? dayOnly(t) : dayTime(t))));
    series.forEach((sr, k) => {
      const v = lookup[k].get(t);
      const row = el("div", { class: "row" }), key = el("span", { class: "key" });
      key.style.background = `var(${sr.color})`;
      row.append(key, el("b", {}, v === undefined || v === null ? "–" : `${fmtNum(v, o.decimals)}${o.unit}`), el("span", {}, sr.name));
      tip.append(row);
    });
    tip.style.display = "block";
    const left = Math.min(Math.max(0, x + 10), box.clientWidth - tip.offsetWidth);
    tip.style.left = `${x + 10 + tip.offsetWidth > box.clientWidth ? x - tip.offsetWidth - 10 : left}px`;
    tip.style.top = "0px";
  }
  function hide() { cross.setAttribute("visibility", "hidden"); tip.style.display = "none"; }
  function nearest(clientX) {
    const r = s.getBoundingClientRect();
    const t = t0 + ((clientX - r.left) * (W / r.width) - m.l) / (W - m.l - m.r) * (t1 - t0);
    let lo2 = 0, hi2 = times.length - 1;
    while (hi2 - lo2 > 1) { const mid = (lo2 + hi2) >> 1; if (times[mid] < t) lo2 = mid; else hi2 = mid; }
    return Math.abs(times[lo2] - t) <= Math.abs(times[hi2] - t) ? lo2 : hi2;
  }
  s.addEventListener("pointermove", (e) => show(nearest(e.clientX)));
  s.addEventListener("pointerleave", hide);
  box.onfocus = () => show(idx);
  box.onblur = hide;
  box.onkeydown = (e) => {
    if (e.key === "ArrowLeft") { show(idx - 1); e.preventDefault(); }
    if (e.key === "ArrowRight") { show(idx + 1); e.preventDefault(); }
  };
}

// rows: [["YYYY-MM-DD", value], ...]; o.unit / o.decimals / o.max format it.
function barChart(box, rows, o) {
  const unit = o.unit ?? " kWh", dec = o.decimals ?? 2;
  const W = box.clientWidth || 320, H = box.clientHeight || 180;
  const m = { l: 40, r: 12, t: 18, b: 22 };
  box.replaceChildren();
  if (!rows.length) { box.append(el("p", { class: "empty" }, "No data in this range.")); return; }
  const y = niceTicks(0, o.max ?? Math.max(...rows.map((r) => r[1])));
  const Y = (v) => m.t + (y.hi - v) / (y.hi - y.lo) * (H - m.t - m.b);
  const band = (W - m.l - m.r) / rows.length;
  const bw = Math.max(2, Math.min(24, band - 2));
  const s = svg("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": o.label });
  for (const v of y.ticks) {
    s.append(svg("line", { class: v === 0 ? "baseline" : "grid", x1: m.l, x2: W - m.r, y1: Y(v), y2: Y(v) }));
    const tx = svg("text", { x: m.l - 6, y: Y(v) + 4, "text-anchor": "end" }); tx.textContent = tickLabel(v, y.step); s.append(tx);
  }
  const tip = el("div", { class: "tip" });
  const label = (day) => new Date(`${day}T12:00:00`).toLocaleDateString(undefined, { month: "short", day: "numeric" });
  const every = Math.ceil(rows.length / (W < 420 ? 4 : 7));
  rows.forEach(([day, v], i) => {
    const cx = m.l + band * (i + 0.5), x = cx - bw / 2, top = Y(v), base = Y(0), r = Math.min(4, bw / 2, base - top);
    const d = `M${x},${base}V${top + r}Q${x},${top} ${x + r},${top}H${x + bw - r}Q${x + bw},${top} ${x + bw},${top + r}V${base}Z`;
    const bar = svg("path", { class: "bar", d, fill: "var(--series-1)", tabindex: "0", "aria-label": `${label(day)}: ${fmtNum(v, dec)}${unit}` });
    const show = () => {
      tip.replaceChildren(el("div", { class: "t" }, label(day)));
      const row = el("div", { class: "row" }); row.append(el("b", {}, `${fmtNum(v, dec)}${unit}`)); tip.append(row);
      tip.style.display = "block";
      tip.style.left = `${Math.min(Math.max(0, cx - tip.offsetWidth / 2), box.clientWidth - tip.offsetWidth)}px`;
      tip.style.top = "0px";
    };
    const hide = () => { tip.style.display = "none"; };
    bar.addEventListener("pointerenter", show); bar.addEventListener("pointerleave", hide);
    bar.addEventListener("focus", show); bar.addEventListener("blur", hide);
    s.append(bar);
    if (i % every === 0 || i === rows.length - 1) {
      const tx = svg("text", { x: cx, y: H - 6, "text-anchor": "middle" }); tx.textContent = label(day); s.append(tx);
    }
  });
  const last = rows[rows.length - 1];
  const lt = svg("text", { class: "end-label", x: m.l + band * (rows.length - 0.5), y: Y(last[1]) - 6, "text-anchor": "middle" });
  lt.textContent = `${fmtNum(last[1], o.lastDecimals ?? 1)}${o.lastUnit ?? ""}`; s.append(lt);
  box.append(s, tip);
}

// ---------------------------------------------------------------- Health

const SOURCE_STATUS = {
  fresh: ["good", "Live"], stale: ["warning", "Stale"],
  away: ["muted", "Out of range"], idle: ["muted", "Idle"], off: ["muted", "Off"],
};
const GAP_ICON = { cerbo: "warning", network: "warning", partial: "info", restart: "info", asleep: "info", stopped: "info" };

function hours(s) { return s < 3600 ? `${Math.round(s / 60)} min` : `${fmtNum(s / 3600, s < 36000 ? 1 : 0)} h`; }

// The box's own Wi-Fi network (Core #53) as one more row: how a phone reaches the box with no router.
const WIFI_HEALTH = {
  on: ["good", "On"], stale: ["warning", "Not answering"], error: ["warning", "Not working"],
  off: ["muted", "Off"], unavailable: ["muted", "Not available"], unknown: ["muted", "Not reported yet"],
};
function wifiHealthRow(w) {
  const tr = el("tr"), name = el("td");
  name.append(document.createTextNode("Box Wi-Fi network"));
  const note = w.state === "on" ? `${w.security || "WPA2"}, channel ${w.channel}`
    : w.state === "stale" ? "The Wi-Fi service stopped reporting, so phones may not be able to join."
    : w.error || null;
  if (note) name.append(el("span", { class: "note" }, note));
  const [icon, text] = WIFI_HEALTH[w.state] || ["muted", w.state];
  const st = el("span", { class: "st" });
  st.append(statusIcon(icon), document.createTextNode(text));
  const stc = el("td"); stc.append(st);
  const phones = w.state !== "on" ? "—"
    : w.clients ? `${w.clients} phone${w.clients === 1 ? "" : "s"} joined` : "No phones joined";
  tr.append(name, el("td", {}, phones), stc);
  return tr;
}

// The GX's own cable: the Cerbo on the box's second Ethernet port (Core #53), and which way the box
// reaches the Cerbo now (that port, the van's network, or Victron's cloud).
const GX_VIA = { gx_port: "over this cable", lan: "over the van's network", cloud: "through Victron's cloud" };
function gxPortHealthRow(g) {
  const tr = el("tr"), name = el("td");
  name.append(document.createTextNode("Cerbo cable (box Ethernet)"));
  let icon, text, note;
  if (g.state === "on" && g.link === "up") {
    [icon, text] = g.via === "gx_port" ? ["good", "Collecting"] : ["warning", "Cable in, Cerbo not used"];
    note = g.via === "gx_port" ? `On ${g.interface}` : g.gx_seen
      ? `The Cerbo answers on ${g.interface}; the box reads it ${GX_VIA[g.via] || "nowhere yet"}.`
      : `Something is cabled to ${g.interface}, but it hasn't taken the Cerbo's address. Restart the Cerbo, or check its Ethernet is on DHCP.`;
    if (g.devices > 1) note += ` ${g.devices} devices answer on this port: only the Cerbo belongs there.`;
  } else if (g.state === "on") {
    [icon, text] = ["muted", "No cable"];
    note = `Cable the Cerbo to ${g.interface} so collection doesn't need the van's router.`;
  } else if (g.state === "stale") {
    [icon, text, note] = ["warning", "Not answering", "The port's service stopped reporting."];
  } else if (g.state === "error") {
    [icon, text, note] = ["warning", "Not working", g.error];
  } else if (g.state === "off") {
    [icon, text, note] = ["muted", "Off", "Turned off in Settings."];
  } else if (g.state === "unavailable") {
    [icon, text, note] = ["muted", "Not available", g.error];
  } else {
    [icon, text, note] = ["muted", "Not reported yet", null];
  }
  if (note) name.append(el("span", { class: "note" }, note));
  const st = el("span", { class: "st" });
  st.append(statusIcon(icon), document.createTextNode(text));
  const stc = el("td"); stc.append(st);
  tr.append(name, el("td", {}, g.via ? `Cerbo read ${GX_VIA[g.via]}` : "—"), stc);
  return tr;
}

function renderHealth(d) {
  const tbody = document.querySelector("#sources tbody");
  tbody.replaceChildren();
  for (const s of d.sources) {
    const tr = el("tr"), name = el("td");
    name.append(document.createTextNode(s.label));
    if (s.note) name.append(el("span", { class: "note" }, s.note));
    const [icon, text] = SOURCE_STATUS[s.status];
    const st = el("span", { class: "st" });
    st.append(statusIcon(icon), document.createTextNode(text));
    const stc = el("td"); stc.append(st);
    tr.append(name, el("td", {}, s.age_s < 120 ? "just now" : ago(s.last_ts, d.now)), stc);
    tbody.append(tr);
  }
  if (d.wifi) tbody.append(wifiHealthRow(d.wifi));
  if (d.gx_port) tbody.append(gxPortHealthRow(d.gx_port));

  const cov = chartCard("Collected, last 7 days", "% of each day with live battery data");
  document.getElementById("coverage").replaceChildren(cov.card);
  requestAnimationFrame(() => barChart(cov.box, d.coverage,
    { label: "Collected per day", unit: "%", decimals: 0, max: 100, lastDecimals: 0, lastUnit: "%" }));
  fillTable(cov.tableWrap, ["Day", "Collected"], d.coverage.map(([day, v]) => [day, `${fmtNum(v, 0)}%`]));

  document.getElementById("gaps-sub").textContent = d.episodes.length
    ? `${hours(d.missing_s)} without battery data.` : "";
  const list = document.getElementById("gaps");
  list.replaceChildren();
  if (!d.episodes.length) {
    const li = el("li");
    li.append(statusIcon("good"), el("div", { class: "what" }, "No gaps: data arrived the whole time."));
    list.append(li);
  }
  for (const e of d.episodes) {
    const li = el("li"), what = el("div", { class: "what" });
    const end = e.end === null ? "now (ongoing)" : (dayOnly(e.start) === dayOnly(e.end) ? hhmm(e.end) : dayTime(e.end));
    const span = `${dayTime(e.start)} – ${end} · ${e.count > 1 ? `${e.count} gaps, ` : ""}${hours(e.missing_s)}`;
    what.append(el("div", {}, e.title), el("p", {}, e.explain), el("p", {}, span));
    li.append(statusIcon(GAP_ICON[e.cause] || "info"), what);
    list.append(li);
  }
}

async function loadHealth() {
  try { renderHealth(await getJSON("/health")); }
  catch (err) { console.error(err); }
}

// ---------------------------------------------------------------- Settings

const SOURCE_LABEL = { setup: "Set here", config: "config.yaml", default: "Default" };
let settingsData = null;

function shownValue(s, v, display) {
  if (display) return display;
  if (v === null || v === undefined || v === "") return s.key === "system.timezone" ? "Follow the Cerbo" : "Not set";
  if (s.kind === "bool") return v ? "On" : "Off";
  return `${v}${s.unit}`;
}
function settingValue(s) { return shownValue(s, s.value, s.display); }

// A detected value and the ones that must change with it (a bank layout).
function detectedChanges(s) {
  const changes = { [s.key]: s.detected.value };
  for (const k of s.detected.together || []) {
    const o = settingsData.settings.find((x) => x.key === k);
    if (o && o.detected) changes[k] = o.detected.value;
  }
  return changes;
}

async function saveChanges(changes, msg) {
  msg.className = "msg"; msg.textContent = "Saving…";
  try {
    const r = await postJSON("/settings", { changes });
    renderSettings({ ...settingsData, settings: r.settings, signed_in: true });
    // At the top: the button pressed may have been anywhere on the page.
    document.getElementById("settings-form").prepend(el("div", { class: "msg saved", role: "status" },
      `Saved. ${r.notice ? r.notice + " " : ""}Cerberus is restarting to apply it; data resumes in a few seconds.`));
  } catch (err) { msg.className = "msg err"; msg.textContent = err.message; }
}

function detectedLine(s, signedIn) {
  const d = s.detected, line = el("div", { class: "detected" });
  if (d.learning) {
    statusLine(line, "none", d.reason);
    return line;
  }
  if (d.matches) {
    statusLine(line, "good", d.learned
      ? `Matches what Cerberus has learned: ${shownValue(s, d.value, d.display)}. ${d.reason}`
      : "Matches what the Cerbo reports.");
    return line;
  }
  const text = el("div", { class: "trust" });
  statusLine(text, "info", `${d.learned ? "Learned" : "Cerbo reports"}: ${shownValue(s, d.value, d.display)}. ${d.reason}`);
  line.append(text);
  if (signedIn) {
    const use = el("button", { type: "button", class: "btn quiet" }, "Use");
    const msg = el("div", { class: "msg", role: "status" });
    use.addEventListener("click", () => saveChanges(detectedChanges(s), msg));
    line.append(use, msg);
  }
  return line;
}

function renderDetect(form, d) {
  const det = d.detect || {}, notes = det.notes || [];
  const differ = d.settings.filter((s) => s.detected && s.detected.matches === false);
  if (!notes.length && !differ.length) return;
  const card = el("section", { class: "card set-group" });
  card.append(el("h2", {}, "Detected and learned"));
  const detected = d.settings.some((s) => s.detected && !s.detected.learning);
  if (differ.length || detected) {
    card.append(el("p", { class: "sub" }, differ.length
      ? `${differ.length} setting${differ.length > 1 ? "s differ" : " differs"} from what the Cerbo reports or Cerberus has learned.`
      : "Every detected setting matches."));
  }
  for (const n of notes) card.append(el("p", { class: "help" }, n));
  if (d.signed_in && differ.length) {
    const row = el("div", { class: "lock-row" });
    const all = el("button", { type: "button", class: "btn" }, differ.length > 1 ? "Use all detected" : "Use detected");
    const msg = el("div", { class: "msg", role: "status" });
    all.addEventListener("click", () => {
      const changes = {};
      for (const s of differ) Object.assign(changes, detectedChanges(s));
      saveChanges(changes, msg);
    });
    row.append(all);
    card.append(row, msg);
  }
  form.append(card);
}

function renderLock(d, aboutPinSet) {
  const lock = document.getElementById("lock");
  lock.replaceChildren();
  if (d.signed_in) {
    const row = el("div", { class: "lock-row" });
    const line = el("div", { class: "trust" });
    statusLine(line, "good", "Signed in: you can change settings.");
    const out = el("button", { type: "button", class: "btn quiet" }, "Sign out");
    out.addEventListener("click", async () => { try { await postJSON("/auth/logout", {}); } catch (_) {} setToken(null); stopPhone(); loadSettings(); });
    row.append(line, out);
    lock.append(row);
    return;
  }
  const first = !aboutPinSet;
  lock.append(el("h2", {}, first ? "Set a settings PIN" : "Sign in to change settings"),
    el("p", { class: "sub" }, first
      ? "Viewing is open to anyone on the van's network; changing settings needs a PIN. The first PIN can only be set on the box itself (or with `python -m cerberus.ui --set-pin`)."
      : "Enter the settings PIN."));
  const row = el("div", { class: "lock-row" });
  const pin = el("input", { type: "password", inputmode: "numeric", autocomplete: first ? "new-password" : "current-password", "aria-label": "PIN", placeholder: "PIN" });
  const btn = el("button", { type: "button", class: "btn" }, first ? "Set PIN" : "Sign in");
  const msg = el("div", { class: "msg", role: "status" });
  const go = async () => {
    msg.className = "msg"; msg.textContent = "";
    try {
      const r = await postJSON(first ? "/auth/pin" : "/auth/login", { pin: pin.value });
      setToken(r.token); loadSettings(); startPhone();
    } catch (err) { msg.className = "msg err"; msg.textContent = err.message; }
  };
  btn.addEventListener("click", go);
  pin.addEventListener("keydown", (e) => { if (e.key === "Enter") go(); });
  row.append(pin, btn);
  lock.append(row, msg);
}

function renderSettings(d) {
  settingsData = d;
  const form = document.getElementById("settings-form");
  form.replaceChildren();
  if (lastAccess) renderAccess(lastAccess);
  renderDetect(form, d);
  const groups = [...new Set(d.settings.map((s) => s.group))];
  for (const g of groups) {
    const card = el("section", { class: "card set-group" });
    card.append(el("h2", {}, g));
    for (const s of d.settings.filter((x) => x.group === g)) {
      const row = el("div", { class: "set-row" }), head = el("div", { class: "set-head" });
      head.append(el("span", { class: "name" }, s.label), el("span", { class: "src" }, SOURCE_LABEL[s.source]),
        el("span", { class: "val" }, settingValue(s)));
      row.append(head, el("p", { class: "help" }, s.help));
      if (s.detected) row.append(detectedLine(s, d.signed_in));
      if (d.signed_in && s.kind !== "packs" && s.kind !== "map") {
        let input;
        if (s.kind === "bool") {
          input = el("select", { name: s.key, "aria-label": s.label });
          for (const [val, text] of [["true", "On"], ["false", "Off"]]) {
            const o = el("option", { value: val }, text);
            if (String(s.value) === val) o.selected = true;
            input.append(o);
          }
        } else if (s.kind === "choice") {
          input = el("select", { name: s.key, "aria-label": s.label });
          for (const c of s.choices) {
            const o = el("option", { value: String(c) }, `${c}${s.unit}`);
            if (String(c) === String(s.value)) o.selected = true;
            input.append(o);
          }
        } else {
          input = el("input", { name: s.key, "aria-label": s.label, type: "text",
            inputmode: s.kind === "number" ? "decimal" : "text",
            value: s.value === null || s.value === undefined ? "" : String(s.value),
            placeholder: s.optional ? "Leave empty" : "" });
        }
        input.dataset.orig = input.value;
        row.append(input);
      }
      card.append(row);
    }
    form.append(card);
  }
  if (d.signed_in) {
    const actions = el("div", { class: "actions" });
    const save = el("button", { type: "submit", class: "btn" }, "Save changes");
    const msg = el("div", { class: "msg", role: "status" });
    actions.append(save, msg);
    form.append(actions);
    form.onsubmit = async (e) => {
      e.preventDefault();
      const changes = {};
      form.querySelectorAll("[name]").forEach((i) => { if (i.value !== i.dataset.orig) changes[i.name] = i.value; });
      if (!Object.keys(changes).length) { msg.className = "msg"; msg.textContent = "Nothing changed."; return; }
      saveChanges(changes, msg);
    };
  }
}

async function loadSettings() {
  try {
    const [d, about, status] = await Promise.all([getJSON("/settings"), getJSON("/about"), getJSON("/setup/status")]);
    if (!d.signed_in && token()) setToken(null);          // expired session
    renderLock(d, about.pin_set);
    if (d.set_up === false) return renderWizard(d.signed_in);
    renderSettings(d);
    getJSON("/access").then(renderAccess).catch(() => {});
    renderConnection(status.connection, d.signed_in);
    renderBluetooth(d.signed_in);
    renderPhone(d.signed_in);
    renderVictron(d.signed_in);
    renderSupport(d.signed_in);
    getJSON("/wifi").then((w) => renderWifi(w, d.signed_in)).catch(() => {});
    getJSON("/sync").then(renderSync).catch(() => {}).then(() => getJSON("/health-report")).then(renderHealthReport).catch(() => {});
  } catch (err) { console.error(err); }
}

// ------------------------------------------------------------ The box's own Wi-Fi network (Core #53)

// How a phone in the van reaches Cerberus with no router: the network's name, its address, the password
// (with the PIN), and a new password. On and off, and the channel, are ordinary settings above.
const WIFI_STATE = { on: "On", off: "Off", unavailable: "Not available on this box", error: "Not working",
  unknown: "Not reported yet" };
function renderWifi(w, signedIn) {
  const form = document.getElementById("settings-form");
  if (!form || form.querySelector(".wifi")) return;
  const card = el("section", { class: "card set-group wifi" });
  card.append(el("h2", {}, "Box Wi-Fi network"));
  const state = !w.enabled ? "Off" : (WIFI_STATE[w.state] || w.state);
  card.append(el("p", {}, w.state === "on"
    ? `${state}: ${w.ssid}, ${w.security || "WPA2"}, channel ${w.channel}. ${w.clients ? `${w.clients} phone${w.clients === 1 ? "" : "s"} joined.` : "No phones joined."}`
    : `${state}${w.error ? `: ${w.error}` : "."}`));
  card.append(el("p", { class: "help" },
    "In the van with no router or no internet, join this network and open " + (w.url || "http://10.42.0.1:8088") +
    ". Its name, password and QR codes are on the label on the box. Phones on it reach these screens only, " +
    "and keep their mobile data for everything else."));
  if (w.on_label === false) {
    card.append(el("p", { class: "warn" },
      "The password isn't the one on the box's label any more, so the label won't let anyone join. " +
      "Keep the new one somewhere safe, or go back to the label's."));
  }
  if (w.state === "on" || w.enabled) {
    if (!signedIn || !w.password) {
      card.append(el("p", { class: "help" }, "Enter the PIN to see the password."));
    } else {
      const pw = el("code", { class: "wifi-pw" }, w.password);
      const again = el("button", { type: "button", class: "link-btn" }, "New password");
      const msg = el("span", { class: "help" });
      again.addEventListener("click", async () => {
        if (again.dataset.sure !== "1") {
          again.dataset.sure = "1";
          again.textContent = "New password? The box's label will stop working";
          return;
        }
        again.disabled = true;
        try {
          await postJSON("/wifi/password", {});
          const fresh = await getJSON("/wifi");
          pw.textContent = fresh.password || "";
          msg.textContent = " Changed. The network restarts with it in a few seconds.";
          setTimeout(renderWifiAgain, 6000);                     // then the new QR code
          again.textContent = "New password"; delete again.dataset.sure;
        } catch (e) { msg.textContent = ` ${e.message}`; }
        again.disabled = false;
      });
      const row = el("p", {});
      row.append("Password: ", pw, " ", again, msg);
      card.append(row);
      if (w.on_label === false) {
        const back = el("button", { type: "button", class: "link-btn" }, "Use the label's password again");
        back.addEventListener("click", async () => {
          back.disabled = true;
          try {
            await postJSON("/wifi/password", { label: true });
            msg.textContent = " Back to the label's password. The network restarts with it in a few seconds.";
            setTimeout(renderWifiAgain, 6000);
          } catch (e) { msg.textContent = ` ${e.message}`; back.disabled = false; }
        });
        card.append(el("p", {}, back));
      }
      // The QR code: point a phone's camera at it to join (it carries the password, so only after the PIN).
      if (w.state === "on") {
        const qr = el("img", { class: "wifi-qr", alt: `QR code to join ${w.ssid}` });
        const t = token();
        fetch(API + "/wifi/qr.svg", { cache: "no-store", headers: t ? { Authorization: `Bearer ${t}` } : {} })
          .then((r) => r.ok ? r.blob() : Promise.reject(new Error(`HTTP ${r.status}`)))
          .then((b) => { qr.src = URL.createObjectURL(b); })
          .catch(() => qr.remove());
        card.append(el("p", { class: "help" }, "Or point your phone's camera at this:"), qr);
      }
    }
  }
  form.append(card);
}

// After a new password, show the new QR code (the network restarts with it).
function renderWifiAgain() {
  const old = document.querySelector("#settings-form .wifi");
  if (!old) return;
  getJSON("/wifi").then((w) => { old.remove(); renderWifi(w, true); }).catch(() => {});
}

// ------------------------------------------------------------ Van data sharing

const SYNC_LABEL = { events: "Events", finding_log: "Findings", battery_samples: "Batteries",
  solar_samples: "Solar", solar_days: "Solar days", drives: "Drives", ac_samples: "Inverter",
  cabin_samples: "Cabin", temperature_samples: "Temperature probes", device_settings: "Device settings",
  weather_samples: "Weather", acr_samples: "Charge relay", engine_samples: "Engine",
  vehicle_samples: "Vehicle", obd_samples: "OBD", cell_samples: "Cell voltages", pack_ble_samples: "Battery Bluetooth" };

function sinceText(ts) {
  if (!ts) return "";
  const h = (Date.now() / 1000 - ts) / 3600;
  return h < 1 ? "under an hour old" : h < 48 ? `${Math.round(h)} h old` : `${Math.round(h / 24)} days old`;
}

// What van data leaves the box, what's still waiting, and the last pass.
function renderSync(d) {
  const form = document.getElementById("settings-form");
  if (!form || form.querySelector(".sync")) return;
  const card = el("section", { class: "card set-group sync" });
  card.append(el("h2", {}, "Sharing van data"));
  if (!d.enabled) {
    card.append(el("p", { class: "help" }, "Off. No van data leaves the box."));
    form.append(card);
    return;
  }
  card.append(el("p", { class: "help" },
    `On: to ${d.target_host || "the configured address"}. Positions ${d.share_position ? "are included" : "stay on the box"}.` +
    (d.metered ? " Metered connection: readings go less often, high-rate data waits." : "")));
  const last = d.last;
  if (last && last.at) {
    const sent = Object.entries(last.sent || {}).map(([t, n]) => `${SYNC_LABEL[t] || t} ${n}`).join(", ");
    card.append(el("p", {}, last.ok
      ? `Last sent ${new Date(last.at * 1000).toLocaleString()}${sent ? `: ${sent}` : ""}.`
      : `Last try ${new Date(last.at * 1000).toLocaleString()} didn't get through (${last.result}). Nothing is lost: it retries.`));
  }
  const rows = (d.waiting || []).map((w) => {
    const r = el("div", { class: "set-row" }), head = el("div", { class: "set-head" });
    head.append(el("span", { class: "name" }, SYNC_LABEL[w.table] || w.table),
      el("span", { class: "val" }, w.held ? `${w.waiting} waiting (held: metered)` :
        w.waiting ? `${w.waiting} waiting, ${sinceText(w.oldest_ts)}` : "up to date"));
    r.append(head);
    return r;
  });
  card.append(...rows);
  form.append(card);
}

// ------------------------------------------------------------ Box health reports

// What the box sends about itself, when health reports are on, shown exactly.
function renderHealthReport(h) {
  const form = document.getElementById("settings-form");
  if (!form || form.querySelector(".health-report")) return;
  const card = el("section", { class: "card set-group health-report" });
  card.append(el("h2", {}, "Box health reports"));
  if (!h.enabled) {
    card.append(el("p", { class: "help" },
      "Off. Nothing about this box is sent anywhere. Turn on \"Send box health reports\" above to share it."));
  } else {
    const every = h.interval_s ? `every ${Math.round(h.interval_s / 60)} minutes` : "regularly";
    card.append(el("p", { class: "help" },
      `On: ${every} to ${h.target_host || "the configured address"}. Box health only: never readings or position.`));
  }
  const last = h.last;
  if (last) {
    const when = new Date(last.at * 1000).toLocaleString();
    card.append(el("p", {}, last.ok ? `Last report: ${when}, delivered.` : `Last report: ${when}, not delivered (${last.result}).`));
    const details = el("details", {});
    details.append(el("summary", {}, "Exactly what was sent"),
      el("pre", { class: "payload" }, JSON.stringify(last.payload, null, 2)));
    card.append(details);
  } else if (h.enabled) {
    card.append(el("p", { class: "help" }, "No report sent yet. The first goes out about 30 seconds after the collector starts."));
  }
  form.append(card);
}

// ------------------------------------------------------------ First-run setup

// One row per decision: settings that change together (a bank layout) are
// shown and applied as one.
const BANK_KEYS = ["bank.source", "bank.monitor_instance", "packs"];
function proposalRows(props) {
  const rows = [], taken = new Set();
  for (const [key, p] of Object.entries(props)) {
    if (taken.has(key)) continue;
    const keys = [...new Set([key, ...(p.together || [])])].filter((k) => props[k]);
    keys.forEach((k) => taken.add(k));
    let label = p.label, value;
    if (BANK_KEYS.includes(key)) {
      label = "Battery setup";
      const inst = props["bank.monitor_instance"];
      value = props.packs ? props.packs.display
        : `One battery monitor${inst && inst.value !== null ? ` (instance ${inst.value})` : ""}`;
    } else {
      value = p.display || (p.value === null ? "None" : `${p.value}${p.unit || ""}`);
    }
    rows.push({ keys, label, value, reason: (props["bank.source"] && BANK_KEYS.includes(key)) ? props["bank.source"].reason : p.reason });
  }
  return rows;
}

function renderWizard(signedIn) {
  const form = document.getElementById("settings-form");
  form.replaceChildren();
  form.onsubmit = (e) => e.preventDefault();
  const card = el("section", { class: "card set-group wizard" });
  card.append(el("h2", {}, "Set up Cerberus"),
    el("p", { class: "sub" }, "Cerberus reads your van's Victron Cerbo GX over the local network. Connect it once; everything else is detected."));
  form.append(card);
  if (!signedIn) {
    card.append(el("p", { class: "help" }, "Sign in with the settings PIN above to start."));
    return;
  }
  const w = { address: "", host: "" };

  // Step 1: find the Cerbo.
  const s1 = el("div", { class: "step" });
  s1.append(el("h3", {}, "1. Find the Cerbo"));
  const list = el("div", { class: "candidates", role: "radiogroup", "aria-label": "Cerbo" });
  const manual = el("input", { type: "text", "aria-label": "Cerbo address", placeholder: "Or type its address, e.g. 192.168.1.50" });
  manual.addEventListener("input", () => { w.address = w.host = manual.value.trim(); list.querySelectorAll("input").forEach((i) => { i.checked = false; }); });
  const search = el("button", { type: "button", class: "btn quiet" }, "Search the network");
  const msg1 = el("div", { class: "msg", role: "status" });
  search.addEventListener("click", async () => {
    msg1.className = "msg"; msg1.textContent = "Searching… (a few seconds)"; list.replaceChildren();
    try {
      const r = await postJSON("/setup/discover", {});
      const gx = r.candidates.filter((c) => c.gx);
      const off = gx.filter((c) => c.mqtt === false);
      msg1.textContent = gx.length ? "" : (r.candidates.length
        ? "Found MQTT brokers but no Cerbo. Pick one if you're sure, or type the Cerbo's address."
        : "No Cerbo found. Check it's cabled to the box's second Ethernet port or on the same network, then type its address.");
      if (off.length && off.length === gx.length) {
        msg1.className = "msg err";
        msg1.textContent = `Found the Cerbo at ${off[0].address}, but MQTT is off on it. On the Cerbo, turn on ` +
          "MQTT on LAN under Settings > Services (Settings > Integrations on newer firmware), then search again.";
        search.textContent = "Search again";
      }
      for (const c of (gx.length ? gx : r.candidates)) {
        const id = `cand-${c.address}`;
        const radio = el("input", { type: "radio", name: "cerbo", id, value: c.address });
        radio.addEventListener("change", () => { w.address = c.address; w.host = c.host; manual.value = ""; });
        const text = c.host === c.address ? c.address : `${c.host} (${c.address})`;
        list.append(el("label", { class: "cand", for: id }, ""));
        list.lastChild.append(radio, document.createTextNode(` ${text}${c.gx ? " · Victron GX" : ""}${c.via === "gx_port" ? " · on the box's Ethernet cable" : ""}${c.mqtt === false ? " · MQTT is off" : ""}`));
      }
      const first = list.querySelector("input");
      if (first && gx.length) { first.checked = true; first.dispatchEvent(new Event("change")); }
    } catch (err) { msg1.className = "msg err"; msg1.textContent = err.message; }
  });
  s1.append(el("div", { class: "lock-row" }), list, manual, msg1);
  s1.children[1].append(search);

  // Step 2: password, checked on the Cerbo itself.
  const s2 = el("div", { class: "step" });
  s2.append(el("h3", {}, "2. Connect"),
    el("p", { class: "help" }, "The Cerbo's Remote Console password (Settings › General on the GX). It's kept in .env on this box only, never in the configuration file."));
  const pw = el("input", { type: "password", autocomplete: "off", "aria-label": "Cerbo password", placeholder: "Cerbo password" });
  const connect = el("button", { type: "button", class: "btn" }, "Connect");
  const msg2 = el("div", { class: "msg", role: "status" });
  const row2 = el("div", { class: "lock-row" });
  row2.append(pw, connect);
  s2.append(row2, msg2);

  // Step 3: review what was detected, then finish.
  const s3 = el("div", { class: "step", hidden: "" });

  connect.addEventListener("click", async () => {
    if (!w.address) { msg2.className = "msg err"; msg2.textContent = "Pick or type the Cerbo's address first."; return; }
    msg2.className = "msg"; msg2.textContent = "Connecting… (up to 15 seconds)";
    s3.hidden = true;
    try {
      const r = await postJSON("/setup/probe", { address: w.address, password: pw.value });
      msg2.className = "msg trust"; msg2.replaceChildren();
      statusLine(msg2, "good", `Connected to Cerbo ${r.portal_id}.`);
      renderReview(s3, r, w, pw);
    } catch (err) {
      msg2.className = "msg err"; msg2.textContent = err.message;
      // Something to fix on the Cerbo: say so, and offer to try again once it's done.
      if (["mqtt_off", "no_data", "unreachable"].includes(err.code)) {
        const again = el("button", { type: "button", class: "btn quiet" }, "Check again");
        again.addEventListener("click", () => connect.click());
        msg2.append(" ", again);
      }
    }
  });
  card.append(s1, s2, s3);
}

function renderReview(s3, r, w, pw) {
  s3.hidden = false;
  s3.replaceChildren(el("h3", {}, "3. Check what was detected"));
  const rows = proposalRows(r.proposals);
  const boxes = [];
  for (const row of rows) {
    const id = `prop-${row.keys[0]}`;
    const box = el("input", { type: "checkbox", id });
    box.checked = true;
    boxes.push([box, row]);
    const line = el("label", { class: "prop", for: id });
    const text = el("span", {});
    text.append(el("b", {}, `${row.label}: `), document.createTextNode(row.value), el("br"), el("span", { class: "help" }, row.reason));
    line.append(box, text);
    s3.append(line);
  }
  for (const n of r.notes) s3.append(el("p", { class: "help" }, n));
  let zip = null;
  if (!r.proposals["weather.latitude"]) {
    // No GPS to say where home is: a ZIP code gives the weather forecast a place.
    const zl = el("label", { class: "prop", for: "setup-zip" });
    const zt = el("span", {});
    zt.append(el("b", {}, "Home ZIP code (optional): "), el("br"),
      el("span", { class: "help" }, "For the weather forecast. US only; looked up once at zippopotam.us."));
    zl.append(zt);
    zip = el("input", { type: "text", id: "setup-zip", inputmode: "numeric", autocomplete: "postal-code", placeholder: "e.g. 07960", maxlength: "10" });
    s3.append(zl, zip);
  }
  s3.append(el("p", { class: "help" }, "Anything else (solar panels, alternator, home location) can be changed under Settings afterwards."));
  const finish = el("button", { type: "button", class: "btn" }, "Finish setup");
  const msg = el("div", { class: "msg", role: "status" });
  finish.addEventListener("click", async () => {
    const changes = {};
    for (const [box, row] of boxes) if (box.checked) for (const k of row.keys) changes[k] = r.proposals[k].value;
    if (zip && zip.value.trim()) changes["weather.zip_code"] = zip.value.trim();
    msg.className = "msg"; msg.textContent = "Saving…";
    try {
      await postJSON("/setup/complete", { address: w.address, host: w.host || w.address, password: pw.value, changes });
      pw.value = "";
      const done = el("section", { class: "card set-group" });
      done.append(el("h2", {}, "Cerberus is set up"));
      const ok = el("div", { class: "trust" });
      statusLine(ok, "good", "The collector is starting. Live data appears on Now within a minute.");
      const go = el("p", {});
      go.append(el("a", { href: "#now" }, "Go to Now"));
      done.append(ok, go);
      document.getElementById("settings-form").replaceChildren(done);
    } catch (err) { msg.className = "msg err"; msg.textContent = err.message; }
  });
  const row = el("div", { class: "actions" });
  row.append(finish, msg);
  s3.append(row);
}

// ------------------------------------------------------------ Open on a phone

async function copyText(text) {
  try { await navigator.clipboard.writeText(text); return true; } catch (_) {}
  // Plain-HTTP pages have no clipboard API: the old way still works there.
  const t = el("textarea", { readonly: "", style: "position:fixed;opacity:0" });
  t.value = text;
  document.body.append(t);
  t.select();
  let ok = false;
  try { ok = document.execCommand("copy"); } catch (_) {}
  t.remove();
  return ok;
}

function addressRow(label, url, help) {
  const row = el("div", { class: "set-row" }), head = el("div", { class: "set-head" });
  const link = el("a", { href: url, class: "addr" }, url);
  const copy = el("button", { type: "button", class: "btn quiet" }, "Copy");
  copy.addEventListener("click", async () => {
    copy.textContent = (await copyText(url)) ? "Copied" : "Copy failed";
    setTimeout(() => { copy.textContent = "Copy"; }, 2000);
  });
  head.append(el("span", { class: "name" }, label));
  const line = el("div", { class: "lock-row" });
  line.append(link, copy);
  row.append(head, line, el("p", { class: "help" }, help));
  return row;
}

let lastAccess = null;
function renderAccess(a) {
  lastAccess = a;
  const form = document.getElementById("settings-form");
  if (!form || form.querySelector(".access")) return;
  const card = el("section", { class: "card set-group access" });
  card.append(el("h2", {}, "Open Cerberus on your phone"));
  if (a.lan) card.append(addressRow("On the van's network", a.lan, "From a phone or laptop on the van's WiFi."));
  card.append(el("p", { class: "help" }, "Away from the van: remote access comes with a Cerberus Cloud subscription. Or bring your own VPN; that is set up outside Cerberus."));
  // Support access (Core #48), without the support tailnet's address (Core #52).
  const sup = a.support;
  if (sup && sup.on) {
    const row = el("div", { class: "set-row support-on" });
    const head = el("div", { class: "set-head" });
    head.append(el("span", { class: "name" }, "Support access: on"));
    row.append(head);
    row.append(el("p", {}, `${sup.provider || "Your support provider"} can reach this box for support.`));
    row.append(el("p", { class: "help" }, (sup.contact ? `To end it, contact ${sup.contact}. ` : "") + sup.end));
    card.append(row);
  }
  if (card.children.length > 1) form.prepend(card);
}

// ------------------------------------------------------------ Bluetooth devices

const ROLE_LABEL = { pack: "Battery pack", acr: "ACR", sensor: "Temperature sensor" };

function renderBluetooth(signedIn) {
  if (!signedIn) return;
  const form = document.getElementById("settings-form");
  const card = el("section", { class: "card set-group bt" });
  card.append(el("h2", {}, "Find Bluetooth devices"),
    el("p", { class: "help" }, "Looks for Lithionics batteries and the ACR, and for Bluetooth thermometers (Govee, Xiaomi, SwitchBot, BTHome and others). Takes up to a minute. Devices Cerberus is already connected to don't show up, since they stop advertising; the Bluetooth settings above list those."));
  const go = el("button", { type: "button", class: "btn quiet" }, "Scan");
  const msg = el("div", { class: "msg", role: "status" });
  const results = el("div", { class: "bt-results" });
  const row = el("div", { class: "lock-row" });
  row.append(go);
  card.append(row, msg, results);
  go.addEventListener("click", async () => {
    go.disabled = true; results.replaceChildren();
    msg.className = "msg"; msg.textContent = "Scanning… (up to a minute)";
    try {
      const r = await postJSON("/setup/ble/scan", {});
      msg.textContent = r.found.length ? `Found ${r.found.length} device${r.found.length > 1 ? "s" : ""}.` : "Nothing new found nearby.";
      showBluetooth(results, r);
    } catch (err) { msg.className = "msg err"; msg.textContent = err.message; }
    go.disabled = false;
  });
  form.append(card);
}

function showBluetooth(box, r) {
  const packs = (r.proposals["ble.pack_addresses"] || {}).value || {};
  const numberOf = Object.fromEntries(Object.entries(packs).map(([n, a]) => [a, n]));
  const cabin = Object.keys((r.proposals["ble.cabin_sensors"] || {}).value || {})[0];
  const picks = [];
  for (const f of r.found) {
    const id = `bt-${f.address}`;
    const pick = el("input", { type: "checkbox", id });
    pick.checked = f.role !== "sensor" || f.address === cabin;
    const label = el("label", { class: "prop", for: id });
    const text = el("span", {});
    const what = f.role === "pack" && numberOf[f.address] ? `Battery pack ${numberOf[f.address]}` : ROLE_LABEL[f.role] || f.role;
    text.append(el("b", {}, `${what}: `), document.createTextNode(`${f.name || "(no name)"}${f.detail ? " · " + f.detail : ""}`),
      el("br"), el("span", { class: "help" }, `${f.address}${f.rssi != null ? ` · signal ${f.rssi} dBm` : ""}`));
    label.append(pick, text);
    box.append(label);
    let name = null;
    if (f.role === "sensor") {
      name = el("input", { type: "text", class: "bt-name", "aria-label": "Sensor name", placeholder: "Name: cabin, fridge, outside…" });
      if (f.address === cabin) name.value = "cabin";
      box.append(name);
    }
    picks.push({ f, pick, name });
  }
  if (!picks.length) return;
  const use = el("button", { type: "button", class: "btn" }, "Use selected");
  const msg = el("div", { class: "msg", role: "status" });
  use.addEventListener("click", () => {
    const chosen = picks.filter((p) => p.pick.checked);
    const changes = { "ble.enabled": true };
    const pk = chosen.filter((p) => p.f.role === "pack");
    if (pk.length) changes["ble.pack_addresses"] = Object.fromEntries(pk.map((p, i) => [numberOf[p.f.address] || String(i + 1), p.f.address]));
    const acr = chosen.find((p) => p.f.role === "acr");
    if (acr) changes["ble.acr_address"] = acr.f.address;
    const sensors = chosen.filter((p) => p.f.role === "sensor");
    if (sensors.some((p) => !p.name.value.trim())) { msg.className = "msg err"; msg.textContent = "Give each selected sensor a name (cabin, fridge, outside…)."; return; }
    if (sensors.length) changes["ble.cabin_sensors"] = Object.fromEntries(sensors.map((p) => [p.f.address, p.name.value.trim()]));
    saveChanges(changes, msg);
  });
  const actions = el("div", { class: "actions" });
  actions.append(use, msg);
  box.append(actions);
}

// ------------------------------------------------------------ Phone location
// Opt-in per phone (localStorage): while the app is open, send this phone's
// position; the box uses it for the van's only while the phone is with the van
// (cerberus.phonefix). Browsers share location only on HTTPS or localhost.

const PHONE_KEY = "cerberus.phoneLocation";
const PHONE_SEND_S = 120, PHONE_MOVE_M = 250;
const phone = { watch: null, last: null, result: null };

function phoneOn() { try { return localStorage.getItem(PHONE_KEY) === "on"; } catch (_) { return false; } }
function setPhoneOn(on) { try { localStorage.setItem(PHONE_KEY, on ? "on" : "off"); } catch (_) {} }
function phoneCapable() { return window.isSecureContext && "geolocation" in navigator; }

function metres(a, b) {
  const r = Math.PI / 180, x = (b.lon - a.lon) * r * Math.cos(((a.lat + b.lat) / 2) * r), y = (b.lat - a.lat) * r;
  return Math.sqrt(x * x + y * y) * 6371000;
}

async function sendPhoneFix(pos) {
  const fix = { lat: pos.coords.latitude, lon: pos.coords.longitude, accuracy_m: pos.coords.accuracy, ts_ms: pos.timestamp };
  const due = !phone.last || (Date.now() - phone.last.at) / 1000 >= PHONE_SEND_S || metres(phone.last, fix) >= PHONE_MOVE_M;
  if (!due) return;
  phone.last = { ...fix, at: Date.now() };
  try {
    phone.result = { ...(await postJSON("/location/phone", fix)), at: Date.now() };
  } catch (err) {
    phone.result = { accepted: false, reason: err.message, at: Date.now() };
    if (/PIN|401/.test(err.message)) stopPhone();
  }
  const line = document.getElementById("phone-status");
  if (line) phoneStatus(line);
}

function startPhone() {
  if (phone.watch !== null || !phoneOn() || !phoneCapable() || !token()) return;
  phone.watch = navigator.geolocation.watchPosition(sendPhoneFix, (err) => {
    phone.result = { accepted: false, reason: err.code === 1 ? "Location permission was refused for this site." : `No position: ${err.message}`, at: Date.now() };
    const line = document.getElementById("phone-status");
    if (line) phoneStatus(line);
  }, { enableHighAccuracy: false, maximumAge: 60000, timeout: 30000 });
}
function stopPhone() {
  if (phone.watch !== null) navigator.geolocation.clearWatch(phone.watch);
  phone.watch = null;
}

function phoneStatus(line) {
  const r = phone.result;
  if (!phoneOn()) return statusLine(line, "none", "Off on this phone.");
  if (!r) return statusLine(line, "none", "Waiting for this phone's position…");
  statusLine(line, r.accepted ? "good" : "info", `${r.reason} (${ago(Math.round(r.at / 1000), Math.round(Date.now() / 1000))})`);
}

function renderPhone(signedIn) {
  const form = document.getElementById("settings-form");
  const card = el("section", { class: "card set-group" });
  card.append(el("h2", {}, "This phone's location"),
    el("p", { class: "help" }, "For vans without GPS on the Cerbo: while Cerberus is open on this phone, it sends the phone's position, and the van uses it for the weather when the phone is with the van (on the van's network, or while driving). Positions stay on the box."));
  if (!phoneCapable()) {
    card.append(el("p", { class: "help" }, "This browser shares location only over HTTPS. Open Cerberus through Cerberus Cloud, or on the box at http://localhost:8088."));
  } else if (!signedIn) {
    card.append(el("p", { class: "help" }, "Sign in above to turn it on."));
  } else {
    const id = "phone-on";
    const box = el("input", { type: "checkbox", id });
    box.checked = phoneOn();
    const label = el("label", { class: "prop", for: id });
    label.append(box, el("span", {}, "Use this phone's location for the van"));
    const line = el("div", { class: "detected", id: "phone-status" });
    box.addEventListener("change", () => {
      setPhoneOn(box.checked);
      phone.last = null; phone.result = null;
      if (box.checked) startPhone(); else stopPhone();
      phoneStatus(line);
    });
    phoneStatus(line);
    card.append(label, line);
  }
  form.append(card);
}

// ------------------------------------------------------------ Victron settings files

const VICTRON_KINDS = { vebus: "Inverter/charger", solarcharger: "Solar charger" };

function renderVictron(signedIn) {
  const form = document.getElementById("settings-form");
  const card = el("section", { class: "card set-group victron" });
  card.append(el("h2", {}, "Victron settings files"),
    el("p", { class: "help" }, "In VictronConnect, open a device, then ⋮ > Save settings to file, and import the .vcsf here. Cerberus keeps each file as a backup, shows what changed since the previous one, and checks it against what the Cerbo reports now. VE.Configure files (.rvsc) can't be read."));
  const msg = el("div", { class: "msg", role: "status" });
  const list = el("div", { class: "victron-list" });
  if (signedIn) {
    const pick = el("input", { type: "file", accept: ".vcsf", id: "vcsf-file", class: "sr" });
    const choose = el("label", { for: "vcsf-file", class: "btn quiet" }, "Import a .vcsf file");
    const row = el("div", { class: "lock-row" });
    row.append(pick, choose);
    card.append(row);
    pick.addEventListener("change", async () => {
      const file = pick.files[0];
      if (!file) return;
      msg.className = "msg"; msg.textContent = `Importing ${file.name}…`;
      try {
        const bytes = new Uint8Array(await file.arrayBuffer());
        let bin = "";
        for (const b of bytes) bin += String.fromCharCode(b);
        await postJSON("/victron/import", { name: file.name, data: btoa(bin) });
        msg.textContent = `Imported ${file.name}.`;
        await loadVictron(list, signedIn);
      } catch (err) { msg.className = "msg err"; msg.textContent = err.message; }
      pick.value = "";
    });
  } else {
    card.append(el("p", { class: "help" }, "Sign in above to import a file."));
  }
  card.append(msg, list);
  form.append(card);
  loadVictron(list, signedIn);
}

// ------------------------------------------------------------ Support file (Core #44)

// One file the owner emails to support: status, health, findings, events, box health, settings and
// logs, with secrets removed (cerberus.supportfile). Position only when ticked. Shows what's inside first.
function renderSupport(signedIn) {
  const form = document.getElementById("settings-form");
  if (!form || form.querySelector(".support")) return;
  const card = el("section", { class: "card set-group support" });
  card.append(el("h2", {}, "Support"),
    el("p", { class: "help" }, "Download one file to email to support when they can't reach this box. It says what Cerberus has stored, so it works with the Cerbo offline. Passwords, the PIN, tokens and keys are never in it."));
  if (!signedIn) {
    card.append(el("p", { class: "help" }, "Sign in above to make a support file."));
    form.append(card);
    return;
  }
  const tick = el("input", { type: "checkbox", id: "support-position" });
  const tickRow = el("label", { class: "support-tick", for: "support-position" });
  tickRow.append(tick, document.createTextNode(" Include the van's position"));
  const btn = el("button", { type: "button", class: "btn" }, "Download support file");
  const msg = el("div", { class: "msg", role: "status" });
  const inside = el("div", { class: "support-inside" });
  card.append(tickRow, el("div", { class: "lock-row" }), inside, msg);
  card.querySelector(".lock-row").append(btn);
  const q = () => (tick.checked ? "?position=1" : "");
  async function showInside() {
    try {
      const p = await getJSON("/support/preview" + q());
      const list = el("ul", {});
      for (const s of p.sections) list.append(el("li", {}, `${s.name}: ${s.what}`));
      const never = el("p", { class: "help" }, `Never included: ${p.never.join("; ")}. ` +
        (p.position_included ? "Position: included." : "Position: left out."));
      const details = el("details", {});
      details.append(el("summary", {}, "Preview the settings, as they'll be sent"),
        el("pre", { class: "payload" }, `# config.yaml\n${p.config["config.yaml"]}\n# setup.yaml\n${p.config["setup.yaml"]}`));
      inside.replaceChildren(el("h3", {}, "What's inside"), list, never, details);
    } catch (err) { inside.replaceChildren(el("p", { class: "empty" }, `Couldn't load the preview: ${err.message}`)); }
  }
  tick.addEventListener("change", showInside);
  btn.addEventListener("click", async () => {
    msg.className = "msg"; msg.textContent = "Making the support file…";
    btn.disabled = true;
    try {
      const t = token();
      const r = await fetch(API + "/support/file" + q(), { cache: "no-store", headers: t ? { Authorization: `Bearer ${t}` } : {} });
      if (!r.ok) { let e = {}; try { e = await r.json(); } catch (_) {} throw new Error(e.error || `HTTP ${r.status}`); }
      const name = (/filename="([^"]+)"/.exec(r.headers.get("Content-Disposition") || "") || [])[1] || "cerberus-support.zip";
      const url = URL.createObjectURL(await r.blob());
      const a = el("a", { href: url, download: name });
      document.body.append(a); a.click(); a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 60000);
      msg.textContent = `Downloaded ${name}. Attach it to an email to support.`;
    } catch (err) { msg.className = "msg err"; msg.textContent = err.message; }
    btn.disabled = false;
  });
  form.append(card);
  showInside();
}

async function loadVictron(box, signedIn) {
  try { showVictron(box, await getJSON("/victron/imports"), signedIn); }
  catch (err) { box.replaceChildren(el("p", { class: "empty" }, `Couldn't load imported files: ${err.message}`)); }
}

function victronTable(head, rows) {
  const t = el("table");
  const hr = el("tr");
  head.forEach((h) => hr.append(el("th", {}, h)));
  t.append(hr);
  for (const r of rows) {
    const tr = el("tr");
    r.forEach((c) => tr.append(el("td", {}, c)));
    t.append(tr);
  }
  return t;
}

function showVictron(box, d, signedIn) {
  box.replaceChildren();
  if (!d.devices.length) { box.append(el("p", { class: "empty" }, "No files imported yet.")); return; }
  for (const dev of d.devices) {
    const latest = dev.imports[0];
    const sec = el("div", { class: "victron-device" });
    const title = `${VICTRON_KINDS[dev.kind] || "Device"}${latest.serial ? ` · ${latest.serial}` : ""}${latest.firmware ? ` · firmware v${latest.firmware}` : ""}`;
    sec.append(el("h3", {}, title),
      el("p", { class: "help" }, `Latest file: ${latest.name}, imported ${dayTime(latest.ts)}${latest.app ? ` (saved by ${latest.app})` : ""}.`));

    const prev = dev.imports[1];
    if (latest.changes && latest.changes.length) {
      sec.append(el("h4", {}, `Changed since ${prev.name} (${dayOnly(prev.ts)})`),
        victronTable(["Setting", "Before", "After"], latest.changes.map((c) => [c.name, c.old_text, c.new_text])));
    } else if (latest.changes) {
      sec.append(el("p", { class: "help" }, `No settings changed since ${prev.name} (${dayOnly(prev.ts)}).`));
    }

    const off = dev.live_check.filter((c) => !c.match);
    if (dev.live_check.length) {
      if (off.length) {
        sec.append(el("h4", {}, "Different on the device now"),
          el("p", { class: "help" }, "The Cerbo reports these differently from the file: the device was changed after the file was saved, or the file is from another device."),
          victronTable(["Setting", "In the file", "Now"], off.map((c) => [c.name, c.file_text, c.live_text])));
      } else {
        sec.append(el("p", { class: "help" }, `The ${dev.live_check.length} settings the Cerbo also reports match the file.`));
      }
    }

    const all = el("details");
    all.append(el("summary", {}, `All ${dev.settings.length} settings in the latest file`),
      victronTable(["Setting", "Value"], dev.settings.map((s) => [s.name, s.text])));
    sec.append(all);

    if (dev.imports.length > 1 || signedIn) {
      const hist = el("details");
      hist.append(el("summary", {}, `Imported files (${dev.imports.length})`));
      const ul = el("ul", { class: "events" });
      for (const imp of dev.imports) {
        const li = el("li");
        const what = el("span", { class: "what" }, imp.readable
          ? `${imp.name}${imp.changes ? ` · ${imp.changes.length} change${imp.changes.length === 1 ? "" : "s"}` : " · first file"}`
          : `${imp.name} · can't be read`);
        li.append(el("span", { class: "when" }, dayTime(imp.ts)), what);
        if (signedIn) {
          const del = el("button", { type: "button", class: "table-toggle" }, "Delete");
          del.addEventListener("click", async () => {
            del.disabled = true;
            try { await postJSON("/victron/import/delete", { id: imp.id }); await loadVictron(box, signedIn); }
            catch (err) { del.disabled = false; what.textContent += ` (${err.message})`; }
          });
          li.append(del);
        }
        ul.append(li);
      }
      hist.append(ul);
      sec.append(hist);
    }
    box.append(sec);
  }
}

function renderConnection(conn, signedIn) {
  if (!conn) return;
  const form = document.getElementById("settings-form");
  const card = el("section", { class: "card set-group" });
  card.append(el("h2", {}, "Cerbo connection"));
  const row = el("div", { class: "set-row" }), head = el("div", { class: "set-head" });
  head.append(el("span", { class: "name" }, "Cerbo"), el("span", { class: "val" }, conn.portal_id));
  row.append(head, el("p", { class: "help" }, `Addresses tried in order: ${conn.hosts.join(", ")}. Password ${conn.password_set ? "stored in .env" : "not set"}.`));
  card.append(row);
  if (signedIn) {
    const r2 = el("div", { class: "set-row" });
    r2.append(el("span", { class: "name" }, "Change the Cerbo password"),
      el("p", { class: "help" }, "After changing it on the GX. Checked on the Cerbo before it's saved."));
    const lr = el("div", { class: "lock-row" });
    const pw = el("input", { type: "password", autocomplete: "off", "aria-label": "New Cerbo password", placeholder: "New password" });
    const go = el("button", { type: "button", class: "btn quiet" }, "Check and save");
    const msg = el("div", { class: "msg", role: "status" });
    go.addEventListener("click", async () => {
      msg.className = "msg"; msg.textContent = "Checking on the Cerbo…";
      try {
        await postJSON("/setup/password", { password: pw.value });
        pw.value = ""; msg.textContent = "Saved. Cerberus is restarting to use it.";
      } catch (err) { msg.className = "msg err"; msg.textContent = err.message; }
    });
    lr.append(pw, go);
    r2.append(lr, msg);
    card.append(r2);
  }
  form.append(card);
}

// ---------------------------------------------------------------- History

function renderHistory(h) {
  state.tz = h.tz || state.tz;
  state.unit = h.temp_unit || state.unit;
  const holder = document.getElementById("charts");
  holder.replaceChildren();
  // "All" starts at the oldest sample of any series; other ranges at their cutoff.
  const firsts = [h.bank, h.solar_w, h.ac_w, h.cabin_f, h.outside_f].filter((r) => r.length).map((r) => r[0][0]);
  const t0 = h.since > 0 ? h.since : (firsts.length ? Math.min(...firsts) : h.now - 86400);
  const common = { t0, now: h.now, bucket: h.bucket_s };
  const when = (t) => (h.bucket_s >= 86400 ? dayOnly(t) : dayTime(t));
  const col = (rows, k) => rows.map((r) => [r[0], r[k]]);

  const defs = [
    { id: "bank-charge", title: "Bank charge", sub: "State of charge, %", pts: col(h.bank, 1), unit: "%", d: 0 },
    { id: "bank-voltage", title: "Bank voltage", sub: "Volts, mean of packs", pts: col(h.bank, 2), unit: " V", d: 2 },
    { id: "net-current", title: "Net current", sub: "Amps into (+) or out of (−) the bank", pts: col(h.bank, 3), unit: " A", d: 1, zero: true },
    { id: "solar-power", title: "Solar power", sub: "Watts from the array", pts: h.solar_w, unit: " W", d: 0, zero: true },
    { id: "ac-load", title: "AC load", sub: "Watts on the inverter output", pts: h.ac_w, unit: " W", d: 0, zero: true },
    { id: "dc-loads", title: "DC loads", sub: "Watts, worked out; engine-running times left out", pts: h.dc_w || [], unit: " W", d: 0, zero: true },
  ];
  for (const c of defs) {
    const { card, box, tableWrap } = chartCard(c.title, c.sub);
    card.id = `chart-${c.id}`;
    holder.append(card);
    lineChart(box, [{ name: c.title, color: "--series-1", pts: c.pts }], { ...common, unit: c.unit, decimals: c.d, zero: c.zero, label: c.title });
    fillTable(tableWrap, ["Time", c.title], c.pts.map(([t, v]) => [when(t), `${fmtNum(v, c.d)}${c.unit}`]));
  }

  const temps = [{ name: "Cabin", color: "--series-1", pts: airPts(h.cabin_f) }, { name: "Outside", color: "--series-2", pts: airPts(h.outside_f) }];
  const tc = chartCard("Temperature", `°${state.unit}, cabin sensor and outside forecast`, temps);
  tc.card.id = "chart-temperature";
  holder.append(tc.card);
  lineChart(tc.box, temps, { ...common, unit: `°${state.unit}`, decimals: 0, label: "Temperature" });
  const outside = new Map(h.outside_f.map((p) => [p[0], p[1]]));
  const ts = [...new Set([...h.cabin_f.map((p) => p[0]), ...h.outside_f.map((p) => p[0])])].sort((a, b) => a - b);
  const cabin = new Map(h.cabin_f.map((p) => [p[0], p[1]]));
  fillTable(tc.tableWrap, ["Time", "Cabin", "Outside"], ts.map((t) => [when(t), fmtTempF(cabin.get(t)), fmtTempF(outside.get(t))]));

  if (h.range !== "24h") {
    const yc = chartCard("Daily solar yield", "kWh per day");
    holder.append(yc.card);
    barChart(yc.box, h.daily_yield_kwh, { label: "Daily solar yield" });
    fillTable(yc.tableWrap, ["Day", "Yield"], h.daily_yield_kwh.map(([d, v]) => [d, `${fmtNum(v, 2)} kWh`]));
  }
  // Arrived from a Now tile: bring its chart into view, once.
  const focus = state.focusChart && document.getElementById(`chart-${state.focusChart}`);
  state.focusChart = null;
  if (focus) {
    focus.scrollIntoView({ block: "start" });
    focus.classList.add("focused");
    setTimeout(() => focus.classList.remove("focused"), 1600);
  }
}

async function loadHistory() {
  document.querySelectorAll("#charts .chart").forEach((c) => c.classList.add("loading"));
  try {
    state.lastHistory = await getJSON(`/history?range=${encodeURIComponent(state.range)}`);
    renderHistory(state.lastHistory);
  } catch (err) { console.error(err); }
}

// ---------------------------------------------------------------- theme

// Auto follows the OS; Dark and Light stamp data-theme on <html>, which the
// stylesheet honours both ways. The choice is a per-device convenience, so
// it lives in localStorage and the page works without it.
const THEMES = ["auto", "dark", "light"];
const THEME_KEY = "cerberus.theme";
function themeIcon(mode) {
  const s = svg("svg", { width: 12, height: 12, viewBox: "0 0 12 12", "aria-hidden": "true" });
  if (mode === "dark") s.append(svg("path", { d: "M8.5 1.5A5 5 0 1 0 10.5 8 4 4 0 0 1 8.5 1.5z", fill: "currentColor" }));
  else if (mode === "light") {
    s.append(svg("circle", { cx: 6, cy: 6, r: 2.4, fill: "currentColor" }));
    for (let k = 0; k < 8; k++) {
      const a = k * Math.PI / 4;
      s.append(svg("line", { x1: 6 + 3.6 * Math.cos(a), y1: 6 + 3.6 * Math.sin(a), x2: 6 + 5 * Math.cos(a), y2: 6 + 5 * Math.sin(a), stroke: "currentColor", "stroke-width": 1.2, "stroke-linecap": "round" }));
    }
  } else {
    s.append(svg("circle", { cx: 6, cy: 6, r: 5, fill: "none", stroke: "currentColor", "stroke-width": 1.2 }),
             svg("path", { d: "M6 1a5 5 0 0 1 0 10z", fill: "currentColor" }));
  }
  return s;
}
function readTheme() {
  try { const t = localStorage.getItem(THEME_KEY); return THEMES.includes(t) ? t : "auto"; }
  catch (_) { return "auto"; }
}
function applyTheme(mode) {
  if (mode === "auto") delete document.documentElement.dataset.theme;
  else document.documentElement.dataset.theme = mode;
  try { if (mode === "auto") localStorage.removeItem(THEME_KEY); else localStorage.setItem(THEME_KEY, mode); }
  catch (_) { /* private window: the choice just lasts this visit */ }
  const btn = document.getElementById("theme");
  const label = { auto: "Auto", dark: "Dark", light: "Light" }[mode];
  btn.replaceChildren(themeIcon(mode), document.createTextNode(label));
  btn.setAttribute("aria-label", `Theme: ${label}. Change theme`);
}
let theme = readTheme();
document.getElementById("theme").addEventListener("click", () => {
  theme = THEMES[(THEMES.indexOf(theme) + 1) % THEMES.length];
  applyTheme(theme);
});

// ---------------------------------------------------------------- shell

function setView(view) {
  state.view = view;
  for (const v of VIEWS) document.getElementById(`view-${v}`).hidden = v !== view;
  document.querySelectorAll("nav a").forEach((a) => {
    if (a.dataset.view === view) a.setAttribute("aria-current", "page");
    else a.removeAttribute("aria-current");
  });
  clearInterval(state.histTimer);
  if (view === "history") { loadHistory(); state.histTimer = setInterval(loadHistory, HISTORY_POLL_MS); }
  if (view === "chassis") { loadChassis(); state.histTimer = setInterval(loadChassis, NOW_POLL_MS); }
  if (view === "findings") { loadFindings(); state.histTimer = setInterval(loadFindings, HISTORY_POLL_MS); }
  if (view === "health") { loadHealth(); state.histTimer = setInterval(loadHealth, HISTORY_POLL_MS); }
  if (view === "settings") loadSettings();          // no polling: it would wipe edits
}

document.querySelectorAll(".filters button").forEach((b) => {
  b.setAttribute("aria-pressed", String(b.dataset.range === state.range));
  b.addEventListener("click", () => {
    state.range = b.dataset.range;
    document.querySelectorAll(".filters button").forEach((x) => x.setAttribute("aria-pressed", String(x === b)));
    loadHistory();
  });
});
const VIEWS = ["now", "chassis", "findings", "history", "health", "settings"];
const viewFromHash = () => (VIEWS.includes(location.hash.slice(1)) ? location.hash.slice(1) : "now");
window.addEventListener("hashchange", () => setView(viewFromHash()));
let resizeTimer;
window.addEventListener("resize", () => {
  clearTimeout(resizeTimer);
  resizeTimer = setTimeout(() => { if (state.view === "history" && state.lastHistory) renderHistory(state.lastHistory); }, 150);
});

// AGPL-3.0 section 13: offer the source to everyone using this UI.
getJSON("/about").then((a) => {
  if (!a.source_url) return;
  const f = document.getElementById("about");
  f.replaceChildren(document.createTextNode("Cerberus is free software under the AGPL-3.0. "),
    el("a", { href: a.source_url, target: "_blank", rel: "noopener noreferrer" }, "Source code"));
}).catch(() => {});

// Where am I? Through a cloud relay: a bar with the way back. Otherwise a tag in the band.
getJSON("/context").then((c) => {
  const tag = document.getElementById("where");
  const words = { box: "IN THE VAN", lan: "IN THE VAN", tailscale: "REMOTE · TAILSCALE", relay: "VIA CERBERUS CLOUD" };
  tag.textContent = words[c.via] || "";
  tag.hidden = !tag.textContent;
  if (c.via !== "relay") return;
  const bar = document.getElementById("relaybar");
  const where = el("span", {}, `${c.place ? c.place + "'s box" : "This van's box"}, through Cerberus Cloud. Settings still need the box's PIN.`);
  bar.replaceChildren(el("div", { class: "in" }, ""));
  const inner = bar.firstChild;
  if (c.return_url) inner.append(el("a", { href: c.return_url }, "← Back to Cerberus Cloud"));
  inner.append(where);
  bar.hidden = false;
}).catch(() => {});

applyTheme(theme);
renderSigninButton();
getJSON("/about").then((a) => { pinIsSet = a.pin_set !== false; }).catch(() => {});
document.getElementById("signin-btn").addEventListener("click", async () => {
  if (!token()) return openSignin();
  try { await postJSON("/auth/logout", {}); } catch (_) {}
  setToken(null); stopPhone(); refreshView();
});
document.getElementById("signin-cancel").addEventListener("click", closeSignin);
document.getElementById("signin-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const msg = document.getElementById("signin-msg");
  msg.className = "msg"; msg.textContent = "";
  try {
    const r = await postJSON("/auth/login", { pin: document.getElementById("signin-pin").value });
    setToken(r.token); closeSignin(); startPhone(); refreshView();
  } catch (err) { msg.className = "msg err"; msg.textContent = err.message; }
});
setView(viewFromHash());
getJSON("/about").then((a) => { if (a.set_up === false && state.view === "now") location.hash = "#settings"; }).catch(() => {});
startPhone();
pollNow();
state.nowTimer = setInterval(pollNow, NOW_POLL_MS);

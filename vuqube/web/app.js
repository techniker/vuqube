// The console: state from the WebSocket, commands over HTTP, one section per view.
// Text from the dish and the API only ever becomes text nodes, never markup.
import { arcPick, drawArc, drawRing, drawTrace, mod, ringPick } from "./instruments.js";
import { Heatmap, RAMP_NAMES } from "./heatmap.js";
import { satellitesView } from "./satellites.js";
import { imuView } from "./imu.js";
import { placingView } from "./placing.js";
import { sceneView } from "./scene.js";

const $ = (id) => document.getElementById(id);
const VIEWS = ["operate", "scan", "satellites", "scene", "placing", "imu", "receiver", "config", "service"];
const COAST = "The dish coasts about 4 deg before it holds.";
const TRACE_SPAN = 180; // s
const S = {
  snap: null, config: {}, schema: null, restart: [], online: false, lostAt: null, clock: 0,
  frame: "dish", view: "operate", trace: [], traceX: null, drawn: {},
  scans: [], progress: null, scan: null, points: [], evaluation: null, plan: null, imu: null, socket: null,
};

/** An element with properties and children; strings become text. */
function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [name, value] of Object.entries(props)) {
    if (name.startsWith("on")) node.addEventListener(name.slice(2), value);
    else if (name in node) node[name] = value;
    else node.setAttribute(name, value);
  }
  node.append(...children.filter((c) => c !== null && c !== undefined).map((c) => (c instanceof Node ? c : String(c))));
  return node;
}
/** Change text only when it differs, so that nothing repaints for no reason. */
const put = (node, text) => { if (node.textContent !== String(text)) node.textContent = text; };
const now = () => Date.now() / 1000 + S.clock;
const time = (ts) => new Date(ts * 1000).toLocaleTimeString("en-GB");
const stamp = (ts) => new Date(ts * 1000).toLocaleString("en-GB", { dateStyle: "short", timeStyle: "short" });
function duration(s) {
  if (s === null || s === undefined) return "--";
  s = Math.round(s);
  if (s < 90) return `${s} s`;
  const m = Math.round(s / 60);
  return m < 90 ? `${m} min` : `${Math.floor(m / 60)} h ${m % 60} min`;
}
const sentence = (text) => text ? text[0].toUpperCase() + text.slice(1) + (/[.!?]$/.test(text) ? "" : ".") : "";

// Talking to the service

class ApiError extends Error {
  constructor(status, body) {
    super(body.message || `the service answered ${status}`);
    this.status = status;
    this.body = body;
  }
}

async function api(method, path, body, timeout = 75000) {
  let response, text;
  try {
    response = await fetch("/api/" + path, {
      method, credentials: "same-origin", signal: AbortSignal.timeout(timeout),
      headers: method === "GET" ? {} : { "Content-Type": "application/json" },
      body: method === "GET" ? undefined : JSON.stringify(body || {}),
    });
    text = await response.text();
  } catch (error) {
    throw new ApiError(0, { message: error.name === "TimeoutError"
      ? "the service did not answer in time" : "the service cannot be reached" });
  }
  const json = (response.headers.get("Content-Type") || "").includes("json");
  const data = json ? JSON.parse(text) : text;
  if (response.ok) {
    // The header has whole seconds only, so small differences are left alone.
    const off = (Date.parse(response.headers.get("Date")) - Date.now()) / 1000;
    if (Number.isFinite(off)) S.clock = Math.abs(off) > 3 ? off : 0;
    return data;
  }
  if (response.status === 401 && path !== "login") showLogin();
  throw new ApiError(response.status, json ? data : {});
}

function say(out, text, kind = "") {
  put(out, text);
  out.className = "msg " + kind;
}

/** Run a command and report on it next to its button. Undefined if it failed. */
async function run(out, button, work, done = "") {
  if (button) button.disabled = true;
  say(out, "Sending", "wait");
  try {
    const result = await work();
    say(out, typeof done === "function" ? done(result) : done);
    return result;
  } catch (error) {
    say(out, sentence(error.message), "err");
    return undefined;
  } finally {
    if (button) button.disabled = false;
  }
}

/** A button that acts on the second press within 4 seconds. */
function confirmButton(button, question, act) {
  const label = button.textContent;
  let timer = null;
  const reset = () => { clearTimeout(timer); timer = null; button.textContent = label; };
  button.addEventListener("click", () => {
    if (timer) { reset(); act(); return; }
    button.textContent = question;
    timer = setTimeout(reset, 4000);
  });
}

let retry = 500;
function connect() {
  const socket = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/api/ws`);
  S.socket = socket;
  socket.onmessage = (message) => {
    const { type, data } = JSON.parse(message.data);
    if (type === "snapshot") {
      const fresh = !S.online;
      S.online = true;
      S.snap = data;
      retry = 500;
      if (fresh) { loadConfig(); loadScans(); satellites.load(); imu.load(); if (S.view === "scan") loadPlan(); }
      sample(data);
      render();
    } else if (type === "log") {
      for (const [box, entries] of [[$("events"), data.events], [$("console"), data.console]]) {
        box.replaceChildren();
        entries.forEach((entry) => logLine(box, entry));
      }
    } else if (type === "event") logLine($("events"), data);
    else if (type === "console") logLine($("console"), data);
    else if (type === "scan") onScan(data);
    else if (type === "tv") { satellites.takeLock(data); if (data.state === "locked" && S.view === "satellites") imu.refresh(); }
    else if (type === "track") satellites.takeTrack(data);
    else if (type === "imu") imu.take(data);
  };
  socket.onclose = () => { lost(); setTimeout(begin, retry); };
}
function lost() {
  if (S.online || !S.lostAt) S.lostAt = Date.now() / 1000;
  S.online = false;
  render();
}
/** Ask over HTTP first: a refused socket does not say whether to sign in again. */
async function begin() {
  try {
    S.snap = await api("GET", "status", null, 8000);
    connect();
  } catch (error) {
    lost();
    if (error.status === 401) return; // signing in starts it again
    retry = Math.min(retry * 1.6, 8000);
    setTimeout(begin, retry);
  }
}

function showLogin() {
  if (!$("login").hidden) return;
  $("login").hidden = false;
  $("login").querySelector("input").focus();
}
$("login").querySelector("form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.target;
  const ok = await run(form.querySelector(".msg"), form.querySelector("button"),
    () => api("POST", "login", { token: form.elements.token.value.trim() }));
  if (!ok) return;
  form.reset();
  $("login").hidden = true;
  begin();
});

const MARKS = { tx: "> ", rx: "  ", warning: "Warning: ", fault: "Fault: " };
function logLine(box, entry) {
  const stay = box.scrollHeight - box.scrollTop - box.clientHeight < 40;
  box.append(el("div", { className: entry.kind }, el("time", {}, time(entry.ts)), (MARKS[entry.kind] || "") + entry.text));
  while (box.childElementCount > 500) box.firstChild.remove();
  if (stay) box.scrollTop = box.scrollHeight;
}

// STOP

let stops = 0;
async function stop() {
  const number = ++stops;
  $("stop").classList.add("sent");
  $("stop-result").hidden = false;
  say($("goto").querySelector(".msg"), ""); // "Moving to" no longer holds
  put($("stop-text"), `STOP sent. ${COAST}`);
  let text;
  try {
    const { held, unconfirmed, message } = await api("POST", "stop", {}, 30000);
    const moved = Object.keys({ ...held, ...unconfirmed }).length > 0;
    text = `STOP: ${sentence(message)}${moved ? " " + COAST : ""}`;
  } catch (error) {
    text = error.status === 401
      ? "STOP WAS REFUSED: you are not signed in. Sign in and press STOP again, or cut the power of the dish."
      : `STOP WAS NOT CONFIRMED: ${sentence(error.message)} If the dish still moves, cut its power.`;
  }
  if (number !== stops) return; // a later press reports instead
  put($("stop-text"), text);
  $("stop").classList.remove("sent");
}
$("stop").addEventListener("click", stop);
window.addEventListener("keydown", (event) => {
  if (event.key !== "Escape" || event.repeat) return;
  event.preventDefault();
  stop();
}, true);
$("stop-close").addEventListener("click", () => { $("stop-result").hidden = true; });

// State on every page

// Where the motion sensor gives the direction and the site, these count, not the settings.
const SENSED = {
  "orientation.heading_offset": (d) => d.orientation?.heading_offset, "orientation.el_offset": (d) => d.orientation?.el_offset,
  "orientation.aligned": (d) => d.orientation?.quality === "calibrated" || null,
};
const PLACE = { "site.latitude": "lat", "site.longitude": "lon" };
const cfg = (key, fallback) => (S.imu?.orientation?.source === "imu" ? SENSED[key]?.(S.imu) : null) ?? S.imu?.site?.[PLACE[key]] ?? S.config[key] ?? fallback;
const offset = () => cfg("orientation.heading_offset", 0);
const limits = () => ({
  az_min: cfg("limits.az_min", 5), az_max: cfg("limits.az_max", 355),
  el_min: cfg("limits.el_min", 17), el_max: cfg("limits.el_max", 44),
});
/** The largest region of whole degrees within the limits. */
const reachable = () => {
  const l = limits();
  return { az_min: Math.ceil(l.az_min), az_max: Math.floor(l.az_max), el_min: Math.ceil(l.el_min), el_max: Math.floor(l.el_max) };
};
/** Whether compass directions are known at all. */
const directed = () => imu.pose().known;
/** An azimuth in the shown frame, null for the compass while nothing is aligned. Where the unit leans, the elevation of the dish matters: without one it is the present one. */
const shown = (az, elevation) => (S.frame === "compass" ? imu.look(az, elevation ?? S.snap?.el.value ?? 30).compass : az);
/** The offset that is right where the dish looks now, for drawings that know only one. */
const offsetHere = () => {
  const at = S.snap?.az.value, d = S.snap?.el.value;
  return typeof at === "number" && typeof d === "number" && directed() ? mod(imu.look(at, d).compass - at) : offset();
};
const POLLED = new Set(["az", "el", "rf"]);

/** Why a value cannot be taken as live, or "". */
function age(name) {
  const value = S.snap?.[name];
  if (!value || value.value === null) return "unavailable";
  const old = value.ts ? Math.max(0, now() - value.ts) : null;
  const late = POLLED.has(name) && old > 3 / cfg("telemetry.idle_hz", 1) + 0.5;
  if (S.online && value.available && !late) return "";
  return old === null ? "unavailable" : `${duration(old)} old`;
}

function reading(node, name, text, lack = "") {
  const old = lack || age(name), missing = (S.snap[name].value ?? null) === null, key = `${text}|${old}`;
  if (node.dataset.key === key) return;
  node.dataset.key = key;
  node.classList.toggle("stale", !!old);
  node.replaceChildren(missing ? "--" : text);
  if (old) node.append(el("small", {}, old));
}

/** Rewrite a list of [name, text, age] only if it changed. */
function facts(list, rows) {
  const key = JSON.stringify(rows);
  if (list.dataset.key === key) return;
  list.dataset.key = key;
  list.replaceChildren(...rows.flatMap(([name, text, old]) => [el("dt", {}, name),
    el("dd", { className: old ? "stale" : "" }, text, old ? el("small", {}, old) : null)]));
}
function fact(label, name, format) {
  const value = S.snap[name].value ?? null;
  return [label, value === null ? "--" : format(value), age(name)];
}

const fixed = (v, n = 1) => (typeof v === "number" ? v.toFixed(n) : "--");
const round = (v) => (v === null ? null : +v.toFixed(1));
const STATES = { idle: "ok", moving: "act", scanning: "act", fault: "bad", offline: "bad" };
const LINKS = { up: ["Up", "ok"], silent: ["Silent", "act"], down: ["Dish down", "bad"], lost: ["Lost", "bad"] };

function render() {
  const s = S.snap;
  document.querySelectorAll(".linklost").forEach((cover) => {
    cover.hidden = S.online || !S.lostAt;
    if (!cover.hidden) put(cover.lastElementChild, `No connection to the service for ${duration(Date.now() / 1000 - S.lostAt)}. Trying again. STOP is still sent when pressed.`);
  });
  imu.watch(SENSOR_VIEWS.includes(S.view) || S.frame === "compass");
  if (!s) return;
  const [link, color] = LINKS[S.online ? s.link : "lost"];
  put($("r-link"), link);
  $("r-link").className = color;
  // The service calls every task that controls the dish "scanning".
  const state = s.state === "scanning" && s.owner !== "scan" ? ({ tracking: "tracking", "orientation run": "orienting" }[s.owner] || "locking") : s.state;
  put($("r-state"), S.online ? state[0].toUpperCase() + state.slice(1) : "Unknown");
  $("r-state").className = S.online ? STATES[s.state] || "" : "bad";
  put($("r-az-label"), `Azimuth, ${S.frame}`);
  reading($("r-az"), "az", fixed(s.az.value === null ? null : shown(s.az.value)),
    S.frame === "compass" && !directed() ? "not aligned" : "");
  reading($("r-el"), "el", fixed(s.el.value));
  reading($("r-rf"), "rf", String(s.rf.value));

  renderAlerts(s);
  put($("hardstop"), s.hard_stop
    ? "Emergency off is configured. STOP is not safety-rated."
    : "No hard stop is configured. STOP is not safety-rated: to be sure, pull the plug.");
  ({ operate: renderOperate, scan: renderDishOnMap, satellites: satellites.render, scene: scene.render, placing: placing.render, imu: imu.render, receiver: renderReceiver, service: renderService })[S.view]?.(s);
}

const AXIS = { az: "Azimuth", el: "Elevation" };
function renderAlerts(s) {
  const stuck = Object.entries(s.unstopped), box = $("unstopped"), key = JSON.stringify([stuck, s.hard_stop]);
  if (box.dataset.key !== key) {
    box.dataset.key = key;
    box.hidden = !stuck.length;
    $("unstopped-off").hidden = !s.hard_stop;
    $("unstopped-text").replaceChildren(
      ...stuck.map(([axis, entry]) => el("p", {}, el("b", {}, AXIS[axis] || axis), ` is not stopped: ${sentence(entry.reason)}`)),
      el("p", {}, s.hard_stop ? "Use emergency off, or pull the plug of the dish."
        : "No hard stop is configured, so this page cannot do it. Pull the plug of the dish now."),
      stuck.some(([, entry]) => entry.reason.includes("in vain"))
        ? el("p", {}, "After you cut the power by hand, this warning stays until one move of that axis has arrived. Acknowledge the fault, then move the axis a few degrees.") : "");
  }
  $("fault").hidden = !s.fault;
  if (s.fault) put($("fault-text"), `${sentence(s.fault.message)} ${s.fault.blocks ? "Motion is blocked until you acknowledge." : "The dish is held there. The next move clears this message."} Since ${time(s.fault.ts)}.`);
  $("notice").hidden = !s.notice;
  if (s.notice) put($("notice"), `Notice: ${sentence(s.notice.message)} Motion waits until this ends by itself.`);
  const off = Object.values(s.off_target);
  $("off-target").hidden = !off.length;
  put($("off-target"), off.map((entry) => `${sentence(entry.message)} Nothing was stopped.`).join(" "));
  $("warnings").hidden = !s.config_warnings.length;
  put($("warnings"), `Configuration: ${s.config_warnings.join("; ")}`);
}
$("ack").addEventListener("click", async () => {
  try { await api("POST", "ack"); } catch (error) { put($("fault-text"), sentence(error.message)); }
});
$("unstopped-off").addEventListener("click", async (event) => {
  event.target.disabled = true;
  try { await api("POST", "emergency-off"); }
  catch (error) { $("unstopped-text").prepend(el("p", {}, el("b", {}, `Emergency off failed: ${sentence(error.message)} Pull the plug.`))); }
  event.target.disabled = false;
});

// OPERATE

function sample(s) {
  const last = S.trace.at(-1), v = s.rf.available ? s.rf.value : null;
  if (v === null ? !last || last.v === null : last?.t === s.rf.ts) return;
  S.trace.push({ t: v === null ? now() : s.rf.ts, v });
  while (S.trace[0].t < now() - TRACE_SPAN - 10) S.trace.shift();
  if (S.view === "operate") paintTrace();
}
function paintTrace() {
  const last = S.trace.at(-1), near = drawTrace($("trace"), S.trace, last?.t ?? now(), TRACE_SPAN, S.traceX);
  put($("trace-read"), near ? `${time(near.t)}  ${near.v} adc` : `${last?.v ?? "--"} adc`);
}
$("trace").addEventListener("pointermove", (e) => { S.traceX = e.offsetX; paintTrace(); });
$("trace").addEventListener("pointerleave", () => { S.traceX = null; paintTrace(); });

function redrawIfChanged(name, state, draw) {
  const canvas = $(name), key = JSON.stringify([state, canvas.clientWidth, canvas.clientHeight, devicePixelRatio]);
  if (S.drawn[name] === key || !canvas.clientWidth) return;
  S.drawn[name] = key;
  draw(canvas, state);
}
function renderOperate(s) {
  const l = limits(), sat = satellites.mark();
  // Without a direction the compass ring stays empty: a needle at a guess would be believed.
  redrawIfChanged("ring", S.frame === "compass" && !directed() ? { frame: S.frame, offset: null } : { frame: S.frame, offset: offsetHere(), az: round(s.az.value),
    target: s.targets.az, stale: !!age("az"), min: l.az_min, max: l.az_max, sat: round(sat?.az ?? null) }, drawRing);
  redrawIfChanged("arc", { el: round(s.el.value), target: s.targets.el, stale: !!age("el"), min: l.el_min, max: l.el_max, sat: round(sat?.el ?? null) }, drawArc);
  put($("ring-sat"), sat && sat.az !== null ? ` Circle: ${sat.text}.` : "");
  imu.renderReal(s);
  facts($("dishdata"), [
    fact("LNB supply", "lnb_volts", (v) => (v ? `${v} V` : "off")),
    fact("LNB tone", "lnb_tone", (v) => (v ? "22 kHz" : "off")),
    fact("Tuner", "tuner", (v) => (v ? "answers" : "no answer")),
    fact("Firmware", "firmware", String), fact("CPLD", "cpld", String),
    ["In use by", s.owner || "nobody", ""], ...(sat ? [["Satellite", sat.text, ""]] : []), ["Blocking command", s.blocking || "none", ""],
  ]);
}

/** The dish elevation of the form, or the present one. */
const aim = () => { const typed = $("goto").elements.el.value; return typed === "" ? S.snap?.el.value ?? 30 : Number(typed); };
function setFrame(frame) {
  S.frame = frame;
  const l = limits(), compass = frame === "compass", known = directed(), rough = S.imu?.orientation?.quality === "live";
  document.querySelectorAll("[data-frame]").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.frame === frame)));
  put($("frame-title"), compass ? "Azimuth in the compass frame" : "Azimuth in the dish frame");
  put($("ring-note"), compass && !known ? "Not aligned: the compass direction of the unit is not known. Use the dish frame, or see 3D or Placing for what is missing." : compass
    ? `Clockwise from north, derived with a heading offset of ${+offset().toFixed(1)} deg.${rough ? " Only known roughly, from the compass, until an orientation run." : ""} Hatched: outside the limits.`
    : "Seen from above, clockwise from the coax connector. Hatched: outside the limits.");
  put($("goto-az-label"), `Azimuth, ${frame}`);
  put($("goto-hint"), (compass && !known ? "Not aligned: azimuth can only be given in the dish frame." : compass
    ? `Azimuth: all but ${fixed(shown(l.az_min), 0)} to ${fixed(shown(l.az_max), 0)} deg.`
    : `Azimuth ${l.az_min} to ${l.az_max} deg.`) + ` Elevation ${l.el_min} to ${l.el_max} deg. An empty field leaves that axis alone.`);
  Object.assign(map, { frame: known ? frame : "dish", offset: Math.round(offset() * 10) / 10, limits: l });
  map.redraw();
  render();
}
document.querySelectorAll("[data-frame]").forEach((b) => b.addEventListener("click", () => {
  if (b.dataset.frame === S.frame) return;
  const field = $("goto").elements.az;
  if (field.value !== "" && !directed()) field.value = "";
  if (field.value !== "") field.value = Math.round(S.frame === "compass" ? imu.dishAz(Number(field.value), aim()) : shown(Number(field.value), aim()));
  setFrame(b.dataset.frame);
}));
$("ring").addEventListener("click", (e) => {
  if (S.frame === "compass" && !directed()) return;
  const az = ringPick($("ring"), e.offsetX, e.offsetY, { frame: S.frame, offset: offsetHere() });
  $("goto").elements.az.value = Math.round(shown(az, aim())) % 360;
});
$("arc").addEventListener("click", (e) => { $("goto").elements.el.value = Math.round(arcPick($("arc"), e.offsetX, e.offsetY)); });

const given = (v) => v !== undefined && v !== null;
const describeMove = (sent) => "Moving to " + [
  given(sent.az) ? `azimuth ${fixed(shown(sent.az, sent.el), 0)} (${S.frame})` : "",
  given(sent.el) ? `elevation ${sent.el}` : ""].filter(Boolean).join(", ") + ".";
$("goto").addEventListener("submit", (event) => {
  event.preventDefault();
  const { az, el: elevation } = event.target.elements, body = {}, out = event.target.querySelector(".msg");
  if (az.value !== "" && S.frame === "compass" && !directed()) { say(out, "Not aligned: give the azimuth in the dish frame.", "err"); return; }
  if (az.value !== "") body.az = S.frame === "compass" ? imu.dishAz(Number(az.value), aim()) : Number(az.value);
  if (elevation.value !== "") body.el = Number(elevation.value);
  if (!Object.keys(body).length) { say(out, "Enter an azimuth, an elevation or both.", "err"); return; }
  run(out, event.submitter, () => api("POST", "goto", body), describeMove);
});
$("nudge").addEventListener("click", (event) => {
  const { axis, dir } = event.target.closest("button")?.dataset || {};
  if (axis) run($("nudge").querySelector(".msg"), null, () => api("POST", "nudge", { axis, direction: dir }), "Nudged.");
});

// SCAN

const scanPath = (id, rest = "") => `scans/${encodeURIComponent(id)}${rest}`;
const map = new Heatmap($("heat"), {
  read: showCursor,
  region: (r) => { fillRegion(r); say($("heat-msg"), "The region is now in the form."); },
  pick: (p) => {
    $("heat-confirm").hidden = false;
    put($("heat-confirm").firstElementChild, `Azimuth ${fixed(shown(p.az, p.el), 0)} (${S.frame}), elevation ${p.el}`);
  },
});
function showCursor(at) {
  put($("heat-read"), !at ? "Point at the map to read it."
    : `az ${fixed(shown(at.az, at.el))} (${S.frame})  el ${fixed(at.el)}  ` + (at.point ? `rf ${at.point.rf} adc` : "no reading here"));
}
showCursor(null);
const closePick = () => { $("heat-confirm").hidden = true; map.picked = null; map.redraw(); };
$("heat-no").addEventListener("click", closePick);
$("heat-go").addEventListener("click", async (event) => {
  const target = map.picked;
  if (await run($("heat-msg"), event.target, () => api("POST", "goto", target), describeMove)) closePick();
});
function renderDishOnMap(s) {
  const at = age("az") || age("el") ? null : { az: round(s.az.value), el: round(s.el.value) };
  if (JSON.stringify(at) === JSON.stringify(map.dish)) return;
  map.dish = at;
  map.redraw();
}

RAMP_NAMES.forEach((name) => $("cmap").append(el("option", { value: name }, name)));
$("cmap").addEventListener("change", () => { map.cmap = $("cmap").value; map.redraw(); });
function drawPoints() {
  map.setPoints(S.points, S.scan?.spec.el_step || 1, S.scan && [S.scan.spec.az_min, S.scan.spec.az_max]);
  satellites.loadMap();
  showRange();
}
function showRange() {
  for (const id of ["lo", "hi"]) if (document.activeElement !== $(id)) $(id).value = S.points.length ? map[id] : "";
}
for (const id of ["lo", "hi"]) $(id).addEventListener("change", () => {
  const lo = Number($("lo").value), hi = Number($("hi").value);
  if (!(hi > lo)) { say($("heat-msg"), "Low must be below high.", "err"); return; }
  say($("heat-msg"), "");
  Object.assign(map, { lo, hi, auto: false });
  map.redraw();
});
$("autorange").addEventListener("click", () => { map.auto = true; drawPoints(); });

function setExtent(extent) {
  document.querySelectorAll("[data-extent]").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.extent === extent)));
  const r = S.scan?.spec;
  map.view = extent === "scan" && r
    ? { az_min: r.az_min - 3, az_max: r.az_max + 3, el_min: r.el_min - r.el_step, el_max: r.el_max + r.el_step }
    : { az_min: 0, az_max: 360, el_min: 10, el_max: 50 };
  map.redraw();
}
document.querySelectorAll("[data-extent]").forEach((b) => b.addEventListener("click", () => setExtent(b.dataset.extent)));

const point = ([row, ts, az, elevation, rf]) => ({ row, ts, az, el: elevation, rf });
/** The points of a CSV file. A last line without its end may still be in the making. */
function parsePoints(csv) {
  return csv.slice(0, csv.lastIndexOf("\n") + 1).split("\n").slice(1).filter(Boolean)
    .map((line) => point(line.split(",").map(Number)))
    .filter((p) => Object.values(p).every(Number.isFinite));
}

async function selectScan(id) {
  const meta = S.scans.find((m) => m.id === id);
  if (!meta) return;
  const other = S.scan?.id !== id;
  S.scan = meta;
  put($("heat-title"), `RF level, scan of ${stamp(meta.created)}`);
  $("csv").hidden = false;
  $("csv").href = "/api/" + scanPath(id, "/points.csv");
  if (other) {
    S.points = []; S.evaluation = null; map.auto = true;
    setExtent("scan"); drawPoints(); renderSatscan();
  }
  renderHistory();
  try {
    const points = parsePoints(await api("GET", scanPath(id, "/points.csv")));
    // Live points that arrived meanwhile reach further than the file.
    if (S.scan.id !== id || points.length < S.points.length && meta.state === "running") return;
    S.points = points;
    drawPoints();
  } catch (error) { say($("heat-msg"), sentence(error.message), "err"); }
}

let reload = null;
function reloadSoon() {
  reload ??= setTimeout(() => { reload = null; S.points = []; if (S.scan) selectScan(S.scan.id); }, 1000);
}
function onScan(update) {
  if (update.type === "progress") {
    const before = S.progress;
    S.progress = update.progress;
    renderProgress();
    if (before?.id !== S.progress?.id || before?.state !== S.progress?.state) {
      loadScans(S.progress?.state === "running" ? S.progress.id : null);
    }
  } else if (update.type === "points" && update.id === S.scan?.id) {
    if (update.first > S.points.length) { reloadSoon(); return; }
    S.points = S.points.slice(0, update.first).concat(update.points.map(point));
    drawPoints();
  } else if (update.type === "lagged") reloadSoon();
}
async function loadScans(select) {
  try {
    const { scans, progress } = await api("GET", "scans");
    S.scans = scans;
    S.progress = progress;
    renderHistory();
    renderProgress();
    const id = select || (scans.some((m) => m.id === S.scan?.id) ? S.scan.id : scans[0]?.id);
    if (id) { await selectScan(id); return; }
    S.scan = null;
    S.points = [];
    put($("heat-title"), "RF level, nothing scanned yet");
    $("csv").hidden = true;
    setExtent("sky");
    drawPoints();
  } catch (error) { say($("history-msg"), sentence(error.message), "err"); }
}

function renderProgress() {
  const p = S.progress;
  $("progress").hidden = !p || !["running", "paused"].includes(p.state);
  if ($("progress").hidden) return;
  put($("prog-title"), p.state === "running" ? "Scan running" : "Scan paused");
  $("prog").value = p.percent / 100;
  put($("prog-text"), `${sentence(p.message || `row ${p.row} of ${p.rows}`)} ${p.percent.toFixed(0)} % done, about ${duration(p.eta_s)} left.`);
  $("scan-pause").hidden = p.state !== "running";
  $("scan-resume").hidden = p.state !== "paused";
}
async function scanCommand(id, action, button) {
  const out = $("progress").hidden ? $("history-msg") : $("progress").querySelector(".msg");
  await run(out, button, () => api("POST", scanPath(id, "/" + action)));
  loadScans(action === "resume" ? id : null);
}
$("scan-pause").addEventListener("click", (e) => scanCommand(S.progress.id, "pause", e.target));
$("scan-resume").addEventListener("click", (e) => scanCommand(S.progress.id, "resume", e.target));
confirmButton($("scan-cancel"), "Press again to cancel", () => scanCommand(S.progress.id, "cancel", $("scan-cancel")));

const action = (text, act, className = "") => el("button", { type: "button", className, onclick: (e) => act(e.target) }, text);
const header = (...names) => el("thead", {}, el("tr", {}, ...names.map((n) => el("th", { scope: "col" }, n))));

function renderHistory() {
  const box = $("history");
  if (!S.scans.length) {
    box.replaceChildren(el("p", { className: "hint" }, "None yet. Set a region and start a scan; it is kept here."));
    return;
  }
  const rows = S.scans.map((m) => {
    const r = m.spec, id = m.id, remove = action("Delete", () => {});
    confirmButton(remove, "Press again", async () => {
      if (await run($("history-msg"), remove, () => api("DELETE", scanPath(id)), "Deleted.")) loadScans();
    });
    return el("tr", { "aria-selected": String(id === S.scan?.id) },
      ...[stamp(m.created), `${r.az_min} to ${r.az_max}`, `${r.el_min} to ${r.el_max}`, r.mode, m.state === "running" ? "--" : m.points].map((t) => el("td", {}, t)),
      el("td", { title: m.message || "" }, m.state),
      el("td", {}, action("Show", () => selectScan(id)),
        m.state === "paused" ? action("Resume", (b) => scanCommand(id, "resume", b)) : null,
        m.state === "running" ? null : remove));
  });
  box.replaceChildren(el("table", {}, header("Started", "Azimuth, dish", "Elevation", "Mode", "Points", "State", ""), el("tbody", {}, ...rows)));
}

function download(blob, name) {
  const link = el("a", { href: URL.createObjectURL(blob), download: name });
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 10000);
}
$("png").addEventListener("click", async () => {
  const m = S.scan, r = m?.spec;
  download(await map.png(m ? `VuQube RF level in adc, ${r.mode} scan ${m.id}, ${S.points.length} points` : "VuQube sky map, no scan"),
    `scan-${m ? m.id : "empty"}.png`);
});

const scanForm = $("scanform").elements;
function fillRegion(region) {
  for (const [name, value] of Object.entries(region)) scanForm[name].value = value;
  scanFormChanged();
}
function scanSpec() {
  const spec = { mode: scanForm.mode.value }, names = ["az_min", "az_max", "el_min", "el_max", "el_step"];
  if (spec.mode === "precise") names.push("az_step", "settle_s", "samples");
  for (const name of names) {
    if (scanForm[name].value === "") return null;
    spec[name] = Number(scanForm[name].value);
  }
  return spec;
}
let estimating = null;
function scanFormChanged() {
  $("scanform").querySelectorAll(".precise").forEach((n) => {
    n.hidden = scanForm.mode.value !== "precise";
    n.querySelector("input").disabled = n.hidden; // or it would block the form unseen
  });
  const spec = scanSpec(), out = $("scanform").querySelector(".msg");
  map.region = spec && spec.az_min < spec.az_max && spec.el_min <= spec.el_max ? spec : null;
  map.redraw();
  put($("estimate"), "--");
  clearTimeout(estimating);
  if (spec) estimating = setTimeout(async () => {
    try { put($("estimate"), duration((await api("POST", "scans/estimate", spec)).seconds)); say(out, ""); }
    catch (error) { say(out, sentence(error.message), "err"); }
  }, 300);
}
$("scanform").addEventListener("input", scanFormChanged);
$("fullsky").addEventListener("click", () => { fillRegion(reachable()); setExtent("sky"); });
$("scanform").addEventListener("submit", async (event) => {
  event.preventDefault();
  const meta = await run(event.target.querySelector(".msg"), event.submitter, () => api("POST", "scans", scanSpec()), started);
  if (meta) loadScans(meta.id);
});
const started = (meta) => `Started. It takes about ${duration(meta.estimate_s)}.`;
function scanDefaults() {
  if (scanForm.az_min.value !== "") return;
  for (const name of ["mode", "el_step", "az_step", "settle_s", "samples"]) scanForm[name].value = cfg(`scan.${name}`, "");
  fillRegion(reachable());
}

// Satellite scans. Unaligned, they lead through the alignment step by step.

async function loadPlan() {
  try { S.plan = await api("GET", "satscan"); }
  catch (error) { S.plan = { error: error.status === 404 ? "This service offers no satellite scans." : sentence(error.message) }; }
  renderSatscan();
}
function renderSatscan() {
  const box = $("satscan-body"), out = $("satscan").querySelector(".msg"), plan = S.plan;
  if (!plan) return;
  if (plan.error) { box.replaceChildren(el("p", {}, plan.error)); return; }
  const hint = (text) => el("p", { className: "hint" }, text), r = plan.region;
  const parts = [];
  if (plan.problem) parts.push(el("p", {}, plan.problem));
  if (plan.satellites_problem) parts.push(hint(plan.satellites_problem));
  if (!r) { box.replaceChildren(...parts); return; }

  const scan = [hint(`Azimuth ${r.az_min} to ${r.az_max}, elevation ${r.el_min} to ${r.el_max} deg, dish frame.`),
    action(plan.aligned ? "Start satellite scan" : "Start alignment scan", async (button) => {
      const meta = await run(out, button, () => api("POST", "satscan"), started);
      if (meta) loadScans(meta.id);
    })];
  const find = [S.scan ? action("Find peaks in the shown scan", async (button) => {
    const id = S.scan.id, found = await run(out, button, () => api("GET", `satscan/${encodeURIComponent(id)}`));
    if (found && S.scan?.id === id) { S.evaluation = found; renderSatscan(); }
  }) : hint("Show a finished scan on the map first.")];
  const found = S.evaluation;
  if (found) find.push(...peakList(found, hint));

  if (plan.aligned) parts.push(...scan, ...find);
  else {
    const steps = [["Scan along the satellite arc", scan], ["Find the peaks", find]];
    steps.push(["Name one peak", found?.peaks.length ? alignment(found, out, hint) : [hint("Peaks to choose from appear after step 2.")]]);
    parts.push(el("ol", {}, ...steps.map(([title, nodes]) => el("li", {}, el("b", {}, title), ...nodes))));
  }
  if (plan.aligned && found?.peaks.length) {
    parts.push(el("details", {}, el("summary", {}, "Align again"), ...alignment(found, out, hint)));
  }
  box.replaceChildren(...parts);
}
const PEAKS = 12; // the strongest ones
function peakList({ peaks, channels, aligned }, hint) {
  if (!peaks.length) return [hint("No peak stands out from the noise in this scan.")];
  const rows = peaks.slice(0, PEAKS).flatMap((p) => [
    el("tr", {}, ...[fixed(p.az), fixed(p.el), fixed(p.snr, 0)].map((t) => el("td", {}, t)), el("td", {}, action("Mark", () => map.pick(p)))),
    ...p.candidates.map((c) => el("tr", {}, el("td", { colSpan: 4, className: "cand" }, `${c.label}: ${c.name}, ${c.distance_deg} deg off`)))]);
  return [el("table", {}, header("Az, dish", "El", "SNR", ""), el("tbody", {}, ...rows)),
    aligned ? hint(`Candidates are matched by position only. Channels: ${channels}.`) : hint(`Channels: ${channels}.`)];
}
function alignment({ scan_id: scan, peaks }, out, hint) {
  const peak = el("select", { "aria-label": "Peak" }, ...peaks.slice(0, PEAKS).map((p) =>
    el("option", { value: p.index }, `Peak at azimuth ${fixed(p.az)}, SNR ${fixed(p.snr, 0)}`)));
  const satellite = el("select", { "aria-label": "Satellite" }, ...S.plan.satellites.map((s) =>
    el("option", { value: s.longitude }, s.name)));
  const proposal = el("div"), clear = () => proposal.replaceChildren();
  peak.addEventListener("change", clear);
  satellite.addEventListener("change", clear);
  return [hint("Choose a peak and the satellite you know it to be."), peak, satellite,
    action("Work out the alignment", async (button) => {
      clear();
      const result = await run(out, button, () => api("POST", `satscan/${encodeURIComponent(scan)}/align`,
        { peak: Number(peak.value), longitude: Number(satellite.value) }));
      if (!result) return;
      proposal.replaceChildren(el("p", {}, `Proposed: heading offset ${result.heading_offset} deg, elevation correction ${result.el_offset} deg. Nothing is saved yet.`),
        action("Save this alignment", async (save) => {
          const view = await run(out, save, () => api("PATCH", "config", result.changes), "Alignment saved.");
          if (!view) return;
          S.evaluation = null;
          takeConfig(view);
          loadPlan();
        }, "primary"));
    }), proposal];
}

// RECEIVER

function renderReceiver(s) {
  const { value, available, ts } = s.tuner, answers = value === true && available;
  put($("tuner-state"), answers ? "The tuner answers" : "The tuner has not answered");
  $("tuner-state").className = "bigstate " + (answers ? "ok" : "act");
  put($("tuner-text"), answers ? `Last asked at ${time(ts)}.`
    : `${ts ? `Asked at ${time(ts)}, without an answer.` : "It has not been asked since the service started."} You can send tuning commands, but do not expect reception.`);
  facts($("lnbdata"), [fact("Voltage", "lnb_volts", (v) => (v ? `${v} V` : "off")), fact("Tone", "lnb_tone", (v) => (v ? "22 kHz" : "off"))]);
  if (!$("lnb").dataset.filled && s.lnb_volts.value !== null) {
    const { volts, tone } = $("lnb").elements;
    $("lnb").dataset.filled = "1";
    volts.value = s.lnb_volts.value;
    tone.checked = !!s.lnb_tone.value;
  }
}
$("tuner-ask").addEventListener("click", (e) => run($("tunerpanel").querySelector(".msg"), e.target,
  () => api("POST", "raw", { text: "i2cmax r ndiv" }), (r) => `Reply: ${r.reply.replace("GO>", "").trim() || "none"}`)
  .then(() => $("tunerpanel").querySelector(".msg").classList.add("wait")));
$("lnb").addEventListener("submit", (event) => {
  event.preventDefault();
  const { volts, tone } = event.target.elements;
  run(event.target.querySelector(".msg"), event.submitter,
    () => api("POST", "lnb", { volts: Number(volts.value), tone: tone.checked }), "LNB supply set.");
});
$("tune").addEventListener("submit", (event) => {
  event.preventDefault();
  const f = event.target.elements, body = {};
  for (const name of ["mhz", "sr", "std", "pol"]) body[name] = Number(f[name].value);
  run(event.target.querySelector(".msg"), event.submitter, () => api("POST", "tune", body),
    "Tuning command sent. Whether the tuner locked is not reported.");
});

// CONFIG, generated from the schema

const GROUPS = {
  serial: "Serial link", limits: "Limits", motion: "Motion", telemetry: "Telemetry", site: "Site", orientation: "Orientation",
  scan: "Sky scans", satscan: "Satellite scans", lnb: "LNB", mqtt: "MQTT", access: "Access", power: "Power switch", display: "Display", imu: "Motion sensor",
};
const fields = new Map(); // key: { row, input, error, read }; read() is undefined if unchanged

function takeConfig(view) {
  const frame = S.config["display.frame"], colors = S.config["display.colormap"];
  S.config = view.config;
  S.restart = view.restart_required;
  if (cfg("display.colormap") !== colors) $("cmap").value = map.cmap = cfg("display.colormap");
  setFrame(cfg("display.frame") !== frame ? cfg("display.frame") : S.frame);
  scanDefaults();
  if (S.schema && !changes().count) buildConfig();
}
async function loadConfig() {
  try {
    S.schema ??= await api("GET", "schema");
    takeConfig(await api("GET", "config"));
  } catch (error) { say($("savebar").querySelector(".msg"), sentence(error.message), "err"); }
}

function buildField(key, spec) {
  const id = "c-" + key.replace(".", "-"), value = S.config[key], control = el("div", { className: "ctl" });
  let input, read;
  if (spec.secret) {
    input = el("input", { id, type: "password", autocomplete: "new-password", placeholder: value.set ? "Set, not shown" : "Not set" });
    const clear = el("input", { type: "checkbox" });
    read = () => (clear.checked ? "" : input.value || undefined);
    // Without an access token nobody could sign in again.
    control.append(input, value.set && key !== "access.token" ? el("label", {}, clear, "Clear") : "");
  } else if (spec.options) {
    input = el("select", { id }, ...spec.options.map((o) => el("option", { value: o }, o)));
    input.value = String(value);
    read = () => { const picked = spec.options.find((o) => String(o) === input.value); return picked === value ? undefined : picked; };
    control.append(input);
  } else if (spec.type === "bool") {
    input = el("input", { id, type: "checkbox", checked: value });
    read = () => (input.checked === value ? undefined : input.checked);
    control.append(input);
  } else if (spec.type === "str") {
    input = el("input", { id, value, autocomplete: "off", spellcheck: false });
    read = () => (input.value === value ? undefined : input.value);
    control.append(input);
  } else {
    input = el("input", { id, type: "number", step: "any", value: value ?? "" });
    read = () => {
      const typed = input.value === "" ? null : Number(input.value);
      return typed === value && !input.validity.badInput ? undefined : typed;
    };
    control.append(el("span", { className: "unit" }, input, el("i", {}, spec.unit)));
  }
  const notes = [];
  if (["int", "float"].includes(spec.type) && spec.min !== null) notes.push(`${spec.min} to ${spec.max}${spec.unit ? " " + spec.unit : ""}`);
  if (spec.type === "str" && spec.min > 1) notes.push(`at least ${spec.min} characters`);
  if (spec.nullable) notes.push("may be empty");
  if (S.restart.includes(key)) notes.push("saved, takes effect after a restart of the service");
  const error = el("div", { className: "err", id: id + "-err", hidden: true });
  input.setAttribute("aria-describedby", error.id);
  const row = el("div", { className: "row" },
    el("label", { htmlFor: id }, spec.label, notes.length ? el("small", {}, notes.join(", ")) : null), control, error);
  fields.set(key, { row, input, error, read });
  return row;
}
function buildConfig() {
  fields.clear();
  const groups = new Map();
  for (const [key, spec] of Object.entries(S.schema)) {
    if (!groups.has(spec.group)) groups.set(spec.group, []);
    groups.get(spec.group).push(buildField(key, spec));
  }
  $("groups").replaceChildren(...[...groups].map(([group, rows]) => {
    const name = GROUPS[group] || group;
    return el("fieldset", { "aria-label": name }, el("h2", {}, name), ...rows);
  }));
  configChanged();
}
function changes() {
  const values = {};
  for (const [key, field] of fields) {
    const value = field.read();
    field.row.classList.toggle("changed", value !== undefined);
    if (value !== undefined) values[key] = value;
  }
  return { values, count: Object.keys(values).length };
}
function configChanged() {
  const { count } = changes();
  $("save").disabled = $("revert").disabled = !count;
  put($("dirty"), count ? `${count} unsaved change${count > 1 ? "s" : ""}`
    : S.restart.length ? "Restart the service to apply: " + S.restart.map((k) => S.schema[k].label).join(", ") : "No unsaved changes");
}
function showErrors(errors) {
  for (const [key, field] of fields) {
    field.error.hidden = !errors[key];
    put(field.error, sentence(errors[key]));
    field.input.setAttribute("aria-invalid", String(!!errors[key]));
  }
  const first = [...fields].find(([key]) => errors[key])?.[1];
  if (first) { first.input.focus(); first.row.scrollIntoView({ block: "center" }); }
}
const saveOut = $("savebar").querySelector(".msg");
$("configform").addEventListener("input", configChanged);
$("revert").addEventListener("click", () => { buildConfig(); say(saveOut, ""); });
$("configform").addEventListener("submit", async (event) => {
  event.preventDefault();
  $("save").disabled = true;
  try {
    const view = await api("PATCH", "config", changes().values);
    fields.clear(); // nothing is unsaved now, so that the form is built anew
    takeConfig(view);
    say(saveOut, "Saved.");
  } catch (error) {
    const errors = error.body?.errors;
    showErrors(errors || {});
    say(saveOut, errors ? "Nothing was saved. Correct the marked fields." : sentence(error.message), "err");
  }
  configChanged();
});

// SERVICE

function renderService(s) {
  const left = s.unlocked_until ? s.unlocked_until - now() : 0, open = left > 0;
  put($("lockstate"), open ? `Unlocked for ${Math.floor(left / 60)}:${String(Math.floor(left % 60)).padStart(2, "0")}` : "Locked");
  $("lockstate").className = "bigstate num " + (open ? "act" : "ok");
  $("lock").hidden = !open;
  $("poweroff").hidden = !s.hard_stop;
  put($("power-text"), s.hard_stop ? "Cuts the power of the dish at once. This page cannot switch it on again."
    : "No power switch is configured, so there is no hard stop. Set one under Config, Power switch, before you operate the dish unattended.");
  facts($("faultdata"), [
    ["Fault", s.fault ? `${s.fault.code}: ${s.fault.message}` : "none", ""],
    ["Notice", s.notice ? s.notice.message : "none", ""],
    ["Off target", Object.values(s.off_target).map((entry) => entry.message).join("; ") || "none", ""],
    ["Not stopped", Object.keys(s.unstopped).map((a) => AXIS[a] || a).join(", ") || "none", ""],
    ["Configuration", s.config_warnings.join("; ") || "no warnings", ""]]);
}
const lockOut = $("lockpanel").querySelector(".msg");
confirmButton($("unlock"), "Press again to unlock", () => run(lockOut, $("unlock"), () => api("POST", "unlock"), "Unlocked. The NVRAM backup is saved."));
$("lock").addEventListener("click", (e) => run(lockOut, e.target, () => api("POST", "lock"), "Locked."));
confirmButton($("poweroff"), "Press again to cut the power", () => run($("powerpanel").querySelector(".msg"), $("poweroff"), () => api("POST", "emergency-off"), "The power is off."));

const sent = [];
let recall = 0;
$("raw").addEventListener("submit", async (event) => {
  event.preventDefault();
  const text = $("rawtext").value.trim();
  if (!text) return;
  sent.push(text);
  recall = sent.length;
  if (await run(event.target.nextElementSibling, event.submitter, () => api("POST", "raw", { text }))) $("rawtext").value = "";
});
$("rawtext").addEventListener("keydown", (event) => {
  const by = { ArrowUp: -1, ArrowDown: 1 }[event.key];
  if (!by) return;
  event.preventDefault();
  recall = Math.min(sent.length, Math.max(0, recall + by));
  $("rawtext").value = sent[recall] ?? "";
});
$("nv-read").addEventListener("click", async (event) => {
  const result = await run($("nv-msg"), event.target, () => api("POST", "raw", { text: "nvramread" }));
  if (!result) return;
  put($("nvram"), result.reply.trim() || "The dish sent nothing.");
  $("nv-save").disabled = false;
});
$("nv-save").addEventListener("click", () => download(new Blob([$("nvram").textContent + "\n"], { type: "text/plain" }),
  `nvram-${new Date().toISOString().slice(0, 19).replaceAll(":", "")}.txt`));

// SATELLITES

const satellites = satellitesView({ S, $, el, put, api, run, say, action, header, facts, fixed, sentence, duration, time, stamp, cfg,
  limits, offset, shown, look: (...at) => imu.look(...at), directed, refined: () => imu.load(), now, age, redrawIfChanged, parsePoints, scanPath, loadConfig });

// IMU, PLACING, 3D

const SENSOR_VIEWS = ["operate", "scene", "placing", "imu"];
let heading = ["", 0]; // whether it is known, and the offset, as last drawn
const shared = { S, $, el, put, api, run, action, facts, fixed, sentence, duration, time, cfg, limits, now, age, redrawIfChanged, loadConfig,
  /** New values of the sensor: the compass frame of the other views depends on them. */
  onChange() {
    const state = `${directed()} ${S.imu?.orientation?.quality}`;
    if (S.frame === "compass" && (heading[0] !== state || Math.abs(mod(offset() - heading[1] + 180) - 180) >= 0.5)) {
      heading = [state, offset()];
      setFrame(S.frame);
    }
    else if (SENSOR_VIEWS.includes(S.view) || S.view === "satellites") render();
  } };
const imu = imuView(shared);
const placing = placingView({ ...shared, imu });
const scene = sceneView({ ...shared, imu });

// Views

function showView() {
  const name = location.hash.slice(1);
  S.view = VIEWS.includes(name) ? name : "operate";
  for (const view of VIEWS) {
    $("v-" + view).hidden = view !== S.view;
    const link = document.querySelector(`nav a[href="#${view}"]`);
    if (view === S.view) link.setAttribute("aria-current", "page"); else link.removeAttribute("aria-current");
  }
  document.querySelector("main").scrollTop = 0;
  if (S.view === "operate") paintTrace();
  if (S.view === "scan") { map.redraw(); if (S.online) loadPlan(); }
  if (S.view === "satellites" && S.online) satellites.open();
  if (SENSOR_VIEWS.includes(S.view) && S.online) imu.load();
  if (S.view === "scene") scene.open();
  if (S.view === "config" && S.online) loadConfig();
  if (S.view === "service") $("console").scrollTop = $("console").scrollHeight;
  render();
}
window.addEventListener("hashchange", showView);
new ResizeObserver(() => { map.redraw(); if (S.view === "operate") paintTrace(); render(); }).observe(document.querySelector("main"));
setInterval(render, 1000); // ages and countdowns; a canvas is redrawn only if its input changed

setFrame("dish");
setExtent("sky");
showView();
begin();

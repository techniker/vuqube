// The motion sensor: its data for all views, and the IMU view itself.
// Texts from the sensor and the service only ever become text nodes.
import { angles, baseMatrix, boresight, joints } from "./pose.js";
import { C, MONO, SANS, mod, prepare, ticks } from "./instruments.js";

const RAD = Math.PI / 180;
const SPAN = 30; // s in the strip charts
export const AXES = [["x", C.ink], ["y", "#6fb1d6"], ["z", "#c39ad8"]];
const LETTER = { GPS: "G", GLONASS: "R", GALILEO: "E", BEIDOU: "C", SBAS: "S", QZSS: "J" };
const LINK = { up: ["Up", "ok"], searching: ["Searching", "act"], silent: ["Silent", "act"], off: ["Off", ""] };
const FIX = { "3d": "3D", "2d": "2D", none: "no fix" };

export function imuView(ctx) {
  const { S, $, el, put, api, run, action, facts, fixed, sentence, duration, time, redrawIfChanged } = ctx;
  const V = { missing: "", watching: false, socket: null, changed: null, ts: null, old: [] };
  const num = (v) => typeof v === "number";
  const orientation = () => S.imu?.orientation || {};

  // Data

  /** Seconds since the last new values, by the clock of this browser. */
  const age = () => (V.changed === null ? null : (performance.now() - V.changed) / 1000);
  /** Why the sensor values cannot be taken as live, or "". */
  function stale() {
    if (!S.imu?.sample) return "unavailable";
    return S.online && V.watching && age() < 2.5 ? "" : `${duration(age())} old`;
  }
  function take(data) {
    S.imu = data;
    V.missing = "";
    const s = data.sample;
    if (s && s.ts !== V.ts) {
      if (V.ts && s.ts < V.ts) V.old = [];
      Object.assign(V, { ts: s.ts, changed: performance.now() });
      V.old.push(data.readings);
      while (V.old[0].ts < s.ts - SPAN - 1) V.old.shift();
    }
    ctx.onChange();
  }
  async function load() {
    try { take(await api("GET", "imu")); }
    catch (error) {
      if (error.status === 404) { S.imu = null; V.missing = "This service offers no motion sensor."; }
    }
    render();
  }
  /** Ask again, but not more often than every 3 s. */
  function refresh() {
    if (performance.now() - (V.asked ?? -1e9) < 3000) return;
    V.asked = performance.now();
    load();
  }
  /** Ask for live values only while a view shows them: every message costs the service time. */
  function watch(wanted) {
    if (V.socket !== S.socket) Object.assign(V, { socket: S.socket, watching: false });
    if (wanted === V.watching || S.socket?.readyState !== WebSocket.OPEN || (V.missing && wanted)) return;
    S.socket.send(JSON.stringify({ type: "subscribe", imu: wanted }));
    V.watching = wanted;
    // The age counts from now, as no new values were asked for before.
    if (wanted) V.changed = performance.now();
  }

  // Directions, the same in every view

  /** How the unit stands: as the service has it in use, else as set by hand. */
  function pose() {
    const o = orientation(), here = S.snap?.compass_az, denied = here && here.value === null && num(S.snap.az.value);
    const known = !denied && (S.imu ? num(o.heading_offset) && o.source !== "none" : ctx.cfg("orientation.aligned", false));
    const tilt = num(o.tilt) ? o.tilt : 0, down = (o.tilt_az || 0) * RAD;
    return { known, zero: ctx.cfg("orientation.heading_offset", 0), raise: ctx.cfg("orientation.el_offset", 0),
      tx: tilt * Math.sin(down), ty: tilt * Math.cos(down), corrected: num(o.tilt), gravity: o.el_reference !== "base" };
  }
  /** Compass and true elevation of dish angles; the compass is null if nobody knows how the unit stands. */
  function look(az, dishEl) {
    const q = pose(), at = angles(boresight(q, az, dishEl));
    return q.known ? at : { ...at, compass: null };
  }
  /** The dish azimuth that looks to a compass direction at a dish elevation, or null as above. */
  function dishAz(compass, dishEl) {
    const q = pose(), simple = mod(compass - q.zero);
    if (!q.known) return null;
    if (!q.corrected) return simple;
    // The true elevation depends a little on the azimuth, so correct it once.
    const base = baseMatrix(q), to = (el) => joints(base, [Math.sin(compass * RAD) * Math.cos(el * RAD), Math.cos(compass * RAD) * Math.cos(el * RAD), Math.sin(el * RAD)]).az;
    return to(look(to(look(simple, dishEl).el), dishEl).el);
  }

  // What is missing, for all three views

  function goTo(view, then) {
    if (location.hash !== "#" + view) window.addEventListener("hashchange", () => then(), { once: true });
    location.hash = view;
  }
  const setting = (label, key, primary) => action(label, () => goTo("config", async () => {
    await ctx.loadConfig();
    $("c-" + key.replace(".", "-"))?.focus();
  }), primary ? "primary" : "");
  /** Say in `box` what is missing and where it is set. */
  function renderMissing(box) {
    const o = orientation(), site = S.imu?.site, link = S.imu?.info?.link;
    const undirected = S.imu ? o.source === "none" : !ctx.cfg("orientation.aligned", false);
    const nowhere = S.imu ? site?.source === "none" || !num(site?.lat) : ctx.cfg("site.latitude") === undefined || ctx.cfg("site.latitude") === null;
    const lines = [];
    if (undirected) lines.push(sentence(o.problem) || "The direction of the unit is not known. Align the dish with a satellite scan.");
    else if (o.problem) lines.push(sentence(o.problem));
    if (nowhere && !(o.problem || "").includes("site")) lines.push("The site is not known, so no satellites can be shown. The motion sensor finds it outdoors, or enter it.");
    if (S.imu && !undirected && o.source === "manual" && link !== "up") lines.push("No motion sensor: directions come from the manual alignment and are wrong once the unit is turned.");
    if (S.imu?.moved && link === "up" && o.quality !== "calibrated" && !(o.problem || "").includes("moved")) lines.push(`The unit was moved at ${time(S.imu.moved)}. An orientation run makes the direction accurate again.`);
    const off = link === "off", rough = !!o.problem && o.quality === "live" && S.view !== "imu" && S.imu.run?.state !== "running";
    const key = JSON.stringify([lines, undirected, nowhere, off, rough]);
    box.hidden = !lines.length || !S.snap;
    if (box.dataset.key === key) return;
    box.dataset.key = key;
    box.replaceChildren(el("div", {}, ...lines.map((text) => el("p", {}, text))), ...[
      off ? setting("Switch the sensor on", "imu.enabled") : null,
      rough ? action("Go to the orientation run", () => goTo("imu", () => $("run-start").focus()), "primary") : null,
      nowhere ? setting("Enter the site", "site.latitude", !rough) : null,
      undirected ? action("Go to the alignment scan", () => goTo("scan", () => $("satscan").scrollIntoView())) : null,
      undirected ? setting("Enter the heading offset", "orientation.heading_offset") : null].filter(Boolean));
  }

  // The view

  function drawAttitude(canvas, s) {
    const p = prepare(canvas);
    if (!p) return;
    const { g, w, h } = p, r = Math.max(50, Math.min(w, h) / 2 - 24), step = r / 56; // px per deg: the horizon stays in sight up to the highest elevation
    const line = (x1, y1, x2, y2) => { g.beginPath(); g.moveTo(x1, y1); g.lineTo(x2, y2); g.stroke(); };
    g.translate(w / 2, h / 2);
    g.save();
    g.beginPath(); g.arc(0, 0, r, 0, 2 * Math.PI); g.clip();
    g.fillStyle = C.well; g.fillRect(-r, -r, 2 * r, 2 * r);
    if (num(s.pitch)) {
      g.rotate(-(s.roll || 0) * RAD);
      const horizon = s.pitch * step;
      g.fillStyle = s.old ? "#1b2527" : "#1f3a47"; g.fillRect(-2 * r, -4 * r, 4 * r, 4 * r + horizon);
      g.fillStyle = s.old ? "#171d1e" : "#372c1d"; g.fillRect(-2 * r, horizon, 4 * r, 4 * r);
      g.strokeStyle = C.ink; g.lineWidth = 2; line(-2 * r, horizon, 2 * r, horizon);
      g.font = `12px ${MONO}`; g.fillStyle = C.ink; g.textBaseline = "middle"; g.lineWidth = 1;
      for (let d = -90; d <= 90; d += 10) {
        const y = horizon - d * step, half = d % 20 ? r * 0.12 : r * 0.24;
        if (!d || Math.abs(y) > r * 0.8) continue;
        line(-half, y, half, y);
        if (d % 20) continue;
        g.textAlign = "left"; g.fillText(String(d), half + 6, y);
        g.textAlign = "right"; g.fillText(String(d), -half - 6, y);
      }
    }
    g.restore();
    g.strokeStyle = C.line2; g.lineWidth = 1; g.beginPath(); g.arc(0, 0, r, 0, 2 * Math.PI); g.stroke();
    for (const d of [-60, -45, -30, -20, -10, 0, 10, 20, 30, 45, 60]) {
      const x = Math.sin(d * RAD), y = -Math.cos(d * RAD), long = d % 30 ? 6 : 11;
      line(x * r, y * r, x * (r + long), y * (r + long));
    }
    if (!num(s.pitch)) {
      g.fillStyle = C.dim; g.font = `14px ${SANS}`; g.textAlign = "center"; g.textBaseline = "middle";
      g.fillText("No attitude", 0, 0);
      return;
    }
    // The fixed mark is the reflector, so it has the colour of the dish.
    g.strokeStyle = g.fillStyle = s.old ? C.stale : C.green; g.lineWidth = 3;
    line(-r * 0.8, 0, -r * 0.55, 0); line(-r * 0.55, 0, -r * 0.55, 7); line(r * 0.8, 0, r * 0.55, 0); line(r * 0.55, 0, r * 0.55, 7);
    g.beginPath(); g.arc(0, 0, 3.5, 0, 2 * Math.PI); g.fill();
    g.rotate(-(s.roll || 0) * RAD);
    g.beginPath(); g.moveTo(0, -r + 1); g.lineTo(-7, -r + 13); g.lineTo(7, -r + 13); g.closePath(); g.fill();
  }

  function drawRose(canvas, s) {
    const p = prepare(canvas);
    if (!p) return;
    const { g, w, h } = p, r = Math.max(50, Math.min(w, h) / 2 - 24), cx = w / 2, cy = h / 2;
    const at = (deg, radius) => [cx + Math.sin(deg * RAD) * radius, cy - Math.cos(deg * RAD) * radius];
    const line = (deg, a, b) => { g.beginPath(); g.moveTo(...at(deg, a)); g.lineTo(...at(deg, b)); g.stroke(); };
    g.fillStyle = C.well; g.strokeStyle = C.line2; g.lineWidth = 1;
    g.beginPath(); g.arc(cx, cy, r, 0, 2 * Math.PI); g.fill(); g.stroke();
    g.textAlign = "center"; g.textBaseline = "middle";
    for (let d = 0; d < 360; d += 10) {
      const name = { 0: "N", 90: "E", 180: "S", 270: "W" }[d];
      line(d, r, r - (d % 30 ? 6 : 12));
      if (d % 30) continue;
      g.fillStyle = name ? C.ink : C.dim; g.font = name ? `700 16px ${SANS}` : `12px ${MONO}`;
      g.fillText(name || String(d), ...at(d, r + 14));
    }
    if (num(s.magnetic)) {
      g.strokeStyle = C.dim; g.lineWidth = 2; g.setLineDash([5, 5]); line(s.magnetic, 0, r * 0.75); g.setLineDash([]);
    }
    if (num(s.filter)) { g.strokeStyle = s.old ? C.stale : C.ink; g.lineWidth = 1.5; line(s.filter, 0, r * 0.6); }
    if (num(s.heading)) {
      g.strokeStyle = g.fillStyle = s.old ? C.stale : C.green; g.lineWidth = 3; line(s.heading, 0, r * 0.96);
      g.beginPath(); g.arc(cx, cy, 5, 0, 2 * Math.PI); g.fill();
    } else {
      g.fillStyle = C.dim; g.font = `14px ${SANS}`; g.fillText("No heading", cx, cy);
    }
  }

  function drawStrip(canvas, { name, least }) {
    const p = prepare(canvas);
    if (!p) return;
    const { g, w, h } = p, left = 46, right = w - 8, top = 6, bottom = h - 18, end = V.ts;
    g.fillStyle = C.well; g.fillRect(left, top, right - left, bottom - top);
    g.font = `12px ${MONO}`; g.fillStyle = C.dim; g.textBaseline = "middle";
    for (const back of [30, 20, 10, 0]) {
      g.textAlign = back === 30 ? "left" : back ? "center" : "right";
      g.fillText(back ? `-${back} s` : "now", right - (back / SPAN) * (right - left), h - 6);
    }
    const seen = V.old.filter((s) => s[name] && s.ts >= end - SPAN), all = seen.flatMap((s) => s[name]).filter(num);
    if (!all.length) {
      g.textAlign = "center"; g.fillText("No values", (left + right) / 2, (top + bottom) / 2);
      return;
    }
    let lo = Math.min(...all), hi = Math.max(...all);
    const room = Math.max((hi - lo) * 0.12, (least - (hi - lo)) / 2);
    lo -= room; hi += room;
    const X = (t) => right - ((end - t) / SPAN) * (right - left), Y = (v) => bottom - ((v - lo) / (hi - lo)) * (bottom - top);
    g.textAlign = "right"; g.strokeStyle = C.line; g.lineWidth = 1;
    for (const v of ticks(lo, hi, 3)) {
      g.beginPath(); g.moveTo(left, Y(v)); g.lineTo(right, Y(v)); g.stroke();
      g.fillText(String(v), left - 6, Y(v));
    }
    g.lineWidth = 1.8; g.lineJoin = "round";
    AXES.forEach(([, color], i) => {
      g.strokeStyle = color;
      g.beginPath();
      let last = null;
      for (const s of seen) {
        if (!num(s[name][i])) { last = null; continue; }
        if (last === null || s.ts - last > 2) g.moveTo(X(s.ts), Y(s[name][i])); else g.lineTo(X(s.ts), Y(s[name][i]));
        last = s.ts;
      }
      g.stroke();
    });
  }

  function drawSignals(canvas, { list }) {
    const p = prepare(canvas);
    if (!p) return;
    const { g, w, h } = p, left = 28, top = 8, bottom = h - 20, full = 55; // dBHz
    const Y = (v) => bottom - (Math.min(full, v) / full) * (bottom - top);
    g.fillStyle = C.well; g.fillRect(left, top, w - left, bottom - top);
    g.font = `12px ${MONO}`; g.textBaseline = "middle"; g.strokeStyle = C.line;
    for (const v of [0, 20, 40]) {
      g.beginPath(); g.moveTo(left, Y(v)); g.lineTo(w, Y(v)); g.stroke();
      g.fillStyle = C.dim; g.textAlign = "right"; g.fillText(String(v), left - 5, Y(v));
    }
    g.textAlign = "center";
    if (!list.length) { g.fillStyle = C.dim; g.fillText("No satellites received", (left + w) / 2, (top + bottom) / 2); return; }
    const pitch = Math.min(30, (w - left) / list.length), bar = Math.max(3, pitch - 5);
    g.font = `10px ${MONO}`;
    list.forEach((s, i) => {
      const x = left + pitch * (i + 0.5);
      if (s.used) { g.fillStyle = C.ink; g.fillRect(x - bar / 2, Y(s.cn0), bar, bottom - Y(s.cn0)); }
      else { g.strokeStyle = C.line2; g.strokeRect(x - bar / 2 + 0.5, Y(s.cn0), bar - 1, bottom - Y(s.cn0)); }
      g.fillStyle = C.dim;
      if (pitch >= 22 || i % Math.ceil(22 / pitch) === 0) g.fillText(s.id, x, h - 8);
    });
  }

  const degrees = (v, n = 1) => (num(v) ? `${v.toFixed(n)} deg` : "--");
  const coordinate = (v, plus, minus) => (num(v) ? `${Math.abs(v).toFixed(5)} ${v < 0 ? minus : plus}` : "--");
  const between = (v, unit) => (num(v) ? `${v.toFixed(1)} ${unit}` : "--");

  /** The result of the orientation as rows of a list, also for the other views. */
  function orientationRows() {
    const o = orientation();
    const source = { imu: "motion sensor", manual: "manual alignment" }[o.source] || "none";
    return [["Source", source, ""],
      ...(o.source === "imu" ? [["Quality", o.quality === "calibrated" ? "orientation run" : "live, rough", ""]] : []),
      ["Heading offset", degrees(o.heading_offset), ""],
      ...(num(o.accuracy) ? [["Accuracy, estimated", `${fixed(o.accuracy)} deg`, ""]] : [])];
  }

  /** For Operate: how the dish really stands by the sensor, next to what the dish reports. */
  function renderReal(s) {
    const d = S.imu, link = d?.info?.link;
    $("real").hidden = !d || link === "off";
    if ($("real").hidden) return;
    const r = d.readings || {}, b = d.boresight || {}, o = orientation(), old = stale(), place = ctx.cfg("imu.place", "reflector");
    const tilts = place === "reflector", known = o.source && o.source !== "none", el = s?.el?.value;
    facts($("realdata"), [
      ...(known ? [["Dish looks to, true", degrees(b.heading), old]] : []),
      ...(place === "base" ? [] : [["Compass, true", degrees(r.true_heading), old]]),
      [tilts ? "Elevation" : "Pitch", degrees(r.pitch), old],
      ...(tilts ? [["Dish reports", degrees(el), ""], ["Difference", num(r.pitch) && num(el) ? degrees(r.pitch - el) : "--", old]] : []),
      ["Roll, right side down", degrees(r.roll), old],
      ["Direction from", { calibrated: "orientation run", live: "compass, rough" }[o.quality] || (known ? "alignment by hand" : "unknown"), ""],
      ...(num(o.accuracy) ? [["Accuracy, estimated", `about ${fixed(o.accuracy)} deg`, ""]] : [])]);
    put($("real-note"), link !== "up" ? "The motion sensor sends nothing."
      : !num(d.site?.lat) ? "No position yet, so directions are magnetic, not true." : "");
  }

  function renderRun() {
    const o = orientation(), last = S.imu?.run || { state: "idle" };
    // Once the unit was moved, the result of a run no longer holds.
    const r = last.state === "done" && o.quality !== "calibrated" ? { state: "idle" } : last, busy = r.state === "running";
    put($("run-state"), { idle: "", running: "Orientation run", done: "Run finished", failed: "Run failed" }[r.state] ?? r.state);
    $("run-state").className = "bigstate " + ({ running: "act", done: "ok", failed: "bad" }[r.state] || "");
    $("run-state").hidden = r.state === "idle";
    $("run-prog").hidden = !busy;
    if (busy) $("run-prog").value = r.steps ? r.step / r.steps : 0;
    put($("run-text"), busy && r.steps ? `Step ${r.step} of ${r.steps}. ${sentence(r.message)}` : sentence(r.message));
    $("run-start").hidden = $("run-full").hidden = busy;
    $("run-cancel").hidden = !busy;
    $("run-start").disabled = $("run-full").disabled = !S.online || S.imu?.info?.link !== "up";
    $("refine").hidden = !o.refinement;
    if (o.refinement) {
      put($("refine-text"), `The lock on ${o.refinement.name} suggests a heading offset of ${fixed(o.refinement.heading_offset)} deg`
        + `${num(o.refinement.difference) ? `, ${fixed(o.refinement.difference)} deg from the one in use` : ""}.`);
    }
  }
  $("run-start").addEventListener("click", (e) => run($("run-msg"), e.target, () => api("POST", "imu/calibrate")).then(render));
  $("run-full").addEventListener("click", (e) => run($("run-msg"), e.target, () => api("POST", "imu/calibration")).then(render));
  $("run-cancel").addEventListener("click", (e) => run($("run-msg"), e.target, () => api("POST", "imu/cancel")));
  $("refine-go").addEventListener("click", (e) => run($("run-msg"), e.target, () => api("POST", "imu/refine"), "Applied.").then(load));

  function strip(name, digits, unit, least) {
    const now = S.imu?.readings?.[name], old = stale(), out = $(name + "-read");
    const key = JSON.stringify([now, old]);
    if (out.dataset.key !== key) {
      out.dataset.key = key;
      out.classList.toggle("stale", !!old);
      const total = now?.every(num) ? Math.hypot(...now).toFixed(digits) : "--";
      out.replaceChildren(...AXES.map(([axis, color], i) => {
        const node = el("span", {}, `${axis} ${num(now?.[i]) ? now[i].toFixed(digits) : "--"}`);
        if (!old) node.style.color = color;
        return node;
      }), el("span", {}, `total ${total}${unit}`), old ? el("small", {}, old) : "");
    }
    redrawIfChanged(name + "-strip", { name, least, end: V.ts, count: V.old.length }, drawStrip);
  }

  function render() {
    if (S.view !== "imu") return;
    renderMissing($("imu-problem"));
    const d = S.imu || {}, i = d.info || {}, s = d.sample || {}, r = d.readings || {}, b = d.boresight || {}, f = d.gnss, old = stale(), o = orientation(), site = d.site || {};
    const tenth = (v) => (num(v) ? +v.toFixed(1) : null);
    redrawIfChanged("attitude", { pitch: tenth(r.pitch), roll: tenth(r.roll), old: !!old }, drawAttitude);
    redrawIfChanged("rose", { heading: tenth(b.heading), magnetic: tenth(r.heading), filter: tenth(r.filter_heading), old: !!old }, drawRose);
    const show = (id, text) => {
      if ($(id).dataset.key === text + old) return;
      $(id).dataset.key = text + old;
      $(id).classList.toggle("stale", !!old);
      $(id).replaceChildren(text, ...(old ? [el("small", {}, old)] : []));
    };
    show("att-read", `pitch ${fixed(r.pitch)}  roll ${fixed(r.roll)}`);
    show("rose-read", `${fixed(b.heading)} true`);
    strip("gyr", 2, " deg/s", 1);
    strip("acc", 2, " m/s2", 1);
    strip("mag", 3, "", 0.1);

    const [link, color] = LINK[i.link] || [V.missing ? "Not offered" : "--", ""];
    put($("imu-link"), S.online ? link : "Unknown");
    $("imu-link").className = "bigstate " + (S.online ? color : "bad");
    put($("imu-error"), sentence(i.error || V.missing || (i.link === "searching" ? "No sensor found. Connect it to a USB port of the controller."
      : i.link === "off" ? "The sensor is switched off under Config, Motion sensor." : "")));
    facts($("imu-device"), [["Model", i.model || "--", ""], ["Firmware", i.firmware || "--", ""], ["Port", i.port || "--", ""],
      ...(i.profile ? [["Filter profile", String(i.profile), ""]] : []),
      ["Filter valid", s.filter_valid === true ? "yes" : s.filter_valid === false ? "no, usual without GNSS" : "--", old],
      ["Compass, magnetic", degrees(r.heading), old], ["Filter heading", degrees(r.filter_heading), old],
      ["Temperature", between(s.temperature, "deg C"), old],
      ["Pressure", between(s.pressure, "hPa"), old]]);

    facts($("imu-orientation"), [...orientationRows(),
      ["Elevation correction, here", degrees(o.el_offset), ""],
      ["Compass", S.imu?.calibration ? `calibrated, error ${fixed(S.imu.calibration.before)} to ${fixed(S.imu.calibration.after)} deg` : "not calibrated", ""],
      ["Tilt of the base", num(o.tilt) ? `${fixed(o.tilt)} deg${o.tilt > 0.2 && num(o.tilt_az) ? `, down towards ${fixed(o.tilt_az, 0)}` : ""}` : "--", ""],
      ...(o.quality === "calibrated" && num(o.age) ? [["Measured", `${duration(o.age)} ago`, ""]] : []),
      ["Boresight, heading", degrees(b.heading), old], ["Boresight, elevation", degrees(b.el), old]]);
    renderRun();

    const late = f && num(f.ts) && num(s.ts) && s.ts - f.ts > 5 ? `${duration(s.ts - f.ts)} old` : old;
    facts($("gnss-data"), [["Fix", f ? FIX[f.fix] || f.fix : "--", f ? late : "unavailable"], ["Satellites used", f?.sats ?? "--", ""],
      ["Latitude", coordinate(f?.lat, "N", "S"), ""], ["Longitude", coordinate(f?.lon, "E", "W"), ""], ["Height", between(f?.alt, "m"), ""],
      ["Accuracy", num(f?.hacc) ? `${fixed(f.hacc)} m, height ${fixed(f.vacc)} m` : "--", ""],
      ["Speed", num(f?.speed) ? `${f.speed.toFixed(2)} m/s` : "--", ""],
      ["Time, UTC", f?.utc ? f.utc.slice(0, 19).replace("T", " ") : "--", ""],
      ["Site in use", { gnss: "from GNSS", manual: "entered by hand" }[site.source] || "none", ""],
      ...(site.source === "gnss" && num(site.age) ? [["Last 3D position", site.age < 5 ? "current" : `${duration(site.age)} ago`, ""]] : [])]);
    put($("site-note"), site.note || "");
    const list = (f?.satellites || []).filter((x) => num(x.cn0)).map((x) =>
      ({ id: (LETTER[String(x.system).toUpperCase()] || "?") + x.id, cn0: x.cn0, used: !!x.used })).sort((x, y) => y.cn0 - x.cn0);
    redrawIfChanged("cn0", { list }, drawSignals);
    put($("cn0-note"), list.length ? `C/N0 in dBHz. ${list.filter((x) => x.used).length} of ${list.length} used (filled). G GPS, R GLONASS, E Galileo, C BeiDou, S SBAS.` : "");
  }

  return { load, refresh, take, watch, render, renderMissing, stale, orientationRows, renderReal, orientation, pose, look, dishAz, missing: () => V.missing };
}

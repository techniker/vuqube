// The Satellites view: lock onto a TV satellite, or find a satellite and track its pass.
// Names and messages come from outside and only ever become text nodes.
import { drawSky, mod } from "./instruments.js";
import { Heatmap } from "./heatmap.js";

const LISTED = 200; // rows shown of a long result
const LOCK = {
  idle: ["Not locked", ""], scanning: ["Scanning", "act"], pointing: ["Pointing", "act"], locked: ["Locked", "ok"],
  signal_lost: ["Signal lost", "bad"], failed: ["Failed", "bad"],
};
const TRACK = {
  idle: ["Not tracking", ""], waiting: ["Waiting for the pass", "act"], slewing: ["Moving to the start", "act"],
  tracking: ["Tracking", "ok"], out_of_reach: ["Out of reach", "act"], ended: ["Pass ended", ""], failed: ["Failed", "bad"],
};
const TRACKING = ["waiting", "slewing", "tracking", "out_of_reach"];

export function satellitesView(ctx) {
  const { S, $, el, put, api, run, say, action, header, facts, fixed, sentence, duration, time, stamp, cfg, limits, offset,
    shown, look, directed, now, age, redrawIfChanged, parsePoints, scanPath } = ctx;
  const V = {
    part: "tv", tv: null, lock: { state: "idle" }, chosen: null, mapId: null, loading: null,
    results: null, sat: null, passes: null, pass: 0, at: 0, asking: false, track: { state: "idle" },
  };
  const hint = (text) => el("p", { className: "hint" }, text);
  const same = (a, b) => a && b && a.name === b.name && a.longitude === b.longitude;
  const position = (lon) => `${+Math.abs(lon).toFixed(1)} ${lon < 0 ? "W" : "E"}`;
  const direction = (v) => (S.frame === "compass" ? v.compass_az : v.dish_az);
  const clock = (s) => {
    s = Math.max(0, Math.round(s));
    const two = (n) => String(n).padStart(2, "0"), m = Math.floor(s / 60);
    return m < 60 ? `${m}:${two(s % 60)}` : `${Math.floor(m / 60)}:${two(m % 60)}:${two(s % 60)}`;
  };
  const locking = () => ["scanning", "pointing"].includes(V.lock.state);
  const tracking = () => TRACKING.includes(V.track.state);
  put($("sat-zone"), `Times are local to this browser (${Intl.DateTimeFormat().resolvedOptions().timeZone}).`);

  /** Replace children only if what they show has changed, so that focus and presses are not lost. */
  function fill(box, key, build) {
    key = JSON.stringify(key);
    if (box.dataset.key === key) return;
    box.dataset.key = key;
    box.replaceChildren(...build());
  }

  function show(part) {
    V.part = part;
    document.querySelectorAll("[data-part]").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.part === part)));
    $("sat-tv").hidden = part !== "tv";
    $("sat-track").hidden = part !== "track";
    map.redraw();
    render();
  }
  document.querySelectorAll("[data-part]").forEach((b) => b.addEventListener("click", () => show(b.dataset.part)));

  // What is missing before anything can be pointed

  function goTo(view, then) {
    if (location.hash !== "#" + view) window.addEventListener("hashchange", () => then(), { once: true });
    location.hash = view;
  }
  function renderProblem() {
    const text = V.tv?.problem || V.passes?.problem || V.tv?.error || "";
    const site = cfg("site.latitude") === undefined || cfg("site.longitude") === undefined;
    const aligned = cfg("orientation.aligned", false);
    $("sat-problem").hidden = !text;
    fill($("sat-problem"), [text, site, aligned], () => [
      el("p", {}, sentence(text)),
      site ? action("Enter the site in Config", () => goTo("config", async () => {
        await ctx.loadConfig();
        $("c-site-latitude")?.focus();
      }), "primary") : null,
      aligned ? null : action("Go to the alignment scan", () => goTo("scan", () => $("satscan").scrollIntoView()), site ? "" : "primary"),
    ].filter(Boolean));
  }

  // TV satellites

  async function loadTv() {
    try { V.tv = await api("GET", "tv"); }
    catch (error) { V.tv = { satellites: [], error: error.status === 404 ? "This service offers no satellite lock." : sentence(error.message) }; }
    if (V.chosen) V.chosen = V.tv.satellites.find((s) => same(s, V.chosen)) || null;
    render();
  }
  function reason(s) {
    const l = limits();
    if (typeof s.el !== "number") return "position unknown";
    if (s.el < 0) return "below the horizon";
    if (s.dish_el < l.el_min) return `too low, the limit is ${l.el_min} deg`;
    if (s.dish_el > l.el_max) return `too high, the limit is ${l.el_max} deg`;
    return "in the blocked azimuth range";
  }
  function renderTvList() {
    $("tv-list-problem").hidden = !V.tv?.list_problem;
    put($("tv-list-problem"), sentence(V.tv?.list_problem || ""));
    const list = V.tv?.satellites || [], wanted = $("tv-filter").value.trim().toLowerCase();
    const hits = list.filter((s) => `${s.name} ${position(s.longitude)} ${position(s.longitude).replace(" ", "")}`.toLowerCase().includes(wanted));
    fill($("tv-list"), [hits, V.chosen, S.frame, limits(), !!V.tv, V.tv?.error], () => {
      if (!V.tv) return [hint("Loading.")];
      if (!hits.length) return [hint(list.length ? "No satellite matches the filter." : "No list of satellites.")];
      return [el("table", {}, header("Name", "Position", `Azimuth, ${S.frame}`, "Elevation", ""), el("tbody", {}, ...hits.map((s) =>
        el("tr", { "aria-selected": String(!!same(s, V.chosen)), className: s.within_reach ? "" : "away" },
          ...[s.name, position(s.longitude), fixed(direction(s)), fixed(s.el)].map((t) => el("td", {}, t)),
          el("td", {}, s.within_reach ? action("Select", () => { V.chosen = s; say($("tv-msg"), ""); render(); $("tv-lock").focus(); })
            : V.tv.problem ? "" : reason(s))))))];
    });
  }
  $("tv-filter").addEventListener("input", renderTvList);

  $("tv-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!V.chosen) return;
    const { volts, tone } = event.target.elements, body = { longitude: V.chosen.longitude };
    if (volts.value) body.volts = Number(volts.value);
    if (tone.value) body.tone = tone.value === "on";
    await run($("tv-msg"), $("tv-lock"), () => api("POST", "tv/lock", body));
    render();
  });
  $("tv-form").addEventListener("change", () => render());
  $("tv-refine").querySelector("button").addEventListener("click", (e) =>
    run($("tv-refine-msg"), e.target, () => api("POST", "imu/refine"), "Applied.").then(() => ctx.refined()));
  $("tv-cancel").addEventListener("click", (e) => run($("tv-msg"), e.target, () => api("POST", "tv/cancel")));

  const map = new Heatmap($("tv-heat"), {
    read: (at) => put($("tv-read"), at ? `az ${fixed(shown(at.az, at.el))} (${S.frame})  el ${fixed(at.el)}  ${at.point ? `rf ${at.point.rf} adc` : "no reading here"}` : ""),
    region: () => {}, pick: () => { map.picked = V.lock.peak || null; },
  });
  /** Show the scan of the lock. The Scan view already follows it while it runs. */
  async function loadMap() {
    const id = V.lock.scan_id;
    $("tv-map").hidden = !id;
    if (!id) return;
    const place = (spec) => {
      map.view = { az_min: spec.az_min - 2, az_max: spec.az_max + 2, el_min: spec.el_min - spec.el_step, el_max: spec.el_max + spec.el_step };
    };
    if (S.scan?.id === id && S.points.length) {
      if (V.mapId !== id) { map.auto = true; place(S.scan.spec); V.mapId = id; }
      map.setPoints(S.points, S.scan.spec.el_step, [S.scan.spec.az_min, S.scan.spec.az_max]);
      return;
    }
    if (V.mapId === id || V.loading === id) return;
    V.loading = id;
    map.setPoints([], 1);
    try {
      const points = parsePoints(await api("GET", scanPath(id, "/points.csv")));
      const spec = S.scans.find((m) => m.id === id)?.spec;
      if (V.lock.scan_id !== id || !spec || !points.length) return;
      V.mapId = id;
      map.auto = true;
      place(spec);
      map.setPoints(points, spec.el_step, [spec.az_min, spec.az_max]);
    } catch { /* the state says what matters; the map is only an addition */ }
    finally { V.loading = null; }
  }

  function renderLock(s) {
    const lock = V.lock, [text, color] = LOCK[lock.state] || [lock.state, ""], p = lock.peak;
    put($("tv-state"), text);
    $("tv-state").className = "bigstate " + color;
    put($("tv-message"), sentence(lock.message));
    // A neighbour in the beam can be the source while the chosen satellite is silent.
    $("tv-others").hidden = !lock.others?.length;
    if (lock.others?.length) put($("tv-others"), `Could also be: ${lock.others.join(", ")}`);
    const running = locking() && S.progress?.id === lock.scan_id && S.progress?.state === "running";
    $("tv-prog").hidden = !running;
    if (running) $("tv-prog").value = S.progress.percent / 100;
    const live = ["locked", "signal_lost"].includes(lock.state);
    const rf = live ? lock.rf ?? null : null, back = lock.background ?? null;
    const setup = lock.setup, t = setup?.transponder;
    $("tv-unconfirmed").hidden = !setup;
    facts($("tv-facts"), !lock.satellite ? [] : [
      ["Satellite", lock.satellite.name, ""], ["Position", position(lock.satellite.longitude), ""],
      ...(setup ? [["Transponder", t ? `${Math.round(t.mhz)} ${t.pol}, ${t.symbol_rate} ${t.standard}` : "none known", ""],
        ["LNB", `${setup.volts} V, tone ${setup.tone ? "on" : "off"}`, ""],
        ["Receiver", setup.tuned ? `${setup.if_mhz} MHz` : "not tuned", ""]] : []),
      ...(p ? [[`Peak, azimuth, ${S.frame}`, fixed(shown(p.az, p.el)), ""], ["Peak, elevation", fixed(p.el), ""],
        ["Peak above background", `${fixed(p.level, 0)} adc, SNR ${fixed(p.snr, 0)}`, ""]] : []),
      ...(rf !== null ? [["Signal now", `${rf} adc`, S.online ? "" : "old"]] : []),
      ...(back !== null ? [["Background", `${fixed(back, 0)} adc`, ""]] : []),
      ...(rf !== null && back !== null ? [["Above background", `${fixed(rf - back, 0)} adc`, ""]] : []),
      ...(p && !lock.others?.length ? [["Others in the beam", "none listed", ""]] : []),
    ]);
    // The peak tells the direction of the unit better than the compass does; nothing changes without a click.
    const offer = lock.state === "locked" ? S.imu?.orientation?.refinement : null;
    $("tv-refine").hidden = !offer;
    if (offer) put($("tv-refine").firstElementChild, `The peak suggests a heading offset of ${fixed(offer.heading_offset)} deg, ${fixed(Math.abs(offer.difference))} deg from the one in use.`);
    $("tv-cancel").hidden = !locking() && !live;
    put($("tv-cancel"), live ? "Release" : "Cancel");
    put($("tv-chosen"), V.chosen ? `${V.chosen.name}, ${position(V.chosen.longitude)}` : "Select a satellite in the list.");
    const { volts, tone } = $("tv-form").elements, auto = V.chosen?.setup;
    put($("tv-setup"), !auto ? "" : volts.value || tone.value
      ? `Automatic would be ${auto.text}. Your choice wins; the receiver is tuned to match if it can be.` : `${auto.text}.`);
    $("tv-lock").disabled = !V.chosen || locking() || !!V.tv?.problem;
    if (!s) return;
    const dish = age("az") || age("el") ? null : { az: s.az.value, el: s.el.value };
    const look = JSON.stringify([dish, p, S.frame, directed(), offset(), limits(), $("cmap").value]);
    if (V.look === look) return;
    V.look = look;
    Object.assign(map, { dish, picked: p || null, frame: directed() ? S.frame : "dish", offset: Math.round(offset() * 10) / 10, limits: limits(), cmap: $("cmap").value });
    map.redraw();
  }

  // Search

  async function loadGroups() {
    try {
      const { groups } = await api("GET", "track/groups");
      $("groups-list").replaceChildren(...groups.map((g) => action(g.label, (button) =>
        find(button, `track/groups/${encodeURIComponent(g.id)}`, g.label))));
      V.groups = true;
    } catch (error) { if (error.status !== 404) say($("track-find-msg"), sentence(error.message), "err"); }
  }
  async function find(button, path, title) {
    const found = await run($("track-find-msg"), button, () => api("GET", path), (r) => r.message ? sentence(r.message) : "");
    if (!found) return;
    V.results = { title, list: found.results, source: found.source };
    renderResults();
  }
  $("track-find").addEventListener("submit", (event) => {
    event.preventDefault();
    const q = event.target.elements.q.value.trim();
    if (!q) { say($("track-find-msg"), "Enter a name or a catalogue number.", "err"); return; }
    find(event.submitter, `track/search?q=${encodeURIComponent(q)}`, `"${q}"`);
  });
  function dataAge(epoch) {
    const s = Date.now() / 1000 - Date.parse(/Z|[+-]\d\d:?\d\d$/.test(epoch) ? epoch : epoch + "Z") / 1000;
    if (!Number.isFinite(s)) return "unknown";
    return s < 0 ? "current" : s < 172800 ? `${Math.round(s / 3600)} h` : `${Math.round(s / 86400)} days`;
  }
  function renderResults() {
    const r = V.results;
    if (!r) return;
    fill($("track-results"), [r, V.sat?.id], () => {
      if (!r.list.length) return [hint(`Nothing found for ${r.title}.`)];
      const more = r.list.length > LISTED ? `, the first ${LISTED} are shown` : "";
      return [hint(`${r.list.length} found for ${r.title}${more}.${r.source === "cache" ? " From stored data." : ""}`),
        el("table", {}, header("Name", "Number", "Age of the data", ""), el("tbody", {}, ...r.list.slice(0, LISTED).map((s) =>
          el("tr", { "aria-selected": String(s.id === V.sat?.id) }, el("td", {}, s.name), el("td", {}, s.id), el("td", {}, dataAge(s.epoch)),
            el("td", {}, action("Select", () => select(s)))))))];
    });
  }

  // The selected satellite and its passes

  function select(sat) {
    Object.assign(V, { sat, passes: null, pass: 0, at: 0 });
    say($("track-msg"), "");
    renderResults();
    loadPasses().then(() => { if (V.sat === sat) $("track-panel").scrollIntoView({ block: "nearest" }); });
    render();
  }
  async function loadPasses() {
    const sat = V.sat;
    if (!sat || V.asking) return;
    V.asking = true;
    V.at = now();
    if (!V.passes) say($("pass-msg"), "Working out the passes", "wait");
    try {
      const found = await api("GET", `track/passes/${encodeURIComponent(sat.id)}?hours=24`);
      if (V.sat !== sat) return;
      const end = V.passes?.passes[V.pass]?.end;
      V.passes = found;
      // The chosen pass stays chosen; the end identifies it, as the start of a running pass is now.
      V.pass = Math.max(0, found.passes.findIndex((p) => Math.abs(p.end - end) < 60));
      say($("pass-msg"), found.message ? sentence(found.message) : "", "wait");
    } catch (error) { if (V.sat === sat) say($("pass-msg"), sentence(error.message), "err"); }
    finally {
      V.asking = false;
      if (V.sat !== sat) loadPasses();
    }
    render();
  }
  /** Where a pass is at a time, between the two nearest points of its path, or null. */
  function along(pass, t) {
    const i = pass?.path.findIndex((p) => p[0] >= t);
    if (!(i > 0)) return null;
    const a = pass.path[i - 1], b = pass.path[i], f = (t - a[0]) / (b[0] - a[0] || 1);
    const turn = (k) => a[k] === null ? null : mod(a[k] + (mod(b[k] - a[k] + 180) - 180) * f), line = (k) => a[k] === null ? null : a[k] + (b[k] - a[k]) * f;
    return { compass_az: turn(1), el: line(2), dish_az: turn(3), dish_el: line(4) };
  }
  const edge = (pass, t) => { const p = along(pass, t); return p && [t, p.compass_az, p.el]; };
  const followed = () => tracking() && V.track.satellite?.id === V.sat?.id;
  function positionNow() {
    if (followed() && V.track.now) return { ...V.track.now, live: true };
    const t = now(), found = V.passes?.passes.map((p) => along(p, t)).find(Boolean);
    return found ? { ...found, live: true } : V.passes?.now || null;
  }
  const span = ([a, b]) => `${time(a)} to ${time(b)}`;

  function renderPasses() {
    $("track-panel").hidden = !V.sat;
    if (!V.sat) return;
    put($("track-name"), `${V.sat.name}, number ${V.sat.id}`);
    const found = V.passes, list = found?.passes || [], day = (ts) => new Date(ts * 1000).toDateString();
    const at = positionNow();
    put($("track-now"), !at ? "" : `Now: azimuth ${fixed(direction(at))} (${S.frame}), elevation ${fixed(at.el)} deg${at.range_km ? `, ${Math.round(at.range_km)} km away` : ""}`
      + `${at.el < 0 ? ", below the horizon" : ""}.${at.live ? "" : ` As of ${time(V.at)}.`}`);
    fill($("pass-list"), [list.map((p) => [p.start, p.end, p.max_el, p.reachable]), V.pass, !!found, found?.problem], () => {
      if (!found) return [];
      if (!list.length) return [hint("No pass above the horizon in the next 24 hours.")];
      return [el("table", {}, header("Start", "Duration", "Highest", "Within reach", ""), el("tbody", {}, ...list.map((p, i) =>
        el("tr", { "aria-selected": String(i === V.pass), className: p.reachable.length ? "" : "away" },
          el("td", {}, day(p.start) === day(Date.now() / 1000) ? time(p.start) : stamp(p.start)), el("td", {}, duration(p.end - p.start)),
          el("td", {}, `${fixed(p.max_el, 0)} deg`),
          el("td", {}, ...(p.reachable.length ? p.reachable.map((r) => el("div", {}, span(r))) : [found.problem ? "unknown" : "not within reach"])),
          el("td", {}, action("Show", () => { V.pass = i; render(); }))))))];
    });
    const pass = list[V.pass], l = limits(), s = S.snap;
    const dish = s && directed() && !age("az") && !age("el") ? look(s.az.value, s.el.value) : null;
    const tenth = (v) => (v === undefined || v === null ? null : +v.toFixed(1));
    redrawIfChanged("sky", {
      id: V.sat.id, start: pass?.start, end: pass?.end, limits: l, offset: directed() ? offset() : null, elOffset: cfg("orientation.el_offset", 0),
      reachable: pass?.reachable, path: pass?.path.length, sat: at && at.el >= 0 ? { compass: tenth(at.compass_az), el: tenth(at.el) } : null,
      dish: dish && { compass: tenth(dish.compass), el: tenth(dish.el) },
    }, (canvas, state) => drawSky(canvas, { ...state, path: pass?.path || [], label: time,
      reachable: (pass?.reachable || []).map(([a, b]) => [edge(pass, a), ...pass.path.filter(([t]) => t > a && t < b), edge(pass, b)].filter(Boolean)) }));
    put($("sky-note"), (pass ? `Pass of ${stamp(pass.start)}. ` : "")
      + "Compass frame, centre is overhead. Bold: within reach. Hatched: the dish cannot point there. Amber: satellite. Green: dish."
      + (directed() ? "" : " Not aligned: what is within reach is not known."));
  }

  // Tracking

  $("track-start").addEventListener("click", async (e) => {
    const { id } = V.sat;
    await run($("track-msg"), e.target, () => api("POST", "track/start", { id }));
    render();
  });
  $("track-stop").addEventListener("click", (e) => run($("track-msg"), e.target, () => api("POST", "track/stop")));

  function renderTrack(s) {
    const t = V.track, [text, color] = TRACK[t.state] || [t.state, ""], active = tracking();
    put($("track-state"), text);
    $("track-state").className = "bigstate " + color;
    const until = t.next_start ?? t.ends;
    $("track-count").hidden = !active || !until;
    if (until) put($("track-count"), `${t.next_start ? "Starts" : "Ends"} in ${clock(until - now())}`);
    put($("track-message"), sentence(t.message));
    const both = (az, elevation) => `${fixed(az)} / ${fixed(elevation)}`;
    facts($("track-facts"), !active ? [] : [
      ["Satellite", t.satellite?.name || "--", ""],
      ...(t.now ? [[`Predicted, ${S.frame} az / el`, both(direction(t.now), S.frame === "compass" ? t.now.el : t.now.dish_el), ""]] : []),
      ...(s ? [[`Dish, ${S.frame} az / el`, both(s.az.value === null ? null : shown(s.az.value),
        s.el.value === null ? null : S.frame === "compass" && s.az.value !== null ? look(s.az.value, s.el.value).el : s.el.value), age("az") || age("el")]] : []),
      ...(typeof t.error_deg === "number" ? [["Pointing error", `${fixed(t.error_deg)} deg`, ""]] : []),
      ...(t.now?.range_km ? [["Distance", `${Math.round(t.now.range_km)} km`, ""]] : []),
      ...(t.next_start ? [["Start", time(t.next_start), ""]] : []),
      ...(t.ends ? [["Within reach until", time(t.ends), ""]] : []),
      ...(t.rf !== null && t.rf !== undefined ? [["RF level", `${t.rf} adc`, ""]] : []),
    ]);
    $("track-stop").hidden = !active;
    $("track-start").hidden = active && (!V.sat || followed());
    const missing = V.passes?.problem || V.tv?.problem;
    $("track-start").disabled = !V.sat || !!missing;
    put($("track-why"), "Track is off until this is solved: " + (missing || ""));
    $("track-why").hidden = !V.sat || !missing || $("track-start").hidden;
    put($("track-pick"), V.sat ? V.sat.name : "Find a satellite and select it.");
    $("track-pick").hidden = active && followed();
  }

  // Together

  function render(s = S.snap) {
    if (S.view !== "satellites") return;
    renderProblem();
    if (V.part === "tv") { renderTvList(); renderLock(s); }
    else {
      renderPasses();
      renderTrack(s);
      const last = V.passes?.passes[0];
      if (V.sat && S.online && !V.asking && (now() - V.at > 60 || last && last.end < now() && now() - V.at > 10)) loadPasses();
    }
  }
  function takeLock(data) { V.lock = data; loadMap(); render(); }
  function takeTrack(data) {
    V.track = data;
    // After a reload, the satellite being tracked is the one to show.
    if (!V.sat && tracking() && data.satellite) { V.sat = data.satellite; loadPasses(); }
    render();
  }
  /** Read everything again: after connecting and when the view is opened. */
  async function load() {
    loadTv();
    if (!V.groups) loadGroups();
    await Promise.all([["tv/state", takeLock], ["track/state", takeTrack]].map(([path, take]) =>
      api("GET", path).then(take).catch(() => {}))); // a service without the feature has said so in the list
    if (!V.opened && tracking() && !locking()) show("track");
    V.opened = true;
  }
  show("tv");
  return {
    load, render, takeLock, takeTrack, loadMap,
    /** Show the part that is in use when the view is opened. */
    open() { if (tracking() && !locking()) show("track"); else if (locking()) show("tv"); load(); },
    /** The locked or tracked satellite for the instruments, or null. */
    mark() {
      if (tracking() && V.track.satellite) {
        const n = V.track.now, up = n && n.el >= 0;
        return { text: `${V.track.satellite.name}, ${TRACK[V.track.state][0].toLowerCase()}`, az: up ? n.dish_az : null, el: up ? n.dish_el : null };
      }
      const { state, satellite, peak } = V.lock;
      if (!satellite || !["scanning", "pointing", "locked", "signal_lost"].includes(state)) return null;
      const others = V.lock.others?.length ? ` (could also be ${V.lock.others.join(", ")})` : "";
      return { text: `${satellite.name}, ${LOCK[state][0].toLowerCase()}${others}`, az: peak?.az ?? null, el: peak?.el ?? null };
    },
  };
}

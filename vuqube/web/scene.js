// The 3D view: the dish under its sky, seen from outside or along its boresight.
// The elevation axis of the dish is the origin, so that directions on the dome are exact.
import { C, MONO, SANS, mod } from "./instruments.js";
import { IDENTITY, Painter, Solid, add, dot, lookAt, mul, perspective, rgb, rotation, sky, turn } from "./gl.js";
import { angles, baseMatrix, boresight, joints } from "./pose.js";

const RAD = Math.PI / 180;
const R = 6, FLOOR = -1.35; // radius of the dome and height of the ground, in units of the model
const POLL = 4; // s between questions for the scene
const HOME = { yaw: null, pitch: 22, zoom: 1.08 };
const UP = [0, 0, 1];
const num = (v) => typeof v === "number";
const clamp = (v, lo, hi) => Math.min(hi, Math.max(lo, v));
const COLOR = Object.fromEntries(Object.entries({ ...C, white: "#ffffff", edge: "#c2787a" }).map(([k, v]) => [k, rgb(v)]));

/** Points from f(from) to f(to) in steps of at most `step`. */
function trail(from, to, step, f) {
  const n = Math.max(1, Math.ceil(Math.abs(to - from) / step));
  return Array.from({ length: n + 1 }, (_, i) => f(from + ((to - from) * i) / n));
}
const onDome = (compass, el, r = R) => sky(compass, el).map((v) => v * r);
const separation = (a, b) => Math.acos(clamp(dot(sky(...a), sky(...b)), -1, 1)) / RAD;

// The model. At azimuth 0 and elevation 0 it looks along +y, which is also where the coax connector is.

function buildBase() {
  const s = new Solid(), body = rgb("#4a5b60"), dark = rgb("#2a3538"), metal = rgb("#d8d3bd");
  for (const a of [45, 135, 225, 315]) s.lathe([[0, FLOOR], [0.13, FLOOR], [0.13, -1.27], [0, -1.27]], dark, { origin: [Math.sin(a * RAD) * 0.78, Math.cos(a * RAD) * 0.78, 0], sides: 16 });
  s.lathe([[0, -1.27], [0.98, -1.27], [1.04, -1.22], [1.04, -1.0], [0.96, -0.92], [0, -0.92]], body, { sides: 64 });
  s.lathe([[1.045, -1.14], [1.045, -1.09]], dark, { sides: 64 });
  // The coax connector and the start of its cable.
  s.box([0, 1.05, -1.1], [0.15, 0.06, 0.1], dark);
  s.lathe([[0, 0], [0.085, 0], [0.085, 0.13], [0.055, 0.13], [0.055, 0.24], [0, 0.24]], metal, { origin: [0, 1.1, -1.1], axis: [0, 1, 0], sides: 6 });
  const cable = [[0, 1.32, -1.1], [0, 1.5, -1.12], [0.03, 1.64, -1.2], [0.1, 1.78, -1.29], [0.22, 1.95, -1.31], [0.42, 2.12, -1.31]];
  for (let i = 1; i < cable.length; i++) s.bar(cable[i - 1], cable[i], 0.035, rgb("#161c1e"));
  return s;
}
function buildTurntable() {
  const s = new Solid(), body = rgb("#66797e"), arm = rgb("#82959a"), dark = rgb("#364448");
  s.lathe([[0, -0.92], [0.8, -0.92], [0.8, -0.82], [0.74, -0.78], [0, -0.78]], body, { sides: 64 });
  for (const x of [-0.46, 0.46]) {
    s.quad([x, -0.42, -0.78], [x, 0.2, -0.78], [x, 0.11, 0.13], [x, -0.11, 0.13], arm);
    s.box([x, -0.11, -0.72], [0.045, 0.33, 0.06], arm);
    s.bar([x, -0.38, -0.74], [x, -0.04, 0.08], 0.045, arm).bar([x, 0.17, -0.74], [x, 0.04, 0.08], 0.045, arm);
    s.lathe([[0, -0.08], [0.13, -0.08], [0.13, 0.08], [0, 0.08]], dark, { origin: [x, 0, 0], axis: [1, 0, 0], sides: 24 });
  }
  s.box([0, -0.38, -0.6], [0.2, 0.17, 0.18], dark); // the motor
  s.box([0, 0.62, -0.775], [0.03, 0.1, 0.012], rgb("#dfe7e1")); // where the front is
  return s;
}
function buildReflector() {
  const s = new Solid(), white = rgb("#cdd5d1"), back = rgb("#a9b5b2"), arm = rgb("#6d7f84"), dark = rgb("#364448");
  const front = 0.16, focus = 1.02, rim = 1.16, bowl = (r) => front + (r * r) / (4 * focus);
  const radii = [0, 0.15, 0.3, 0.45, 0.6, 0.75, 0.9, 1.03, rim];
  s.lathe(radii.map((r) => [r, bowl(r)]), white, { axis: [0, 1, 0], sides: 64, smooth: true });
  s.lathe(radii.map((r) => [r, bowl(r) - 0.045]), back, { axis: [0, 1, 0], sides: 64, smooth: true });
  s.lathe([[rim, bowl(rim) - 0.05], [rim + 0.025, bowl(rim) - 0.02], [rim, bowl(rim) + 0.005]], white, { axis: [0, 1, 0], sides: 64 });
  s.box([0, 0.03, 0], [0.42, 0.07, 0.1], dark).box([0, 0.06, 0], [0.09, 0.06, 0.5], arm); // the axle and a rib
  // The arm from the lower rim to the LNB at the focus.
  const at = front + focus, foot = [0, bowl(rim) - 0.03, -rim + 0.02], head = [0, at + 0.12, -0.13];
  s.bar([0, 0.1, -0.5], foot, 0.05, arm).bar(foot, head, 0.045, arm);
  s.lathe([[0.15, -0.09], [0.15, -0.02], [0.075, 0.05], [0.075, 0.2], [0.12, 0.2], [0.12, 0.5], [0, 0.5]], dark, { origin: [0, at, 0], axis: [0, 1, 0], sides: 28 });
  s.lathe([[0, -0.085], [0.145, -0.085]], rgb("#e3dcc4"), { origin: [0, at, 0], axis: [0, 1, 0], sides: 28 });
  return s;
}

export function sceneView(ctx) {
  const { S, $, put, api, facts, fixed, age, limits, now, cfg, imu } = ctx;
  const canvas = $("dome"), overlay = $("scene-text"), g = overlay.getContext("2d");
  const V = {
    mode: "orbit", cam: { ...HOME }, fov: 26, scene: null, at: -1e9, asking: false, painter: null, failed: false,
    shape: {}, keys: {}, show: null, frame: 0, last: 0,
  };

  // Where everything is

  /** What the dish and the service say now, as targets for the drawing. */
  function state() {
    const s = S.snap, q = imu.pose(), level = S.imu?.placing?.level;
    // Until a run has measured the lean it is shown, but directions do not allow for it.
    const lean = q.corrected || !level ? {} : { tx: level.tilt * Math.sin(level.direction * RAD), ty: level.tilt * Math.cos(level.direction * RAD) };
    return { ...q, ...lean, zero: q.known ? q.zero : 0, az: s && num(s.az.value) ? s.az.value : null, el: s && num(s.el.value) ? s.el.value : null,
      old: !s || !!age("az") || !!age("el") };
  }
  /** Compass and elevation of the boresight, and the matrices of the turning parts. */
  function pose(q) {
    const base = baseMatrix(q), dir = boresight(q, q.az ?? 0, q.el ?? 30, base);
    // The joints of the model follow from the direction, so that the beam is exact.
    const own = joints(base, dir), table = mul(base, rotation(UP, -own.az));
    return { base, table, reflector: mul(table, rotation([1, 0, 0], own.el)), dir, ...angles(dir) };
  }
  /** The tracked object now: on its path, or as the service gave it. */
  function target() {
    const t = V.scene?.target, path = V.scene?.path || [], ts = now();
    if (!t || !num(t.compass_az) || !num(t.el)) return null;
    const i = path.findIndex((p) => p[0] >= ts);
    if (i < 1) return t;
    const a = path[i - 1], b = path[i], f = (ts - a[0]) / (b[0] - a[0] || 1);
    return { ...t, compass_az: mod(a[1] + (mod(b[1] - a[1] + 180) - 180) * f), el: a[2] + (b[2] - a[2]) * f };
  }

  async function load() {
    if (V.asking || !S.online || performance.now() / 1000 - V.at < POLL) return;
    V.asking = true;
    try { V.scene = await api("GET", "scene", null, 15000); } catch { /* the last scene stays; the notes say what is missing */ }
    V.asking = false;
    V.at = performance.now() / 1000;
    render();
  }

  // Shapes

  function start() {
    try { V.painter = new Painter(canvas); } catch { V.failed = true; $("scene-none").hidden = false; return; }
    const p = V.painter, W = V.shape = {}, ring = (el, r = R) => trail(0, 360, 5, (c) => onDome(c, el, r));
    V.keys = {};
    W.base = p.solid(buildBase()); W.table = p.solid(buildTurntable()); W.reflector = p.solid(buildReflector());
    const disc = new Solid().lathe([[0, FLOOR - 0.01], [R, FLOOR - 0.01]], rgb("#1d2a2d"), { sides: 96 });
    W.floor = p.solid(disc);
    const flat = (r) => trail(0, 360, 5, (c) => [Math.sin(c * RAD) * r, Math.cos(c * RAD) * r, FLOOR]);
    const spoke = (c, a, b) => [a, b].map((r) => [Math.sin(c * RAD) * r, Math.cos(c * RAD) * r, FLOOR]);
    W.ground = p.lines([flat(2), flat(4), ...Array.from({ length: 12 }, (_, i) => spoke(i * 30, 1.3, R))]);
    W.edge = p.lines([flat(R), ...Array.from({ length: 36 }, (_, i) => spoke(i * 10, R, i % 3 ? R - 0.12 : R - 0.28))]);
    W.north = p.lines([spoke(0, 1.3, R)]);
    const grid = (step, most) => [
      ...trail(step, 90 - step, step, (e) => ring(e)),
      ...trail(0, 360 - step, step, (c) => trail(0, most, 4, (e) => onDome(c, e)))];
    W.grid = p.lines([...[30, 60].map((e) => ring(e)), ...Array.from({ length: 12 }, (_, i) => trail(0, 90, 4, (e) => onDome(i * 30, e)))]);
    W.fine = p.lines(grid(5, 85));
    W.horizon = p.lines([ring(0)]);
    // The beam looks along +y from the reflector; its width is set when it is drawn.
    W.axis = p.lines([[[0, 0.35, 0], [0, R, 0]]]);
    W.cone = p.solid(new Solid().lathe([[0.02, 0.2], [1, R]], [1, 1, 1], { axis: [0, 1, 0], sides: 40 }));
    W.foot = p.lines([trail(0, 360, 10, (a) => [Math.cos(a * RAD), R, Math.sin(a * RAD)])]);
  }
  /** Build a shape again only if what it shows has changed. */
  function keep(name, key, build) {
    key = JSON.stringify(key);
    if (V.keys[name] === key) return;
    V.keys[name] = key;
    build();
  }
  function shapes() {
    const p = V.painter, W = V.shape, l = limits(), scene = V.scene, raise = V.show.raise;
    // The reach of the dish in its own frame: azimuth grows clockwise from +y.
    keep("reach", [l, +raise.toFixed(1)], () => {
      const lo = l.el_min - raise, hi = l.el_max - raise, at = (az, el, r = R) => onDome(az, el, r);
      W.limits = p.lines([lo, hi].map((el) => trail(l.az_min, l.az_max, 3, (az) => at(az, el)))
        .concat([l.az_min, l.az_max].map((az) => trail(lo, hi, 3, (el) => at(az, el)))));
      const band = new Solid(), zone = new Solid(), low = 0;
      const patch = (solid, from, to, a, b, r) => {
        const n = Math.ceil((to - from) / 4), m = Math.ceil((b - a) / 5), X = (i) => from + ((to - from) * i) / n, Y = (k) => a + ((b - a) * k) / m;
        for (let i = 0; i < n; i++) for (let k = 0; k < m; k++) solid.quad(at(X(i), Y(k), r), at(X(i + 1), Y(k), r), at(X(i + 1), Y(k + 1), r), at(X(i), Y(k + 1), r), [1, 1, 1]);
      };
      patch(band, l.az_min, l.az_max, lo, hi, R * 0.998);
      patch(zone, l.az_max - 360, l.az_min, low, hi, R * 0.996);
      W.band = p.solid(band, W.band);
      const floor = (az, r) => [Math.sin(az * RAD) * r, Math.cos(az * RAD) * r, FLOOR + 0.004];
      zone.quad(floor(l.az_min, 1.25), floor(l.az_min, R), floor(l.az_max, R), floor(l.az_max, 1.25), [1, 1, 1]);
      W.zone = p.solid(zone, W.zone);
      W.zoneEdge = p.lines([l.az_min, l.az_max - 360].flatMap((az) => [trail(low, hi, 3, (el) => at(az, el)), [floor(az, 1.25), floor(az, R)]])
        .concat([trail(l.az_max - 360, l.az_min, 2, (az) => at(az, hi))]), W.zoneEdge);
    });
    const arc = scene?.arc || [], path = scene?.path || [];
    keep("arc", arc, () => { W.arc = p.lines([arc.filter(([, el]) => el >= 0).map(([c, el]) => onDome(c, el))], W.arc); });
    keep("path", [path], () => {
      const up = path.filter((q) => q[2] >= 0), fine = [];
      for (let i = 1; i < up.length; i++) {
        const [, a, e] = up[i - 1], [, b, f] = up[i], by = mod(b - a + 180) - 180;
        fine.push(...trail(0, 1, 0.25, (t) => onDome(a + by * t, e + (f - e) * t)).slice(i > 1 ? 1 : 0));
      }
      W.path = p.lines([fine], W.path);
    });
  }

  // Drawing

  /** The camera, and a function from a point to the canvas in CSS pixels, null behind the eye. */
  function camera(view) {
    const w = canvas.clientWidth, h = canvas.clientHeight, aspect = w / h;
    let eye, look, fov;
    if (V.mode === "boresight") {
      eye = [0, 0, 0];
      // The narrower side has the chosen angle of view.
      fov = aspect >= 1 ? V.fov : 2 * Math.atan(Math.tan((V.fov * RAD) / 2) / aspect) / RAD;
      look = lookAt(eye, view.dir);
    } else {
      fov = 36;
      const far = (16.5 * Math.max(1, 1.27 / aspect)) / V.cam.zoom, { yaw, pitch } = V.cam;
      // Close up, the camera turns about the dish; far out, about the middle of the dome.
      const centre = [0, 0, clamp(1.75 - (V.cam.zoom - 1) * 1.4, -0.3, 1.75)];
      eye = add(centre, sky(yaw ?? 0, pitch), far);
      look = lookAt(eye, centre);
    }
    const matrix = mul(perspective(fov, aspect, V.mode === "boresight" ? 0.05 : 0.3, 80), look);
    const place = (p) => {
      const cw = matrix[3] * p[0] + matrix[7] * p[1] + matrix[11] * p[2] + matrix[15];
      if (cw <= 0.01) return null;
      const q = turn(matrix, p);
      return [((q[0] + matrix[12]) / cw * 0.5 + 0.5) * w, (0.5 - (q[1] + matrix[13]) / cw * 0.5) * h];
    };
    return { matrix, eye, look, place, w, h, focal: h / 2 / Math.tan((fov * RAD) / 2) };
  }

  /** Move what is shown towards the readings. True while it still moves. */
  function follow(goal, dt) {
    if (!V.show || !num(V.show.az) !== !num(goal.az)) { V.show = { ...goal }; return false; }
    const k = matchMedia("(prefers-reduced-motion: reduce)").matches ? 1 : 1 - Math.exp(-dt / 0.22);
    let moving = false;
    for (const name of ["az", "el", "zero", "raise", "tx", "ty"]) {
      const from = V.show[name] ?? goal[name], to = goal[name];
      if (!num(to)) { V.show[name] = to; continue; }
      const by = name === "zero" ? mod(to - from + 180) - 180 : to - from;
      if (Math.abs(by) < 0.03) { V.show[name] = from; continue; }
      V.show[name] = from + by * k;
      moving = true;
    }
    Object.assign(V.show, { known: goal.known, old: goal.old, gravity: goal.gravity, corrected: goal.corrected });
    return moving;
  }

  function draw(time) {
    V.frame = 0;
    if (S.view !== "scene" || document.hidden || !canvas.clientWidth || !canvas.clientHeight) return;
    if (!V.painter && !V.failed) start();
    if (V.failed || V.painter.gl.isContextLost()) return;
    const dt = clamp((time - V.last) / 1000, 0.001, 0.1);
    V.last = time;
    const moving = follow(state(), dt), view = pose(V.show), t = target();
    if (V.cam.yaw === null && V.scene) {
      // Look across the dish towards the arc, a little from the side.
      const arc = V.scene.arc || [], top = arc.reduce((a, b) => (b[1] > (a?.[1] ?? -90) ? b : a), null);
      V.cam.yaw = mod((top ? top[0] : 180) + 180 - 62);
    }
    shapes();
    const cam = camera(view), p = V.painter, W = V.shape, inside = V.mode === "boresight", near = inside ? 1 : 0.35;
    const green = V.show.old || !V.show.known ? COLOR.stale : COLOR.green;
    const beam = V.scene?.beam_deg ?? cfg("satscan.beam_deg", 3), wide = Math.tan((beam / 2) * RAD) * R;
    const spread = [wide, 0, 0, 0, 0, 1, 0, 0, 0, 0, wide, 0, 0, 0, 0, 1];
    // Limits hold against gravity or against the base, as the elevation is measured.
    const reach = V.show.gravity ? rotation(UP, -V.show.zero) : view.base;
    p.begin(cam.matrix, cam.eye);
    p.drawSolid(W.floor, IDENTITY, [...rgb("#182225"), inside ? 0.9 : 0.85]);
    p.drawLines(W.ground, COLOR.line, { width: 1 });
    p.drawLines(W.north, COLOR.line2, { width: 2 });
    p.drawLines(W.edge, COLOR.line2, { width: 1.5 });
    if (!inside) {
      p.drawSolid(W.base, view.base);
      p.drawSolid(W.table, view.table);
      p.drawSolid(W.reflector, view.reflector);
    }
    p.drawSolid(W.band, reach, [...rgb("#7fa3a6"), inside ? 0.07 : 0.055]);
    p.drawSolid(W.zone, reach, [...COLOR.out, 0.5], inside ? 1 : 0.3);
    p.drawLines(inside ? W.fine : W.grid, COLOR.line, { width: 1, near, alpha: 0.9 });
    p.drawLines(W.horizon, COLOR.line2, { width: 1.5, near });
    p.drawLines(W.limits, COLOR.dim, { width: 1.5, near, model: reach });
    p.drawLines(W.zoneEdge, COLOR.edge, { width: 1.5, near, model: reach });
    p.drawLines(W.arc, COLOR.ink, { width: 1.5, near, alpha: 0.75 });
    p.drawLines(W.path, COLOR.amber, { width: 2, near: inside ? 1 : 0.6, dash: 0.22 });
    if (!inside && num(V.show.az) && num(V.show.el)) {
      p.drawSolid(W.cone, mul(view.reflector, spread), [...green, 0.22]);
      p.drawLines(W.axis, green, { width: 2, model: view.reflector });
      p.drawLines(W.foot, green, { width: 2.5, model: mul(view.reflector, spread) });
    }
    if (t && t.el >= 0) {
      W.sight = p.lines([[sky(t.compass_az, t.el).map((v) => v * 0.6), onDome(t.compass_az, t.el)]], W.sight);
      if (!inside) p.drawLines(W.sight, COLOR.amber, { width: 2 });
    }
    annotate(cam, view, t, beam);
    if (moving) request();
  }

  /** Names and marks over the scene, in the order of their importance; what finds no room is left out. */
  function annotate(cam, view, t, beam) {
    const { w, h, place, eye } = cam, scale = Math.min(devicePixelRatio || 1, 2), inside = V.mode === "boresight";
    if (overlay.width !== Math.round(w * scale) || overlay.height !== Math.round(h * scale)) {
      overlay.width = Math.round(w * scale); overlay.height = Math.round(h * scale);
    }
    g.setTransform(scale, 0, 0, scale, 0, 0);
    g.clearRect(0, 0, w, h);
    g.lineJoin = "round"; g.textBaseline = "middle";
    const taken = [];
    const room = (x, y, half, tall = 8) => {
      const box = [x - half - 3, y - tall, x + half + 3, y + tall];
      if (box[0] < 0 || box[2] > w || box[1] < 0 || box[3] > h || taken.some((q) => box[0] < q[2] && box[2] > q[0] && box[1] < q[3] && box[3] > q[1])) return false;
      taken.push(box);
      return true;
    };
    const text = (name, x, y, color, font = `13px ${SANS}`, must = false) => {
      g.font = font; g.textAlign = "center";
      const half = g.measureText(name).width / 2;
      if (must) x = clamp(x, half + 6, w - half - 6);
      if (!room(x, y, half) && !must) return;
      g.lineWidth = 4; g.strokeStyle = C.well; g.strokeText(name, x, y); g.fillStyle = color; g.fillText(name, x, y);
    };
    const line = (x1, y1, x2, y2) => { g.beginPath(); g.moveTo(x1, y1); g.lineTo(x2, y2); g.stroke(); };
    const seen = (p) => { const q = p && place(p); return q && q[0] > -20 && q[0] < w + 20 && q[1] > -20 && q[1] < h + 20 ? q : null; };
    // Names behind the dish are left out when it is seen close up.
    const hidden = (p) => {
      if (inside) return false;
      const to = add(p, eye, -1), k = clamp(-dot(eye, to) / dot(to, to), 0, 1);
      return k < 1 && Math.hypot(...add(eye, to, k)) < 1.1;
    };
    // From outside, what is on the near half of the dome is fainter.
    const back = (p) => inside || dot(p, eye) < 0.05 * R * R;
    const green = V.show.old || !V.show.known ? C.stale : C.green;

    if (inside) ladder(cam, view, line, green, beam, text, room);

    if (t && t.el >= 0) {
      const spot = onDome(t.compass_az, t.el), q = seen(spot);
      const visible = q && q[0] > 12 && q[0] < w - 12 && q[1] > 12 && q[1] < h - 12;
      if (visible) {
        const [x, y] = q;
        g.strokeStyle = C.amber; g.lineWidth = 2.5;
        g.strokeRect(x - 8, y - 8, 16, 16);
        g.fillStyle = C.amber; g.fillRect(x - 1.5, y - 1.5, 3, 3);
        text(V.scene.target.name, x, y + (y > h - 40 ? -22 : 22), C.amber, `700 15px ${SANS}`, true);
      } else if (inside) pointer(cam, spot, view, t, text);
    }
    if (!inside) {
      const far = R + 0.42;
      for (let d = 0; d < 360; d += 30) {
        const name = { 0: "N", 90: "E", 180: "S", 270: "W" }[d], q = seen([Math.sin(d * RAD) * far, Math.cos(d * RAD) * far, FLOOR]);
        if (q && !hidden([Math.sin(d * RAD) * far, Math.cos(d * RAD) * far, FLOOR])) text(name || String(d), q[0], q[1], name ? C.ink : C.dim, name ? `700 18px ${SANS}` : `12px ${MONO}`);
      }
      const plug = seen(turn(view.base, [0, 1.62, -0.92])), l = limits();
      if (plug) text("coax", plug[0], plug[1], C.ink, `700 13px ${SANS}`);
      const reach = V.show.gravity ? rotation(UP, -V.show.zero) : view.base, el = l.el_max - V.show.raise;
      const zone = seen(turn(reach, onDome(0, el + 5)));
      if (zone) text("dead zone", zone[0], zone[1], "#d99a9b");
      for (const limit of [l.el_min, l.el_max]) {
        const spot = turn(reach, onDome(-(V.show.zero - V.cam.yaw - 180 + 52), limit - V.show.raise)), q = seen(spot);
        if (q) text(`${limit}`, q[0], q[1], C.dim, `12px ${MONO}`);
      }
      const high = seen(onDome(V.cam.yaw + 180, 60));
      if (high) text("60", high[0], high[1], C.dim, `12px ${MONO}`);
    }
    for (const s of [...(V.scene?.satellites || [])].filter((q) => q.el >= 0).sort((a, b) => b.el - a.el)) {
      const spot = onDome(s.compass_az, s.el), q = seen(spot);
      if (!q) continue;
      const mine = t && V.scene.target.name === s.name, faint = !back(spot);
      g.globalAlpha = faint ? 0.45 : 1;
      g.fillStyle = within(s) ? C.ink : C.stale;
      if (!mine) { g.beginPath(); g.arc(q[0], q[1], inside ? 4.5 : 3.5, 0, 2 * Math.PI); g.fill(); }
      if (!mine && !hidden(spot)) text(s.name, q[0], q[1] - 15, within(s) ? C.ink : C.stale);
      g.globalAlpha = 1;
    }
    if (V.show.old) text(num(V.show.az) ? "Position of the dish is old" : "Position of the dish is not known", w / 2, h - 22, C.amber, `700 15px ${SANS}`, true);
    else if (V.show.known && S.imu?.placing?.settling) text("Settling: the unit is being moved", w / 2, h - 22, C.amber, `700 15px ${SANS}`, true);
    else if (!V.show.known) text("Direction not known: drawn as if the coax connector looked north", w / 2, h - 22, C.amber, `700 14px ${SANS}`, true);
  }
  function within({ longitude, compass_az, el }) {
    const listed = V.show.known && S.imu?.placing?.satellites?.find((q) => q.longitude === longitude);
    if (listed) return listed.ok;
    const l = limits(), az = mod(compass_az - V.show.zero), up = el + V.show.raise;
    return az >= l.az_min && az <= l.az_max && up >= l.el_min && up <= l.el_max;
  }

  /** Crosshair, beam to scale, and the scales of azimuth and elevation around the boresight. */
  function ladder({ w, h, place, focal }, view, line, green, beam, text, room) {
    const cx = w / 2, cy = h / 2, r = focal * Math.tan((beam / 2) * RAD), known = V.show.known;
    const step = [0.5, 1, 2, 5, 10].find((v) => v >= V.fov / 7) || 10, side = Math.min(w * 0.36, 260), top = 30;
    room(cx, cy, 12, 12);
    g.strokeStyle = C.dim; g.lineWidth = 1; g.font = `12px ${MONO}`;
    for (let e = Math.ceil((view.el - 40) / step) * step; e <= view.el + 40; e += step) {
      const q = place(sky(view.compass, e));
      if (!q || q[1] < top + 24 || q[1] > h - 36 || Math.abs(e) > 89) continue;
      const long = e === 0 ? side : 26;
      for (const s of [-1, 1]) line(cx + s * side, q[1], cx + s * (side - long), q[1]);
      for (const s of [-1, 1]) {
        room(cx + s * (side + 16), q[1], 14);
        g.textAlign = s < 0 ? "right" : "left"; g.lineWidth = 4; g.strokeStyle = C.well;
        g.strokeText(String(+e.toFixed(1)), cx + s * (side + 7), q[1]);
        g.fillStyle = C.ink; g.fillText(String(+e.toFixed(1)), cx + s * (side + 7), q[1]);
        g.strokeStyle = C.dim; g.lineWidth = 1;
      }
    }
    // The azimuth scale, spread as at the elevation of the boresight.
    g.fillStyle = "#0d1314d0"; g.fillRect(0, 0, w, top + 12);
    line(0, top + 12, w, top + 12);
    const wideStep = [1, 2, 5, 10, 15, 30].find((v) => v >= V.fov / 7 / Math.max(0.2, Math.cos(view.el * RAD))) || 30;
    for (let c = Math.ceil((view.compass - 80) / wideStep) * wideStep; c <= view.compass + 80; c += wideStep) {
      const q = place(sky(c, view.el));
      if (!q || q[0] < 16 || q[0] > w - 16) continue;
      g.strokeStyle = C.dim; line(q[0], top + 12, q[0], top + 4);
      const name = known ? { 0: "N", 90: "E", 180: "S", 270: "W" }[mod(c)] : null;
      if (Math.abs(q[0] - cx) < 38) continue;
      g.textAlign = "center"; g.fillStyle = name ? "#fff" : C.ink; g.font = name ? `700 15px ${SANS}` : `12px ${MONO}`;
      g.fillText(name || String(Math.round(mod(c))), q[0], top - 8);
    }
    g.fillStyle = green; g.font = `700 16px ${MONO}`; g.textAlign = "center";
    g.fillText(known ? fixed(view.compass) : "---", cx, top - 8);
    g.beginPath(); g.moveTo(cx, top + 12); g.lineTo(cx - 6, top + 3); g.lineTo(cx + 6, top + 3); g.fill();

    g.strokeStyle = green; g.lineWidth = 2;
    g.beginPath(); g.arc(cx, cy, r, 0, 2 * Math.PI); g.stroke();
    const gap = Math.min(8, r * 0.3), out = r + 22;
    for (const [x, y] of [[1, 0], [-1, 0], [0, 1], [0, -1]]) line(cx + x * gap, cy + y * gap, cx + x * out, cy + y * out);
    g.fillRect(cx - 1, cy - 1, 2, 2);
    text(`beam ${fixed(beam)} deg`, cx, cy - out - 12, green, `12px ${MONO}`);
  }
  /** An arrow at the edge towards a target that is out of the picture. */
  function pointer({ w, h, look }, spot, view, t, text) {
    const v = turn(look, spot), n = Math.hypot(v[0], v[1]) || 1, x = v[0] / n, y = -v[1] / n;
    const reach = Math.min((w / 2 - 34) / Math.max(Math.abs(x), 1e-6), (h / 2 - 70) / Math.max(Math.abs(y), 1e-6));
    const px = w / 2 + x * reach, py = h / 2 + y * reach;
    g.fillStyle = C.amber;
    g.beginPath(); g.moveTo(px + x * 18, py + y * 18); g.lineTo(px - y * 12 - x * 6, py + x * 12 - y * 6); g.lineTo(px + y * 12 - x * 6, py - x * 12 - y * 6); g.fill();
    text(`${V.scene.target.name}, ${fixed(separation([view.compass, view.el], [t.compass_az, t.el]))} deg`,
      px - x * 34, py - y * 34, C.amber, `700 15px ${SANS}`, true);
  }

  /** Distance in km; that of a geostationary satellite follows from its elevation. */
  function range(t) {
    if (num(t?.range_km) || t?.kind !== "tv") return t?.range_km ?? null;
    const e = t.el * RAD;
    return 6378 * (Math.sqrt((42164 / 6378) ** 2 - Math.cos(e) ** 2) - Math.sin(e));
  }
  function numbers(t) {
    const s = S.snap, q = state(), old = age("az") || age("el");
    const real = num(q.az) && num(q.el) ? pose(q) : null, there = real && q.known;
    const both = (a, b) => `${fixed(a)} / ${fixed(b)}`;
    put($("sc-now"), there ? both(real.compass, real.el) : real ? `--- / ${fixed(real.el)}` : "--- / ---");
    $("sc-now").className = "bigstate num " + (old || !there ? "stale" : "ok");
    put($("sc-old"), old || "");
    put($("sc-target"), t ? both(t.compass_az, t.el) : "--- / ---");
    $("sc-target").className = "bigstate num " + (t ? "act" : "stale");
    put($("sc-name"), t ? t.name + (t.el < 0 ? ", below the horizon" : "") : "Nothing is locked or tracked. Choose a satellite under Satellites.");
    const error = t && there ? separation([real.compass, real.el], [t.compass_az, t.el]) : null;
    const beam = V.scene?.beam_deg ?? cfg("satscan.beam_deg", 3), signed = (v) => (v < 0 ? "" : "+") + v.toFixed(1);
    facts($("sc-facts"), [
      ["Pointing error", error === null ? "--" : `${error.toFixed(1)} deg`, error === null ? "" : old],
      ["Error, az / el", error === null ? "--" : `${signed(mod(real.compass - t.compass_az + 180) - 180)} / ${signed(real.el - t.el)}`, error === null ? "" : old],
      ["In the beam", error === null ? "--" : error <= beam / 2 ? "yes" : "no", error === null ? "" : old],
      ["Range", num(range(t)) ? `${Math.round(range(t))} km` : "--", ""],
      ["Beam width", `${fixed(beam)} deg`, ""],
      ["Dish frame, az / el", both(s?.az.value, s?.el.value), old],
      ["Tilt of the base", num(imu.orientation().tilt) ? `${fixed(imu.orientation().tilt)} deg` : "--", ""],
      ...imu.orientationRows()]);
    const say = there ? `Boresight at ${fixed(real.compass, 0)} degrees, elevation ${fixed(real.el, 0)}.` : "Direction of the dish not known.";
    if (canvas.dataset.say !== say) { canvas.dataset.say = say; canvas.setAttribute("aria-label", `The dish and its sky in 3D. ${say} Arrow keys turn the view, plus and minus zoom, 0 resets.`); }
  }

  /** Ask for one picture; many requests before it make one. */
  function request() {
    if (V.frame || S.view !== "scene" || document.hidden) return;
    V.frame = requestAnimationFrame(draw);
  }
  function render() {
    if (S.view !== "scene") return;
    imu.renderMissing($("scene-problem"));
    load();
    const s = state(), t = target();
    numbers(t);
    if (V.failed) return;
    // Only a change of what is shown is worth a picture.
    const tenth = (v) => (num(v) ? Math.round(v * 20) : v);
    const key = JSON.stringify([Object.values(s).map(tenth), t && [t.name, tenth(t.compass_az), tenth(t.el), t.range_km && Math.round(t.range_km)], V.scene, limits(), S.online,
      S.imu?.placing?.settling, !!age("az"), canvas.clientWidth, canvas.clientHeight]);
    if (key === V.key) return;
    V.key = key;
    request();
  }

  // Hands on the camera

  function zoom(by) {
    if (V.mode === "boresight") V.fov = clamp(V.fov / by, 6, 80); else V.cam.zoom = clamp(V.cam.zoom * by, 0.7, 5);
    request();
  }
  function orbit(dx, dy) {
    if (V.mode === "boresight") return;
    V.cam.yaw = mod((V.cam.yaw ?? 0) + dx);
    V.cam.pitch = clamp(V.cam.pitch + dy, -2, 88);
    request();
  }
  function reset() {
    if (V.mode === "boresight") V.fov = 26; else V.cam = { ...HOME };
    request();
  }
  function setMode(mode) {
    V.mode = mode;
    document.querySelectorAll("[data-cam]").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.cam === mode)));
    put($("scene-help"), mode === "orbit" ? "Drag to turn, wheel or two fingers to zoom. Green: where the dish points. Amber: its target. Red: dead zone."
      : "Seen from the dish along its beam. Wheel or two fingers to zoom. Green: the beam, to scale. Amber: the target.");
    request();
  }
  document.querySelectorAll("[data-cam]").forEach((b) => b.addEventListener("click", () => setMode(b.dataset.cam)));
  $("scene-in").addEventListener("click", () => zoom(1.3));
  $("scene-out").addEventListener("click", () => zoom(1 / 1.3));
  $("scene-reset").addEventListener("click", reset);

  const fingers = new Map();
  const spread = () => { const [a, b] = [...fingers.values()]; return Math.hypot(a[0] - b[0], a[1] - b[1]); };
  canvas.addEventListener("pointerdown", (e) => { canvas.setPointerCapture(e.pointerId); fingers.set(e.pointerId, [e.clientX, e.clientY]); });
  canvas.addEventListener("pointermove", (e) => {
    const last = fingers.get(e.pointerId);
    if (!last) return;
    const before = fingers.size === 2 ? spread() : 0;
    fingers.set(e.pointerId, [e.clientX, e.clientY]);
    if (fingers.size === 1) orbit((e.clientX - last[0]) * 0.35, (e.clientY - last[1]) * 0.3);
    else if (before) zoom(spread() / before);
  });
  for (const name of ["pointerup", "pointercancel"]) canvas.addEventListener(name, (e) => fingers.delete(e.pointerId));
  canvas.addEventListener("wheel", (e) => { e.preventDefault(); zoom(Math.exp(-clamp(e.deltaY, -120, 120) * 0.0022)); }, { passive: false });
  canvas.addEventListener("keydown", (e) => {
    const act = { ArrowLeft: () => orbit(-6, 0), ArrowRight: () => orbit(6, 0), ArrowUp: () => orbit(0, 5), ArrowDown: () => orbit(0, -5),
      "+": () => zoom(1.2), "=": () => zoom(1.2), "-": () => zoom(1 / 1.2), 0: reset }[e.key];
    if (!act || e.ctrlKey || e.metaKey || e.altKey) return;
    e.preventDefault();
    act();
  });
  canvas.addEventListener("webglcontextlost", (e) => { e.preventDefault(); V.painter = null; });
  canvas.addEventListener("webglcontextrestored", request);
  document.addEventListener("visibilitychange", request);
  setMode("orbit");

  return { render, open() { V.at = -1e9; V.key = ""; render(); request(); } };
}

// The azimuth ring, the elevation arc and the RF trace, drawn on canvas.
export const C = {
  well: "#0d1314", line: "#34454a", line2: "#6c8186", ink: "#dfe7e1", dim: "#9fb0ad",
  green: "#7fcb92", amber: "#f0b445", stale: "#7e8d8b", out: "#5b3436",
};
export const SANS = '"DIN Alternate", Bahnschrift, "Roboto Condensed", "Helvetica Neue", Arial, sans-serif';
export const MONO = 'ui-monospace, "SF Mono", "DejaVu Sans Mono", Consolas, monospace';
const RAD = Math.PI / 180;

export const mod = (a) => ((a % 360) + 360) % 360;

/** Size the backing store to the element; returns a context in CSS pixels. */
export function prepare(canvas) {
  const { clientWidth: w, clientHeight: h } = canvas;
  if (!w || !h) return null;
  const scale = window.devicePixelRatio || 1;
  const pw = Math.round(w * scale), ph = Math.round(h * scale);
  if (canvas.width !== pw || canvas.height !== ph) { canvas.width = pw; canvas.height = ph; }
  const g = canvas.getContext("2d");
  g.setTransform(scale, 0, 0, scale, 0, 0);
  g.clearRect(0, 0, w, h);
  return { g, w, h };
}

/** Diagonal lines inside the current path. */
export function hatch(g, x, y, w, h) {
  g.save();
  g.clip();
  g.fillStyle = "#2a1c1e";
  g.fillRect(x, y, w, h);
  g.strokeStyle = C.out;
  g.lineWidth = 1.5;
  g.beginPath();
  for (let i = -h; i < w; i += 7) { g.moveTo(x + i, y + h); g.lineTo(x + i + h, y); }
  g.stroke();
  g.restore();
}

function ringSize(w, h) {
  return { cx: w / 2, cy: h / 2, r: Math.max(40, Math.min(w, h) / 2 - 26) };
}

/** Screen angle of a dish azimuth, clockwise from the top, in the shown frame. */
const screenAngle = (dish, s) => (s.frame === "compass" ? s.offset + dish : dish);

/** The dish azimuth at a point of the ring. */
export function ringPick(canvas, x, y, s) {
  const { cx, cy } = ringSize(canvas.clientWidth, canvas.clientHeight);
  const top = Math.atan2(x - cx, cy - y) / RAD;
  return mod(s.frame === "compass" ? top - s.offset : top);
}

/** s: frame, offset (null: direction not known, nothing of the dish is drawn), az, target, stale, moving, min, max (dish degrees). */
export function drawRing(canvas, s) {
  const p = prepare(canvas);
  if (!p) return;
  const { g, w, h } = p, { cx, cy, r } = ringSize(w, h);
  const at = (deg, radius) => [cx + Math.sin(deg * RAD) * radius, cy - Math.cos(deg * RAD) * radius];
  const arc = (from, to) => [(from - 90) * RAD, (to - 90) * RAD];
  const line = (deg, a, b) => { g.beginPath(); g.moveTo(...at(deg, a)); g.lineTo(...at(deg, b)); g.stroke(); };

  g.fillStyle = C.well;
  g.beginPath(); g.arc(cx, cy, r, 0, 2 * Math.PI); g.fill();

  if (s.offset !== null) {
    // Dish azimuth grows clockwise, so the blocked part runs from max - 360 to min.
    const [a, b] = arc(screenAngle(s.max - 360, s), screenAngle(s.min, s));
    g.beginPath();
    g.arc(cx, cy, r, a, b); g.arc(cx, cy, r * 0.8, b, a, true); g.closePath();
    hatch(g, cx - r, cy - r, 2 * r, 2 * r);
  }

  g.strokeStyle = C.line2; g.lineWidth = 1;
  for (const radius of [r, r * 0.8]) { g.beginPath(); g.arc(cx, cy, radius, 0, 2 * Math.PI); g.stroke(); }
  g.strokeStyle = C.line;
  for (const radius of [r * 0.54, r * 0.27]) { g.beginPath(); g.arc(cx, cy, radius, 0, 2 * Math.PI); g.stroke(); }

  g.textAlign = "center"; g.textBaseline = "middle";
  for (let d = 0; d < 360; d += 5) {
    g.strokeStyle = d % 10 ? C.line : C.line2;
    line(d, r, r - (d % 30 === 0 ? r * 0.09 : d % 10 ? 4 : 8));
    if (d % 30) continue;
    const cardinal = s.frame === "compass" && { 0: "N", 90: "E", 180: "S", 270: "W" }[d];
    g.fillStyle = cardinal ? C.ink : C.dim;
    g.font = cardinal ? `700 16px ${SANS}` : `12px ${MONO}`;
    g.fillText(cardinal || String(d), ...at(d, r + 14));
  }

  if (s.offset === null) {
    g.fillStyle = C.amber; g.font = `700 18px ${SANS}`; g.fillText("Not aligned", cx, cy);
    return;
  }
  // The coax connector marks 0 of the dish frame.
  const coax = screenAngle(0, s);
  g.strokeStyle = C.ink; g.lineWidth = 3;
  line(coax, r * 0.8, r * 0.7);
  g.fillStyle = C.dim; g.font = `12px ${SANS}`;
  g.fillText("coax", ...at(coax, r * 0.62));

  if (s.target !== null && s.target !== undefined) {
    const deg = screenAngle(s.target, s);
    g.strokeStyle = C.amber; g.lineWidth = 2; g.setLineDash([5, 5]);
    line(deg, 0, r * 0.8);
    g.setLineDash([]);
    g.save();
    g.translate(...at(deg, r * 0.9)); g.rotate(deg * RAD);
    g.beginPath(); g.moveTo(0, 9); g.lineTo(-8, -7); g.lineTo(8, -7); g.closePath(); g.stroke();
    g.restore();
  }
  if (s.sat !== null && s.sat !== undefined) {
    g.strokeStyle = C.ink; g.lineWidth = 2;
    g.beginPath(); g.arc(...at(screenAngle(s.sat, s), r * 0.9), 7, 0, 2 * Math.PI); g.stroke();
  }
  if (s.az !== null && s.az !== undefined) {
    const deg = screenAngle(s.az, s), color = s.stale ? C.stale : C.green;
    g.strokeStyle = g.fillStyle = color;
    if (s.stale) g.setLineDash([3, 5]);
    g.lineWidth = 3;
    line(deg, 0, r * 0.98);
    g.setLineDash([]);
    g.beginPath(); g.arc(cx, cy, 5, 0, 2 * Math.PI); g.fill();
  }
}

function arcSize(w, h) {
  const r = Math.max(60, Math.min(w - 74, h - 52));
  return { x: Math.max(18, (w - r - 40) / 2), y: (h + r) / 2 - 2, r };
}

/** The elevation at a point of the arc. */
export function arcPick(canvas, x, y) {
  const o = arcSize(canvas.clientWidth, canvas.clientHeight);
  return Math.atan2(o.y - y, x - o.x) / RAD;
}

/** s: el, target, stale, min, max. */
export function drawArc(canvas, s) {
  const p = prepare(canvas);
  if (!p) return;
  const { g, w, h } = p, { x, y, r } = arcSize(w, h);
  const at = (deg, radius) => [x + Math.cos(deg * RAD) * radius, y - Math.sin(deg * RAD) * radius];
  const line = (deg, a, b) => { g.beginPath(); g.moveTo(...at(deg, a)); g.lineTo(...at(deg, b)); g.stroke(); };
  g.fillStyle = C.well;
  g.beginPath(); g.moveTo(x, y); g.arc(x, y, r, 0, -90 * RAD, true); g.closePath(); g.fill();
  for (const [from, to] of [[0, s.min], [s.max, 90]]) {
    g.beginPath();
    g.arc(x, y, r, -from * RAD, -to * RAD, true); g.arc(x, y, r * 0.8, -to * RAD, -from * RAD);
    g.closePath();
    hatch(g, x, y - r, r, r);
  }
  g.strokeStyle = C.line2; g.lineWidth = 1;
  g.beginPath(); g.moveTo(x, y - r); g.lineTo(x, y); g.lineTo(x + r, y); g.stroke();
  for (const radius of [r, r * 0.8]) { g.beginPath(); g.arc(x, y, radius, 0, -90 * RAD, true); g.stroke(); }
  g.textAlign = "left"; g.textBaseline = "middle"; g.font = `12px ${MONO}`; g.fillStyle = C.dim;
  for (let d = 0; d <= 90; d += 5) {
    g.strokeStyle = d % 10 ? C.line : C.line2;
    line(d, r, r - (d % 10 ? 5 : 11));
    if (d % 10 === 0) { const [tx, ty] = at(d, r + 8); g.fillText(String(d), tx, d === 90 ? ty - 3 : ty); }
  }
  // The limits themselves, named, as they bound every move.
  g.strokeStyle = C.ink; g.lineWidth = 1.5; g.textAlign = "center";
  for (const limit of [s.min, s.max]) {
    line(limit, r * 0.76, r);
    g.fillStyle = C.ink; g.fillText(String(limit), ...at(limit, r * 0.69));
  }
  if (s.target !== null && s.target !== undefined) {
    g.strokeStyle = C.amber; g.lineWidth = 2; g.setLineDash([5, 5]);
    line(s.target, 0, r * 0.8);
    g.setLineDash([]);
    g.save();
    g.translate(...at(s.target, r * 0.9)); g.rotate((90 - s.target) * RAD);
    g.beginPath(); g.moveTo(0, 9); g.lineTo(-8, -7); g.lineTo(8, -7); g.closePath(); g.stroke();
    g.restore();
  }
  if (s.sat !== null && s.sat !== undefined) {
    g.strokeStyle = C.ink; g.lineWidth = 2;
    g.beginPath(); g.arc(...at(s.sat, r * 0.9), 7, 0, 2 * Math.PI); g.stroke();
  }
  if (s.el !== null && s.el !== undefined) {
    g.strokeStyle = g.fillStyle = s.stale ? C.stale : C.green;
    if (s.stale) g.setLineDash([3, 5]);
    g.lineWidth = 3; line(s.el, 0, r * 0.98);
    g.setLineDash([]);
    g.beginPath(); g.arc(x, y, 5, 0, 2 * Math.PI); g.fill();
  }
}

/**
 * A pass over the sky in the compass frame, the zenith in the centre.
 * s: path [[ts, compass, el, ...]], reachable: the parts of it within reach, sat and dish {compass, el}, limits and offset (dish degrees; null: not known),
 * elOffset, label(ts).
 */
export function drawSky(canvas, s) {
  const p = prepare(canvas);
  if (!p) return;
  const { g, w, h } = p, { cx, cy, r } = ringSize(w, h), l = s.limits;
  const far = (el) => (r * (90 - Math.min(90, Math.max(0, el)))) / 90;
  const at = (deg, radius) => [cx + Math.sin(deg * RAD) * radius, cy - Math.cos(deg * RAD) * radius];
  const circle = (radius) => { g.beginPath(); g.arc(cx, cy, radius, 0, 2 * Math.PI); };

  circle(r);
  if (s.offset === null) { g.fillStyle = C.well; g.fill(); } else hatch(g, cx - r, cy - r, 2 * r, 2 * r);
  // Within the limits: from the lowest dish azimuth clockwise to the highest.
  if (s.offset !== null) {
    const from = (s.offset + l.az_min - 90) * RAD, to = (s.offset + l.az_max - 90) * RAD;
    g.fillStyle = C.well;
    g.beginPath(); g.arc(cx, cy, far(l.el_min - s.elOffset), from, to); g.arc(cx, cy, far(l.el_max - s.elOffset), to, from, true);
    g.closePath(); g.fill();
  }

  g.strokeStyle = C.line2; g.lineWidth = 1; circle(r); g.stroke();
  g.strokeStyle = C.line;
  for (const el of [30, 60]) { circle(far(el)); g.stroke(); }
  g.textAlign = "center"; g.textBaseline = "middle";
  for (let d = 0; d < 360; d += 30) {
    const cardinal = { 0: "N", 90: "E", 180: "S", 270: "W" }[d];
    g.strokeStyle = C.line2;
    g.beginPath(); g.moveTo(...at(d, r)); g.lineTo(...at(d, r - 8)); g.stroke();
    g.fillStyle = cardinal ? C.ink : C.dim;
    g.font = cardinal ? `700 16px ${SANS}` : `12px ${MONO}`;
    g.fillText(cardinal || String(d), ...at(d, r + 14));
  }
  g.fillStyle = C.dim; g.font = `12px ${MONO}`;
  for (const el of [30, 60]) g.fillText(String(el), cx, cy - far(el));

  const spot = ([, compass, el]) => at(compass, far(el));
  const trail = (points) => { g.beginPath(); points.forEach((q, i) => (i ? g.lineTo(...spot(q)) : g.moveTo(...spot(q)))); g.stroke(); };
  g.lineJoin = g.lineCap = "round";
  g.strokeStyle = C.dim; g.lineWidth = 1.5; g.setLineDash([4, 5]); trail(s.path); g.setLineDash([]);
  g.strokeStyle = C.ink; g.lineWidth = 4;
  for (const part of s.reachable) trail(part);
  g.lineCap = "butt";
  if (s.path.length) {
    g.fillStyle = C.ink; g.font = `12px ${MONO}`;
    for (const q of [s.path[0], s.path.at(-1)]) {
      const [x, y] = spot(q);
      g.beginPath(); g.arc(x, y, 3, 0, 2 * Math.PI); g.fill();
      const text = s.label(q[0]), tx = Math.min(w - 32, Math.max(32, x + (x < cx ? 36 : -36)));
      g.lineWidth = 4; g.strokeStyle = C.well; g.strokeText(text, tx, y); g.fillText(text, tx, y);
    }
  }
  if (s.dish) {
    g.strokeStyle = C.green; g.lineWidth = 2.5;
    g.beginPath(); g.arc(...at(s.dish.compass, far(s.dish.el)), 9, 0, 2 * Math.PI); g.stroke();
  }
  if (s.sat) {
    g.fillStyle = C.amber;
    g.beginPath(); g.arc(...at(s.sat.compass, far(s.sat.el)), 5, 0, 2 * Math.PI); g.fill();
  }
}

/** Round numbers for about `n` axis ticks. */
export function ticks(lo, hi, n, steps) {
  const raw = (hi - lo) / Math.max(1, n), base = 10 ** Math.floor(Math.log10(raw));
  const step = steps?.find((v) => v >= raw) || [1, 2, 5, 10].map((k) => k * base).find((v) => v >= raw);
  const out = [];
  for (let v = Math.ceil(lo / step - 1e-9) * step; v <= hi + step * 1e-6; v += step) out.push(+v.toFixed(6));
  return out;
}

/** samples: [{t, v}] in seconds, v null where nothing could be read. */
export function drawTrace(canvas, samples, now, span, hoverX) {
  const p = prepare(canvas);
  if (!p) return null;
  const { g, w, h } = p, left = 46, right = w - 8, top = 8, bottom = h - 20;
  const seen = samples.filter((s) => s.v !== null && s.t >= now - span);
  g.fillStyle = C.well; g.fillRect(left, top, right - left, bottom - top);
  g.font = `12px ${MONO}`; g.textBaseline = "middle"; g.fillStyle = C.dim;
  g.textAlign = "center";
  for (const back of [180, 120, 60, 0]) {
    const x = right - (back / span) * (right - left);
    g.textAlign = back === 0 ? "right" : back === span ? "left" : "center";
    g.fillText(back ? `-${back / 60} min` : "now", x, h - 7);
  }
  if (!seen.length) {
    g.textAlign = "center"; g.fillText("No RF reading yet", (left + right) / 2, (top + bottom) / 2);
    return null;
  }
  let lo = Math.min(...seen.map((s) => s.v)), hi = Math.max(...seen.map((s) => s.v));
  const pad = Math.max((hi - lo) * 0.12, 6);
  lo -= pad; hi += pad;
  const X = (t) => right - ((now - t) / span) * (right - left);
  const Y = (v) => bottom - ((v - lo) / (hi - lo)) * (bottom - top);
  g.textAlign = "right"; g.strokeStyle = C.line; g.lineWidth = 1;
  for (const v of ticks(lo, hi, 4)) {
    g.beginPath(); g.moveTo(left, Y(v)); g.lineTo(right, Y(v)); g.stroke();
    g.fillText(String(v), left - 6, Y(v));
  }
  g.save();
  g.beginPath(); g.rect(left, top, right - left, bottom - top); g.clip();
  g.strokeStyle = C.green; g.lineWidth = 2; g.lineJoin = "round";
  g.beginPath();
  let last = null;
  for (const s of samples) {
    if (s.v === null) { last = null; continue; }
    if (last === null || s.t - last > 10) g.moveTo(X(s.t), Y(s.v)); else g.lineTo(X(s.t), Y(s.v));
    last = s.t;
  }
  g.stroke();
  g.restore();
  if (hoverX === null || hoverX < left || hoverX > right) return null;
  const t = now - ((right - hoverX) / (right - left)) * span;
  const near = seen.reduce((a, b) => (Math.abs(b.t - t) < Math.abs(a.t - t) ? b : a));
  g.strokeStyle = C.dim; g.lineWidth = 1;
  g.beginPath(); g.moveTo(X(near.t), top); g.lineTo(X(near.t), bottom); g.stroke();
  g.fillStyle = C.ink; g.beginPath(); g.arc(X(near.t), Y(near.v), 4, 0, 2 * Math.PI); g.fill();
  return near;
}

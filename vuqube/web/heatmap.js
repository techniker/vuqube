// The sky map: measured cells over azimuth and elevation, with axes and legend.
import { C, MONO, SANS, mod, prepare, ticks } from "./instruments.js";

const RAMPS = {
  viridis: "440154 470d60 48186a 482374 472d7b 453781 424086 3e4989 3b528b 375b8d 33638d 2f6b8e 2c728e 297a8e 26828e 23898e 21918c 1f988b 1fa088 22a785 28ae80 32b67a 3fbc73 4ec36b 5ec962 70cf57 84d44b 98d83e addc30 c2df23 d8e219 ece51b fde725",
  inferno: "000004 040312 0b0724 150b37 210c4a 2f0a5b 3d0965 4a0c6b 57106e 64156e 71196e 7d1e6d 8a226a 972766 a32c61 b0315b bc3754 c73e4c d24644 db503b e45a31 eb6628 f1731d f68013 f98e09 fb9d07 fcac11 fbbc21 f9cb35 f5db4c f2ea69 f3f68a fcffa4",
  magma: "000004 030312 0a0822 130d34 1d1147 29115a 36106b 440f76 51127c 5d177f 6a1c81 762181 832681 902a81 9c2e7f aa337d b73779 c43c75 d0416f dc4869 e75263 ef5d5e f56b5c f9795d fc8961 fd9869 fea772 feb67c fec488 fed395 fde2a3 fcf0b2 fcfdbf",
  plasma: "0d0887 220690 310597 3f049c 4c02a1 5901a5 6600a7 7201a8 7e03a8 8a09a5 9511a1 a01a9c aa2395 b32c8e bc3587 c43e7f cc4778 d35171 da5a6a e06363 e66c5c eb7655 f0804e f58b47 f89540 fba139 fdac33 feb82c fdc527 fcd225 f8df25 f4ed27 f0f921",
  gray: "1a1a1a ffffff",
};
export const RAMP_NAMES = Object.keys(RAMPS);
const tables = {};

/** 256 CSS colours, interpolated between the stops of a ramp. */
function table(name) {
  if (tables[name]) return tables[name];
  const stops = (RAMPS[name] || RAMPS.viridis).split(" ")
    .map((s) => [0, 2, 4].map((i) => parseInt(s.slice(i, i + 2), 16)));
  return (tables[name] = Array.from({ length: 256 }, (_, i) => {
    const at = (i / 255) * (stops.length - 1), k = Math.min(Math.floor(at), stops.length - 2);
    const rgb = stops[k].map((c, j) => Math.round(c + (stops[k + 1][j] - c) * (at - k)));
    return `rgb(${rgb})`;
  }));
}

/**
 * Rows of a scan as rectangles that end half way to the neighbouring points. `span`: the azimuths [from, to] that were
 * asked for, or null; rows that come close to its ends are drawn up to them.
 */
export function cells(points, elStep, span) {
  const rows = new Map();
  for (const p of points) {
    if (!rows.has(p.row)) rows.set(p.row, []);
    rows.get(p.row).push(p);
  }
  // Rows meet half way between their measured elevations, so that none covers another.
  const levels = [...rows.values()].map((row) => ({ row, el: row.reduce((sum, p) => sum + p.el, 0) / row.length }))
    .sort((a, b) => a.el - b.el);
  // How far the outermost cell goes: to the end of the region if that is near.
  const end = (distance, reach) => (distance <= 1.5 * reach ? Math.max(0, distance) : reach / 2);
  const out = [];
  levels.forEach(({ row, el }, n) => {
    const below = n ? (el - levels[n - 1].el) / 2 : elStep / 2;
    const above = n < levels.length - 1 ? (levels[n + 1].el - el) / 2 : elStep / 2;
    const e0 = el - Math.min(below, elStep), e1 = el + Math.min(above, elStep);
    row.sort((a, b) => a.az - b.az);
    const gaps = row.slice(1).map((p, i) => p.az - row[i].az).sort((a, b) => a - b);
    // A hole wider than usual stays a hole instead of being painted over. Readings crowd where the dish slows down, so the
    // wider gaps tell what is usual. Up to 2 deg is less than the beam of the dish sees at once.
    const reach = Math.max(1, (gaps[Math.floor(gaps.length * 0.75)] || 1) * 0.75);
    row.forEach((p, i) => {
      const left = i ? Math.min(reach, (p.az - row[i - 1].az) / 2) : end(p.az - (span?.[0] ?? -Infinity), reach);
      const right = i < row.length - 1 ? Math.min(reach, (row[i + 1].az - p.az) / 2) : end((span?.[1] ?? Infinity) - p.az, reach);
      out.push({ p, a0: p.az - left, a1: p.az + right, e0, e1 });
    });
  });
  return out;
}

export class Heatmap {
  /** on: { read(position|null), region({az_min,...}), pick({az, el}) }, in dish degrees. */
  constructor(canvas, on) {
    Object.assign(this, {
      canvas, on, points: [], cells: [], elStep: 1, cmap: "viridis", lo: 0, hi: 1, auto: true,
      frame: "dish", offset: 0, view: { az_min: 0, az_max: 360, el_min: 10, el_max: 50 },
      limits: { az_min: 5, az_max: 355, el_min: 17, el_max: 44 },
      region: null, dish: null, picked: null, cursor: null, drag: null, queued: false,
    });
    canvas.addEventListener("pointerdown", (e) => {
      if (e.button) return;
      const at = this.locate(e.offsetX, e.offsetY);
      if (!at) return;
      canvas.setPointerCapture(e.pointerId);
      this.drag = { x: e.offsetX, y: e.offsetY, from: at, moved: false };
    });
    canvas.addEventListener("pointermove", (e) => {
      this.cursor = this.locate(e.offsetX, e.offsetY, !!this.drag);
      if (this.drag && this.cursor) {
        this.drag.moved ||= Math.hypot(e.offsetX - this.drag.x, e.offsetY - this.drag.y) > 6;
        this.drag.to = this.cursor;
      }
      this.on.read(this.cursor && this.describe(this.cursor));
      this.redraw();
    });
    canvas.addEventListener("pointerup", () => {
      const drag = this.drag;
      this.drag = null;
      if (!drag) return;
      if (!drag.moved) this.pick(drag.from);
      else if (drag.to) this.on.region(this.box(drag.from, drag.to));
      this.redraw();
    });
    canvas.addEventListener("pointercancel", () => { this.drag = null; this.redraw(); });
    canvas.addEventListener("pointerleave", () => {
      if (this.drag) return;
      this.cursor = null; this.on.read(null); this.redraw();
    });
    canvas.addEventListener("keydown", (e) => {
      const v = this.view, middle = { az: (v.az_min + v.az_max) / 2, el: (v.el_min + v.el_max) / 2 };
      const at = { ...(this.cursor || middle) };
      const step = { ArrowLeft: ["az", -1], ArrowRight: ["az", 1], ArrowUp: ["el", 1], ArrowDown: ["el", -1] }[e.key];
      if (step) {
        const [axis, by] = step;
        at[axis] = Math.min(v[axis + "_max"], Math.max(v[axis + "_min"], at[axis] + by * (e.shiftKey ? 10 : 1)));
        this.cursor = at; this.on.read(this.describe(at)); this.redraw();
      } else if (e.key === "Enter") this.pick(at);
      else return;
      e.preventDefault();
    });
  }

  box(a, b) {
    const l = this.limits, fit = (v, axis) => Math.round(Math.min(l[axis + "_max"], Math.max(l[axis + "_min"], v)));
    return {
      az_min: fit(Math.min(a.az, b.az), "az"), az_max: fit(Math.max(a.az, b.az), "az"),
      el_min: fit(Math.min(a.el, b.el), "el"), el_max: fit(Math.max(a.el, b.el), "el"),
    };
  }

  pick(at) {
    this.picked = { az: Math.round(at.az), el: Math.round(at.el) };
    this.on.pick(this.picked);
    this.redraw();
  }

  /** The measured value at a position, if a cell covers it. */
  describe(at) {
    const cell = this.cells.findLast((c) => at.az >= c.a0 && at.az <= c.a1 && at.el >= c.e0 && at.el <= c.e1);
    return { ...at, point: cell ? cell.p : null };
  }

  setPoints(points, elStep, span = null) {
    this.points = points; this.elStep = elStep; this.cells = cells(points, elStep, span);
    if (this.auto) this.fit();
    this.redraw();
  }

  /** The range from the 1st to the 99th percentile, so one outlier cannot flatten the map. */
  fit() {
    const v = this.points.map((p) => p.rf).sort((a, b) => a - b);
    if (!v.length) return;
    this.lo = Math.floor(v[Math.floor((v.length - 1) * 0.01)]);
    this.hi = Math.ceil(v[Math.ceil((v.length - 1) * 0.99)]);
    if (this.hi <= this.lo) this.hi = this.lo + 1;
  }

  layout(w, h, title) {
    return { x0: 46, x1: w - 12, y0: title ? 64 : 34, y1: h - 40, w, h };
  }

  scales(b) {
    const v = this.view;
    const fx = (az) => (az - v.az_min) / (v.az_max - v.az_min);
    return {
      X: (az) => b.x0 + fx(az) * (b.x1 - b.x0),
      Y: (el) => b.y1 - ((el - v.el_min) / (v.el_max - v.el_min)) * (b.y1 - b.y0),
      az: (x) => { const f = (x - b.x0) / (b.x1 - b.x0); return v.az_min + f * (v.az_max - v.az_min); },
      el: (y) => v.el_min + ((b.y1 - y) / (b.y1 - b.y0)) * (v.el_max - v.el_min),
    };
  }

  locate(x, y, clamp) {
    const b = this.layout(this.canvas.clientWidth, this.canvas.clientHeight), s = this.scales(b);
    if (clamp) { x = Math.min(b.x1, Math.max(b.x0, x)); y = Math.min(b.y1, Math.max(b.y0, y)); }
    if (x < b.x0 || x > b.x1 || y < b.y0 || y > b.y1) return null;
    return { az: s.az(x), el: s.el(y) };
  }

  redraw() {
    if (this.queued) return;
    this.queued = true;
    requestAnimationFrame(() => {
      this.queued = false;
      const p = prepare(this.canvas);
      if (p) this.paint(p.g, this.layout(p.w, p.h), true);
    });
  }

  paint(g, b, live) {
    const { X, Y } = this.scales(b), v = this.view, l = this.limits, colors = table(this.cmap);
    const rect = (r) => {
      const x = Math.min(X(r.az_min), X(r.az_max)), y = Y(r.el_max);
      return [x, y, Math.abs(X(r.az_max) - X(r.az_min)), Y(r.el_min) - y];
    };
    g.fillStyle = C.well; g.fillRect(b.x0, b.y0, b.x1 - b.x0, b.y1 - b.y0);
    g.save();
    g.beginPath(); g.rect(b.x0, b.y0, b.x1 - b.x0, b.y1 - b.y0); g.clip();
    // Hatched: the dish cannot point there.
    g.strokeStyle = C.out; g.lineWidth = 1; g.beginPath();
    for (let x = b.x0 - b.h; x < b.x1; x += 9) { g.moveTo(x, b.y1); g.lineTo(x + b.h, b.y1 - b.h); }
    g.stroke();
    g.fillStyle = "#152022"; g.fillRect(...rect(l));
    for (const c of this.cells) {
      const x0 = Math.min(X(c.a0), X(c.a1)), x1 = Math.max(X(c.a0), X(c.a1));
      const f = (c.p.rf - this.lo) / (this.hi - this.lo);
      g.fillStyle = colors[Math.round(Math.min(1, Math.max(0, f)) * 255)];
      // Whole pixels, so that no seams show between neighbours.
      const px = Math.floor(x0), py = Math.floor(Y(c.e1));
      g.fillRect(px, py, Math.ceil(x1) - px, Math.ceil(Y(c.e0)) - py);
    }
    if (live) this.overlay(g, X, Y, b, rect);
    g.restore();

    g.strokeStyle = C.line2; g.lineWidth = 1; g.strokeRect(b.x0 + .5, b.y0 + .5, b.x1 - b.x0 - 1, b.y1 - b.y0 - 1);
    g.font = `12px ${MONO}`; g.fillStyle = C.dim; g.textAlign = "center"; g.textBaseline = "middle";
    const count = Math.max(4, (b.x1 - b.x0) / 80), steps = [1, 2, 5, 10, 15, 30, 45, 90];
    if (this.frame === "compass") {
      for (const c of ticks(this.offset + v.az_min, this.offset + v.az_max, count, steps)) this.tick(g, X(c - this.offset), b, mod(c));
    } else for (const a of ticks(v.az_min, v.az_max, count, steps)) this.tick(g, X(a), b, a);
    g.textAlign = "right";
    for (const e of ticks(v.el_min, v.el_max, 5)) {
      g.beginPath(); g.moveTo(b.x0 - 4, Y(e)); g.lineTo(b.x0, Y(e)); g.stroke();
      g.fillText(String(e), b.x0 - 7, Y(e));
    }
    g.font = `12px ${SANS}`; g.textAlign = "center";
    g.fillText(this.frame === "compass"
      ? `Compass azimuth, deg (heading offset ${this.offset})`
      : b.w < 480 ? "Dish azimuth, deg" : "Dish azimuth, deg, clockwise from the coax connector", (b.x0 + b.x1) / 2, b.y1 + 31);
    g.textAlign = "left"; g.fillText("Elevation, deg", 4, b.y0 - 13);

    if (!this.points.length) return;
    const lw = Math.min(200, (b.x1 - b.x0) * 0.42), lx = b.x1 - lw - 44, ly = b.y0 - 20;
    for (let i = 0; i < lw; i++) { g.fillStyle = colors[Math.floor((i / lw) * 255)]; g.fillRect(lx + i, ly, 1.5, 10); }
    g.fillStyle = C.ink; g.font = `12px ${MONO}`; g.textBaseline = "middle";
    g.textAlign = "right"; g.fillText(String(this.lo), lx - 6, ly + 5);
    g.textAlign = "left"; g.fillText(String(this.hi), lx + lw + 6, ly + 5);
  }

  tick(g, x, b, value) {
    g.beginPath(); g.moveTo(x, b.y1); g.lineTo(x, b.y1 + 4); g.stroke();
    g.fillText(String(+value.toFixed(2)), x, b.y1 + 14);
  }

  overlay(g, X, Y, b, rect) {
    const outline = (r, color) => {
      const [x, y, w, h] = rect(r);
      g.lineWidth = 3; g.strokeStyle = "#000a"; g.strokeRect(x, y, w, h);
      g.lineWidth = 1.5; g.strokeStyle = color; g.setLineDash([6, 4]); g.strokeRect(x, y, w, h); g.setLineDash([]);
    };
    if (this.drag?.moved && this.drag.to) outline(this.box(this.drag.from, this.drag.to), C.amber);
    else if (this.region) outline(this.region, C.amber);
    const cross = (p, color, size) => {
      const x = X(p.az), y = Y(p.el);
      for (const [width, ink] of [[5, "#000c"], [2, color]]) {
        g.lineWidth = width; g.strokeStyle = ink; g.beginPath();
        g.moveTo(x - size, y); g.lineTo(x - 4, y); g.moveTo(x + 4, y); g.lineTo(x + size, y);
        g.moveTo(x, y - size); g.lineTo(x, y - 4); g.moveTo(x, y + 4); g.lineTo(x, y + size); g.stroke();
      }
    };
    if (this.dish) {
      const x = X(this.dish.az), y = Y(this.dish.el);
      for (const [width, ink] of [[5, "#000c"], [2, "#fff"]]) {
        g.lineWidth = width; g.strokeStyle = ink; g.beginPath(); g.arc(x, y, 8, 0, 2 * Math.PI); g.stroke();
      }
    }
    if (this.picked) cross(this.picked, C.amber, 14);
    if (this.cursor) {
      g.lineWidth = 1; g.strokeStyle = "#ffffff70"; g.beginPath();
      g.moveTo(X(this.cursor.az), b.y0); g.lineTo(X(this.cursor.az), b.y1);
      g.moveTo(b.x0, Y(this.cursor.el)); g.lineTo(b.x1, Y(this.cursor.el)); g.stroke();
    }
  }

  /** A PNG with title, axes and legend, without cursor and selection. */
  png(title) {
    const canvas = document.createElement("canvas"), w = 1400, h = 560, scale = 2;
    canvas.width = w * scale; canvas.height = h * scale;
    const g = canvas.getContext("2d");
    g.scale(scale, scale);
    g.fillStyle = "#192326"; g.fillRect(0, 0, w, h);
    g.fillStyle = C.ink; g.font = `700 17px ${SANS}`; g.textBaseline = "middle"; g.fillText(title, 14, 20);
    this.paint(g, this.layout(w, h, true), false);
    return new Promise((done) => canvas.toBlob(done, "image/png"));
  }
}

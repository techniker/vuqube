// The Placing view: how to turn and level the unit so that its dead zone is out of the way.
import { C, MONO, SANS, hatch, mod, prepare } from "./instruments.js";

const RAD = Math.PI / 180;
const POLL = 600; // ms, while one satellite is chosen
const num = (v) => typeof v === "number";

export function placingView(ctx) {
  const { S, $, el, put, api, facts, fixed, sentence, limits, redrawIfChanged, imu } = ctx;
  const V = { up: "north", chosen: "", own: null, at: 0, asking: false, error: "" };

  /** The help for the chosen satellite, or for all of them. */
  const help = () => (V.chosen === "" ? S.imu?.placing : V.own);

  async function ask() {
    if (V.chosen === "" || V.asking || !S.online || performance.now() - V.at < POLL) return;
    const chosen = V.chosen;
    V.asking = true;
    try {
      const found = await api("GET", `imu/placing?longitude=${encodeURIComponent(chosen)}`, null, 8000);
      if (chosen === V.chosen) { V.own = found; V.error = ""; }
    } catch (error) { if (chosen === V.chosen) V.error = sentence(error.message); }
    V.asking = false;
    V.at = performance.now();
    render();
    if (S.view === "placing" && !document.hidden) setTimeout(ask, POLL + 20);
  }

  function drawTop(canvas, s) {
    const p = prepare(canvas);
    if (!p) return;
    const { g, w, h } = p, cx = w / 2, cy = h / 2, r = Math.max(60, Math.min(w, h) / 2 - 26);
    const base = s.up === "unit" && s.zero !== null ? s.zero : 0;
    const at = (compass, radius) => [cx + Math.sin((compass - base) * RAD) * radius, cy - Math.cos((compass - base) * RAD) * radius];
    const angle = (compass) => (compass - base - 90) * RAD;
    const sector = (from, to, inner, outer) => {
      g.beginPath(); g.arc(cx, cy, outer, angle(from), angle(to)); g.arc(cx, cy, inner, angle(to), angle(from), true); g.closePath();
    };
    const line = (deg, a, b) => { g.beginPath(); g.moveTo(...at(deg, a)); g.lineTo(...at(deg, b)); g.stroke(); };
    g.fillStyle = C.well; g.beginPath(); g.arc(cx, cy, r, 0, 2 * Math.PI); g.fill();
    if (s.zone) {
      const { from } = s.zone, to = from + mod(s.zone.to - from);
      sector(to, from + 360, 0, r); g.fillStyle = "#1a2a2c"; g.fill();
      sector(from, to, 0, r); hatch(g, cx - r, cy - r, 2 * r, 2 * r);
      g.strokeStyle = "#c2787a"; g.lineWidth = 2; line(from, r * 0.3, r); line(to, r * 0.3, r);
    }
    g.strokeStyle = C.line2; g.lineWidth = 1.5; g.beginPath(); g.arc(cx, cy, r, 0, 2 * Math.PI); g.stroke();
    g.textAlign = "center"; g.textBaseline = "middle"; g.lineWidth = 1;
    for (let d = 0; d < 360; d += 10) {
      const name = { 0: "N", 90: "E", 180: "S", 270: "W" }[d];
      g.strokeStyle = C.line2; line(d, r, r - (d % 30 ? 5 : 11));
      if (d % 30) continue;
      g.fillStyle = name ? "#fff" : C.dim; g.font = name ? `700 21px ${SANS}` : `12px ${MONO}`;
      g.fillText(name || String(d), ...at(d, r + 14));
    }

    // The unit from above, with the coax connector at zero of the dish frame.
    const body = r * 0.27;
    g.fillStyle = "#2d3b3f"; g.strokeStyle = C.dim; g.lineWidth = 2;
    g.beginPath(); g.arc(cx, cy, body, 0, 2 * Math.PI); g.fill(); g.stroke();
    if (s.zero !== null) {
      g.strokeStyle = "#fff"; g.lineWidth = 9; line(s.zero, body - 1, body + 10);
      g.lineWidth = 3; line(s.zero, body + 10, body + 22);
      g.fillStyle = "#fff"; g.font = `700 14px ${SANS}`;
      const [x, y] = at(s.zero, body - 17);
      g.fillText("coax", x, y);
    }
    if (s.dish !== null) {
      g.strokeStyle = s.old ? C.stale : C.green; g.lineWidth = 3;
      if (s.old) g.setLineDash([3, 5]);
      line(s.dish, body * 0.45, r * 0.98); g.setLineDash([]);
    }

    // Where the dead zone has to go.
    if (s.zone && s.turn !== null && Math.abs(s.turn) >= 3) {
      const from = s.zone.from + mod(s.zone.to - s.zone.from) / 2, sign = Math.sign(s.turn), radius = r * 0.6, end = from + s.turn;
      g.strokeStyle = g.fillStyle = C.amber; g.lineWidth = 5;
      const head = Math.min(11, Math.abs(s.turn) * 0.6);
      g.beginPath(); g.arc(cx, cy, radius, angle(from), angle(end - sign * head), sign < 0); g.stroke();
      g.beginPath(); g.moveTo(...at(end, radius)); g.lineTo(...at(end - sign * head, radius + 12)); g.lineTo(...at(end - sign * head, radius - 12)); g.fill();
      g.lineWidth = 2; g.setLineDash([6, 5]); line(end, body + 12, r); g.setLineDash([]);
    }

    // Satellites: first the dots, then the names that find room, the chosen one first.
    const list = s.satellites.filter((q) => q.el > 0).sort((a, b) => (b.chosen - a.chosen) || (b.el - a.el));
    for (const q of [...list].reverse()) {
      const [x, y] = at(q.az, r * 0.88), size = q.chosen ? 9 : 5.5;
      g.beginPath(); g.arc(x, y, size, 0, 2 * Math.PI);
      if (q.ok) { g.fillStyle = C.green; g.fill(); } else { g.fillStyle = C.well; g.fill(); g.strokeStyle = C.stale; g.lineWidth = 2; g.stroke(); }
      if (q.chosen) { g.strokeStyle = "#fff"; g.lineWidth = 2.5; g.beginPath(); g.arc(x, y, 13, 0, 2 * Math.PI); g.stroke(); }
    }
    const taken = [];
    for (const q of list) {
      g.font = q.chosen ? `700 16px ${SANS}` : `13px ${SANS}`;
      const width = g.measureText(q.name).width, [x, y] = at(q.az, r * 0.88 - (q.chosen ? 22 : 13));
      const side = Math.sin((q.az - base) * RAD), left = x - width * (side + 1) / 2, box = [left - 4, y - 9, left + width + 4, y + 9];
      if (taken.some((t) => box[0] < t[2] && box[2] > t[0] && box[1] < t[3] && box[3] > t[1])) continue;
      if (Math.hypot(Math.max(box[0] - cx, 0, cx - box[2]), y - cy) < body + 6) continue;
      taken.push(box);
      g.textAlign = "left"; g.lineWidth = 4; g.strokeStyle = C.well; g.strokeText(q.name, left, y);
      g.fillStyle = q.chosen ? "#fff" : q.ok ? C.ink : C.stale; g.fillText(q.name, left, y);
    }
  }

  function drawLevel(canvas, s) {
    const p = prepare(canvas);
    if (!p) return;
    const { g, w, h } = p, cx = w / 2, cy = h / 2, r = Math.max(40, Math.min(w, h) / 2 - 22), full = 6; // deg at the edge
    const at = (compass, radius) => [cx + Math.sin((compass - s.base) * RAD) * radius, cy - Math.cos((compass - s.base) * RAD) * radius];
    g.fillStyle = C.well; g.strokeStyle = C.line2; g.lineWidth = 1.5;
    g.beginPath(); g.arc(cx, cy, r, 0, 2 * Math.PI); g.fill(); g.stroke();
    g.strokeStyle = C.line; g.lineWidth = 1;
    g.beginPath(); g.moveTo(cx - r, cy); g.lineTo(cx + r, cy); g.moveTo(cx, cy - r); g.lineTo(cx, cy + r); g.stroke();
    g.textAlign = "center"; g.textBaseline = "middle"; g.fillStyle = C.ink; g.font = `700 15px ${SANS}`;
    if (s.zero !== null) for (const [d, name] of [[0, "N"], [90, "E"], [180, "S"], [270, "W"]]) g.fillText(name, ...at(d, r + 12));
    g.strokeStyle = C.ink; g.lineWidth = 2;
    g.beginPath(); g.arc(cx, cy, r * 0.32, 0, 2 * Math.PI); g.stroke();
    if (s.tilt === null) {
      g.fillStyle = C.dim; g.font = `14px ${SANS}`; g.fillText("Tilt not known", cx, cy - r * 0.6);
      return;
    }
    // Like the bubble of a spirit level, it goes to the high side.
    const [x, y] = at(s.direction + 180, Math.min(1, s.tilt / full) * (r - 14));
    g.fillStyle = s.old ? C.stale : s.ok ? C.green : C.amber;
    g.beginPath(); g.arc(x, y, 13, 0, 2 * Math.PI); g.fill();
    if (!s.ok) { // the side to raise
      const [ax, ay] = at(s.direction, r - 4), [bx, by] = at(s.direction - 9, r - 22), [dx, dy] = at(s.direction + 9, r - 22);
      g.beginPath(); g.moveTo(ax, ay); g.lineTo(bx, by); g.lineTo(dx, dy); g.fill();
    }
  }

  const SIDES = ["north", "north-east", "east", "south-east", "south", "south-west", "west", "north-west"];
  const side = (compass) => SIDES[Math.round(mod(compass) / 45) % 8];
  function fromCoax(compass, zero) {
    const d = Math.round(mod(compass - zero));
    if (d < 15 || d > 345) return "that of the coax connector";
    return d <= 180 ? `${d} deg clockwise from the coax connector` : `${360 - d} deg counter-clockwise from the coax connector`;
  }

  function fillChoice(list) {
    const key = JSON.stringify(list.map((s) => [s.name, s.longitude]));
    if (!list.length || $("place-target").dataset.key === key || document.activeElement === $("place-target")) return;
    $("place-target").dataset.key = key;
    $("place-target").replaceChildren(el("option", { value: "" }, "All satellites"),
      ...list.filter((s) => num(s.longitude)).map((s) => el("option", { value: String(s.longitude) }, s.name)));
    $("place-target").value = V.chosen;
    if ($("place-target").value !== V.chosen) { V.chosen = ""; $("place-target").value = ""; }
  }

  function render() {
    if (S.view !== "placing") return;
    imu.renderMissing($("place-problem"));
    fillChoice(S.imu?.placing?.satellites || []);
    const p = help(), l = p?.level, live = S.imu?.info?.link === "up" && !imu.stale() && S.imu.orientation?.source === "imu";
    const zero = num(p?.heading_offset) ? p.heading_offset : null, turn = num(p?.turn) ? p.turn : null;
    const near = turn !== null && Math.abs(turn) < 3;
    const [text, color] = !S.online ? ["No connection", "stale"] : !p ? [V.error || imu.missing() || "Loading", "stale"]
      : p.problem ? [p.dead_zone ? "Site not known" : "Direction not known", "act"]
      : p.ok ? ["Good, leave it here", "ok"]
      : turn === null ? ["Out of reach", "act"]
      : near ? ["Leave it here, no place is better", "act"]
      : [`Turn ${Math.abs(turn).toFixed(0)} deg ${turn > 0 ? "clockwise" : "counter-clockwise"}`, "act"];
    // While the unit is turned or shaken the compass swings, so nothing is promised.
    const settling = S.online && !!p?.settling && !p.problem;
    put($("place-do"), !settling ? text : p.ok ? "Hold still" : turn === null ? text : text.replace("Turn", "Turn about"));
    $("place-do").className = settling ? "stale" : color;
    // The box for problems already says that the direction is missing.
    put($("place-why"), settling ? "Settling. Hold the unit still for a moment, then read the direction." : p && !p.problem ? sentence(p.message) : "");
    put($("place-live"), !p || p.problem ? "" : live
      ? "Seen from above. This follows while you turn the unit."
      : "Seen from above. This does not follow while you turn the unit: without live values of the motion sensor, align the dish again afterwards.");
    $("place-live").className = "hint" + (live || !p || p.problem ? "" : " act");

    const flat = num(l?.tilt), down = num(l?.direction) ? l.direction : 0;
    put($("level-do"), !flat ? "Tilt not known" : l.ok ? (l.partial ? "Level across the view" : "Level") : `Raise the ${side(down)} side`);
    $("level-do").className = "bigstate " + (!flat ? "stale" : l.ok ? "ok" : "act");
    put($("level-why"), !flat ? "The motion sensor or an orientation run measures the tilt."
      : `Tilt ${fixed(l.tilt)} deg.${l.ok ? "" : zero === null ? "" : ` The side to raise is ${fromCoax(down, zero)}.`}${l.partial ? " Only the tilt across the view of the dish is known, an orientation run measures the rest." : ""}`);

    const s = S.snap, az = s && num(s.az.value) && zero !== null ? imu.look(s.az.value, s.el.value ?? 30).compass : null, lim = limits();
    const zone = p?.dead_zone || (zero !== null ? { from: mod(zero - lim.az_min), to: mod(zero - lim.az_max) } : null);
    const whole = (v) => Math.round(v * 2) / 2;
    redrawIfChanged("place-map", {
      up: V.up, zero: zero === null ? null : whole(zero), zone: zone && { from: whole(zone.from), to: whole(zone.to) }, turn: turn === null || p.ok ? null : whole(turn),
      dish: az === null ? null : whole(az), old: !!ctx.age("az"),
      satellites: (p?.satellites || []).filter((q) => num(q.compass_az)).map((q) =>
        ({ name: q.name, az: whole(q.compass_az), el: q.el, ok: q.ok, chosen: V.chosen !== "" && String(q.longitude) === V.chosen })),
    }, drawTop);
    redrawIfChanged("level", { tilt: flat ? +l.tilt.toFixed(1) : null, direction: Math.round(down), ok: !!l?.ok, old: !!l && !live && S.imu?.info?.link === "up",
      zero: zero === null ? null : 0, base: V.up === "unit" && zero !== null ? whole(zero) : 0 }, drawLevel);

    const hits = p?.satellites || [], reach = hits.filter((q) => q.ok).length, mine = hits.find((q) => V.chosen !== "" && String(q.longitude) === V.chosen);
    facts($("place-facts"), [
      ["Dead zone, compass", zone ? `${fixed(zone.from, 0)} to ${fixed(zone.to, 0)} deg` : "--", ""],
      ["Coax connector towards", zero === null ? "--" : `${fixed(zero, 0)} deg`, ""],
      ...(mine ? [["Chosen satellite", `${fixed(mine.compass_az, 0)} deg, elevation ${fixed(mine.el, 0)}`, ""],
        ["Within reach", mine.ok ? "yes" : { elevation: "no, elevation", dead_zone: "no, dead zone" }[mine.reason] || "no", ""]] : []),
      ["Satellites within reach", hits.length ? `${reach} of ${hits.length}` : "--", ""],
      ...imu.orientationRows()]);
    ask();
  }

  function setUp(up) {
    V.up = up;
    document.querySelectorAll("[data-up]").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.up === up)));
    render();
  }
  document.querySelectorAll("[data-up]").forEach((b) => b.addEventListener("click", () => setUp(b.dataset.up)));
  $("place-target").addEventListener("change", (event) => {
    Object.assign(V, { chosen: event.target.value, own: null, at: 0, error: "" });
    event.target.blur();
    render();
  });
  setUp("north");
  return { render };
}

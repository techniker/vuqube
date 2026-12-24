// From dish angles to directions on the sky and back, with the unit turned and leaning as measured.
// The service calculates in the same way, see Pose in orientation.py.
import { dot, mul, rotation, sky, turn } from "./gl.js";
import { mod } from "./instruments.js";

const RAD = Math.PI / 180;
const UP = [0, 0, 1];
const asin = (v) => Math.asin(Math.min(1, Math.max(-1, v))) / RAD;

/**
 * q: zero, the compass direction of azimuth 0; raise, the elevation correction; tx and ty, the lean towards east and north in deg;
 * corrected, whether directions allow for the lean; gravity, whether the dish measures its elevation against gravity or the base.
 */
export function baseMatrix({ zero, tx, ty }) {
  const heading = rotation(UP, -zero), tilt = Math.hypot(tx, ty);
  return tilt < 0.01 ? heading : mul(rotation([-ty, tx, 0], tilt), heading);
}

/** The direction the dish looks in, as a vector (east, north, up). */
export function boresight(q, az, dishEl, base = baseMatrix(q)) {
  let el = dishEl - q.raise;
  if (!q.corrected) return sky(q.zero + az, el);
  if (q.gravity) { // find the elevation above the base that gives this one above the horizon
    const ahead = Math.sin(az * RAD) * base[2] + Math.cos(az * RAD) * base[6];
    el = asin(Math.sin(el * RAD) / Math.hypot(ahead, base[10])) - Math.atan2(ahead, base[10]) / RAD;
  }
  return turn(base, sky(az, el));
}

export const angles = (v) => ({ compass: mod(Math.atan2(v[0], v[1]) / RAD), el: asin(v[2]) });

/** Azimuth and elevation above the base of a direction. */
export function joints(base, v) {
  const [x, y, z] = [0, 1, 2].map((i) => dot(base.slice(i * 4, i * 4 + 3), v));
  return { az: mod(Math.atan2(x, y) / RAD), el: asin(z) };
}

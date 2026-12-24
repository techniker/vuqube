// A little WebGL: matrices, solids built from boxes and turned profiles, and lines of a set width.
// World axes: x east, y north, z up. Matrices are column-major, as WebGL takes them.
const RAD = Math.PI / 180;

export const add = (a, b, k = 1) => [a[0] + b[0] * k, a[1] + b[1] * k, a[2] + b[2] * k];
export const dot = (a, b) => a[0] * b[0] + a[1] * b[1] + a[2] * b[2];
export const cross = (a, b) => [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]];
export const unit = (a) => { const n = Math.hypot(...a) || 1; return [a[0] / n, a[1] / n, a[2] / n]; };
/** The unit vector towards a compass direction and an elevation. */
export const sky = (compass, el) =>
  [Math.sin(compass * RAD) * Math.cos(el * RAD), Math.cos(compass * RAD) * Math.cos(el * RAD), Math.sin(el * RAD)];

export function mul(a, b) {
  const out = new Array(16);
  for (let c = 0; c < 4; c++) for (let r = 0; r < 4; r++) {
    out[c * 4 + r] = a[r] * b[c * 4] + a[4 + r] * b[c * 4 + 1] + a[8 + r] * b[c * 4 + 2] + a[12 + r] * b[c * 4 + 3];
  }
  return out;
}
/** Turn by `deg` about an axis through the origin, right-handed. */
export function rotation(axis, deg) {
  const [x, y, z] = unit(axis), s = Math.sin(deg * RAD), c = Math.cos(deg * RAD), t = 1 - c;
  return [t * x * x + c, t * x * y + s * z, t * x * z - s * y, 0, t * x * y - s * z, t * y * y + c, t * y * z + s * x, 0,
    t * x * z + s * y, t * y * z - s * x, t * z * z + c, 0, 0, 0, 0, 1];
}
export const IDENTITY = [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1];
export const turn = (m, [x, y, z]) =>
  [m[0] * x + m[4] * y + m[8] * z, m[1] * x + m[5] * y + m[9] * z, m[2] * x + m[6] * y + m[10] * z];
export function perspective(fov, aspect, near, far) {
  const f = 1 / Math.tan((fov * RAD) / 2);
  return [f / aspect, 0, 0, 0, 0, f, 0, 0, 0, 0, (far + near) / (near - far), -1, 0, 0, (2 * far * near) / (near - far), 0];
}
export function lookAt(eye, at, up = [0, 0, 1]) {
  const back = unit(add(eye, at, -1)), right = unit(cross(up, back)), top = cross(back, right);
  return [right[0], top[0], back[0], 0, right[1], top[1], back[1], 0, right[2], top[2], back[2], 0,
    -dot(right, eye), -dot(top, eye), -dot(back, eye), 1];
}

export const rgb = (hex) => [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16) / 255);

/** Triangles with a normal and a colour at each corner. */
export class Solid {
  data = [];
  triangle(points, normals, color) {
    points.forEach((p, i) => this.data.push(...p, ...normals[i], ...color));
    return this;
  }
  quad(a, b, c, d, color, normals) {
    const n = unit(cross(add(b, a, -1), add(d, a, -1))), [na, nb, nc, nd] = normals || [n, n, n, n];
    return this.triangle([a, b, c], [na, nb, nc], color).triangle([a, c, d], [na, nc, nd], color);
  }
  /** A box with half sizes along three axes of its own. */
  box(centre, half, color, x = [1, 0, 0], y = [0, 1, 0]) {
    const z = cross(x, y);
    const at = (i, j, k) => add(add(add(centre, x, i * half[0]), y, j * half[1]), z, k * half[2]);
    for (const s of [-1, 1]) {
      this.quad(at(s, -s, -1), at(s, s, -1), at(s, s, 1), at(s, -s, 1), color);
      this.quad(at(s, s, -1), at(-s, s, -1), at(-s, s, 1), at(s, s, 1), color);
      this.quad(at(-1, -s, s), at(1, -s, s), at(1, s, s), at(-1, s, s), color);
    }
    return this;
  }
  /** A bar of square section between two points. */
  bar(a, b, half, color) {
    const y = unit(add(b, a, -1)), x = unit(cross(y, Math.abs(y[2]) > 0.9 ? [1, 0, 0] : [0, 0, 1]));
    return this.box(add(a, add(b, a, -1), 0.5), [half, Math.hypot(...add(b, a, -1)) / 2, half], color, x, y);
  }
  /** Turn a profile of [radius, height] around an axis; its edges stay sharp unless `smooth`. */
  lathe(profile, color, { origin = [0, 0, 0], axis = [0, 0, 1], sides = 48, smooth = false } = {}) {
    const x = unit(cross(axis, Math.abs(axis[2]) > 0.9 ? [0, 1, 0] : [0, 0, 1])), y = cross(axis, x);
    const out = (a) => add(x.map((v) => v * Math.cos(a)), y, Math.sin(a));
    const at = ([r, h], a) => add(add(origin, axis, h), out(a), r);
    const slope = (i) => { const p = profile[i], q = profile[i + 1]; return unit([q[1] - p[1], p[0] - q[0], 0]); };
    const normal = (s, a) => add(out(a).map((v) => v * s[0]), axis, s[1]);
    for (let i = 0; i < profile.length - 1; i++) {
      const low = smooth && i ? unit(add(slope(i - 1), slope(i))) : slope(i);
      const high = smooth && i < profile.length - 2 ? unit(add(slope(i + 1), slope(i))) : slope(i);
      for (let k = 0; k < sides; k++) {
        const a = (2 * Math.PI * k) / sides, b = (2 * Math.PI * (k + 1)) / sides;
        this.quad(at(profile[i], a), at(profile[i], b), at(profile[i + 1], b), at(profile[i + 1], a), color,
          [normal(low, a), normal(low, b), normal(high, b), normal(high, a)]);
      }
    }
    return this;
  }
}

const SOLID_VS = `
attribute vec3 position, normal, color; uniform mat4 view, model;
varying vec3 vNormal, vColor, vPos;
void main() {
  vec4 p = model * vec4(position, 1.0);
  vPos = p.xyz; vNormal = mat3(model) * normal; vColor = color; gl_Position = view * p;
}`;
const SOLID_FS = `
precision mediump float;
uniform vec3 eye; uniform vec4 flat_; uniform float near; varying vec3 vNormal, vColor, vPos;
void main() {
  if (flat_.a > 0.0) {
    float alpha = flat_.a * mix(1.0, near, smoothstep(-0.05, 0.25, dot(normalize(vPos), normalize(eye))));
    gl_FragColor = vec4(flat_.rgb * alpha, alpha); return;
  }
  vec3 n = normalize(vNormal), v = normalize(eye - vPos);
  if (dot(n, v) < 0.0) n = -n;
  float key = max(dot(n, normalize(vec3(-0.45, -0.35, 0.82))), 0.0), fill = max(dot(n, v), 0.0);
  gl_FragColor = vec4(vColor * (0.3 + 0.16 * n.z + 0.5 * key + 0.24 * fill), 1.0);
}`;
// Each segment is a rectangle on the screen. An end behind the eye is moved to the front plane.
const LINE_VS = `
attribute vec3 a, b; attribute vec4 corner; uniform mat4 view, model; uniform vec2 size; uniform float width;
varying float vAlong; varying vec3 vPos;
void main() {
  vec4 wa = model * vec4(a, 1.0), wb = model * vec4(b, 1.0), A = view * wa, B = view * wb;
  float n = 0.02, ta = 0.0, tb = 1.0;
  if (A.w < n && B.w < n) { gl_Position = vec4(2.0, 2.0, 2.0, 1.0); vAlong = 0.0; vPos = wa.xyz; return; }
  if (A.w < n) ta = (n - A.w) / (B.w - A.w);
  if (B.w < n) tb = (n - A.w) / (B.w - A.w);
  vec4 P = mix(A, B, ta), Q = mix(A, B, tb);
  vec2 d = (Q.xy / Q.w - P.xy / P.w) * size;
  d = length(d) > 0.0001 ? normalize(d) : vec2(1.0, 0.0);
  float t = corner.y > 0.5 ? tb : ta;
  vec4 at = corner.y > 0.5 ? Q : P;
  at.xy += vec2(-d.y, d.x) * corner.x * width / size * at.w;
  gl_Position = at; vAlong = mix(corner.z, corner.w, t); vPos = mix(wa.xyz, wb.xyz, t);
}`;
const LINE_FS = `
precision mediump float;
uniform vec4 color; uniform float dash, near; uniform vec3 eye; varying float vAlong; varying vec3 vPos;
void main() {
  if (dash > 0.0 && fract(vAlong / dash) > 0.55) discard;
  // What lies between the eye and the dish is fainter, so that it does not cover the dish.
  float alpha = color.a * mix(1.0, near, smoothstep(-0.05, 0.25, dot(normalize(vPos), normalize(eye))));
  gl_FragColor = vec4(color.rgb * alpha, alpha);
}`;

function program(gl, vertex, fragment) {
  const p = gl.createProgram();
  for (const [type, source] of [[gl.VERTEX_SHADER, vertex], [gl.FRAGMENT_SHADER, fragment]]) {
    const shader = gl.createShader(type);
    gl.shaderSource(shader, source);
    gl.compileShader(shader);
    gl.attachShader(p, shader);
  }
  gl.linkProgram(p);
  if (!gl.getProgramParameter(p, gl.LINK_STATUS) && !gl.isContextLost()) throw new Error(gl.getProgramInfoLog(p) || "shader");
  const names = (count, info, place) => Object.fromEntries(Array.from({ length: gl.getProgramParameter(p, count) },
    (_, i) => { const { name } = gl[info](p, i); return [name, gl[place](p, name)]; }));
  return { p, u: names(gl.ACTIVE_UNIFORMS, "getActiveUniform", "getUniformLocation"),
    a: names(gl.ACTIVE_ATTRIBUTES, "getActiveAttrib", "getAttribLocation") };
}

/** Draws solids and lines on a canvas. Throws if the browser has no WebGL. */
export class Painter {
  constructor(canvas) {
    const gl = canvas.getContext("webgl", { antialias: true, alpha: true, premultipliedAlpha: true });
    if (!gl) throw new Error("no WebGL");
    this.gl = gl;
    this.canvas = canvas;
    this.solids = program(gl, SOLID_VS, SOLID_FS);
    this.lineArt = program(gl, LINE_VS, LINE_FS);
    gl.enable(gl.BLEND);
    gl.blendFunc(gl.ONE, gl.ONE_MINUS_SRC_ALPHA);
    gl.enable(gl.DEPTH_TEST);
    gl.depthFunc(gl.LEQUAL);
  }
  buffer(shape, data, count) {
    const { gl } = this;
    shape ??= { buffer: gl.createBuffer() };
    gl.bindBuffer(gl.ARRAY_BUFFER, shape.buffer);
    gl.bufferData(gl.ARRAY_BUFFER, new Float32Array(data), gl.STATIC_DRAW);
    shape.count = count;
    return shape;
  }
  solid(solid, shape) { return this.buffer(shape, solid.data, solid.data.length / 9); }
  /** Lines from a list of paths, each a list of points. Give `shape` to replace its content. */
  lines(paths, shape) {
    const data = [];
    let count = 0;
    for (const path of paths) {
      let along = 0;
      for (let i = 1; i < path.length; i++) {
        const a = path[i - 1], b = path[i], next = along + Math.hypot(...add(b, a, -1));
        for (const [side, end] of [[-1, 0], [1, 0], [1, 1], [-1, 0], [1, 1], [-1, 1]]) data.push(...a, ...b, side, end, along, next);
        count += 6;
        along = next;
      }
    }
    return this.buffer(shape, data, count);
  }
  begin(view, eye) {
    const { gl, canvas } = this, scale = Math.min(window.devicePixelRatio || 1, 2);
    const w = Math.round(canvas.clientWidth * scale), h = Math.round(canvas.clientHeight * scale);
    if (canvas.width !== w || canvas.height !== h) { canvas.width = w; canvas.height = h; }
    gl.viewport(0, 0, w, h);
    gl.depthMask(true);
    gl.clearColor(0, 0, 0, 0);
    gl.clear(gl.COLOR_BUFFER_BIT | gl.DEPTH_BUFFER_BIT);
    Object.assign(this, { scale, size: [w, h] });
    for (const { p, u } of [this.solids, this.lineArt]) {
      gl.useProgram(p);
      gl.uniformMatrix4fv(u.view, false, view);
      gl.uniform3fv(u.eye, eye);
    }
  }
  use({ p, a }, shape, layout, stride) {
    const { gl } = this;
    gl.useProgram(p);
    gl.bindBuffer(gl.ARRAY_BUFFER, shape.buffer);
    for (let i = 0; i < 4; i++) gl.disableVertexAttribArray(i);
    for (const [name, n, from] of layout) {
      if (!(a[name] >= 0)) continue;
      gl.enableVertexAttribArray(a[name]);
      gl.vertexAttribPointer(a[name], n, gl.FLOAT, false, stride * 4, from * 4);
    }
  }
  /** Lit, or in one flat colour [r, g, b, alpha] that hides nothing behind it. */
  drawSolid(shape, model = IDENTITY, flat = null, near = 1) {
    if (!shape.count) return;
    const { gl, solids } = this;
    this.use(solids, shape, [["position", 3, 0], ["normal", 3, 3], ["color", 3, 6]], 9);
    gl.uniformMatrix4fv(solids.u.model, false, model);
    gl.uniform4fv(solids.u.flat_, flat || [0, 0, 0, 0]);
    gl.uniform1f(solids.u.near, near);
    gl.depthMask(!flat);
    gl.drawArrays(gl.TRIANGLES, 0, shape.count);
  }
  drawLines(shape, color, { width = 1, alpha = 1, dash = 0, near = 1, model = IDENTITY } = {}) {
    if (!shape.count) return;
    const { gl, lineArt } = this, { u } = lineArt;
    this.use(lineArt, shape, [["a", 3, 0], ["b", 3, 3], ["corner", 4, 6]], 10);
    gl.uniformMatrix4fv(u.model, false, model);
    gl.uniform2fv(u.size, this.size);
    gl.uniform1f(u.width, width * this.scale);
    gl.uniform4fv(u.color, [...color, alpha]);
    gl.uniform1f(u.dash, dash);
    gl.uniform1f(u.near, near);
    gl.depthMask(false);
    gl.drawArrays(gl.TRIANGLES, 0, shape.count);
  }
}

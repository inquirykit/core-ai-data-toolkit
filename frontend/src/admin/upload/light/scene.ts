// The WebGL over the upload board. Light only when something happens, and nothing at all between: the frame loop
// stops once the last point has faded, so an idle board costs no frames. What it draws:
//   portal  while files are dragged over the window: points stream in from round the pointer and swirl into it
//   burst   a dropped file bursts where it was let go, then its points fly onto its card and are taken in
//   move    a file sent to another box streams from where its card was to where it now is
//   lift    a file sent: its card's points rise and fade
//   squeeze a file made smaller: points from wide round its card are drawn into its middle
//   scatter a file removed: its card breaks into points that drift apart and fade
// Points on the board are in its space (they pan and zoom with it); the portal's are in the window's pixels. The
// board says where each file's card is (``Live.targets``); the points find it there, even while it moves.
import { FULLSCREEN_VS, fullscreen, program, type Scene } from "./gl";

export type RGB = [number, number, number];

export interface Rect {
  x: number;
  y: number;
  w: number;
  h: number;
}

export interface Live {
  /** The board's pan and zoom: screen = board * zoom + offset. */
  view: [number, number, number];
  hover: { x: number; y: number };
  /** Files are being dragged over the window. */
  dragging: boolean;
  /** A drop, in screen pixels: the portal's points are thrown off it. */
  shock: { x: number; y: number; t: number } | null;
  /** Each file's card by the scene's number for it, in the board's space. */
  targets: Map<number, Rect>;
  /** Starts the frame loop, if it stopped. */
  wake(): void;
}

export function makeLive(): Live {
  return { view: [0, 0, 1], hover: { x: 0, y: 0 }, dragging: false, shock: null, targets: new Map(), wake: () => {} };
}

const MAX = 16000;
/** Points a second, streaming into the pointer while files are dragged over. */
const PORTAL_RATE = 420;

/** A dropped file's burst: more points for more bytes, within reason. */
export const swarmSize = (bytes: number) => Math.round(Math.min(200, 80 + 14 * Math.log2(1 + bytes / 1024)));

const PORTAL = 0;
const FLY = 1;
const LIFT = 2;
const SCATTER = 3;

interface Sim {
  n: number;
  x: Float32Array;
  y: Float32Array;
  vx: Float32Array;
  vy: Float32Array;
  col: Float32Array;
  alpha: Float32Array;
  size: Float32Array;
  born: Float32Array;
  /** Where in its card a point lands, as shares of its width and height. */
  u: Float32Array;
  v: Float32Array;
  file: Int32Array;
  kind: Uint8Array;
  /** Taken in: fading where it landed. */
  done: Uint8Array;
}

function makeSim(): Sim {
  const f = () => new Float32Array(MAX);
  return {
    n: 0,
    x: f(),
    y: f(),
    vx: f(),
    vy: f(),
    col: new Float32Array(MAX * 3),
    alpha: f(),
    size: f(),
    born: f(),
    u: f(),
    v: f(),
    file: new Int32Array(MAX),
    kind: new Uint8Array(MAX),
    done: new Uint8Array(MAX),
  };
}

function removeAt(s: Sim, i: number) {
  const last = --s.n;
  for (const arr of [s.x, s.y, s.vx, s.vy, s.alpha, s.size, s.born, s.u, s.v]) arr[i] = arr[last];
  s.file[i] = s.file[last];
  s.kind[i] = s.kind[last];
  s.done[i] = s.done[last];
  s.col.copyWithin(i * 3, last * 3, last * 3 + 3);
}

const POINTS_VS = `#version 300 es
in vec2 pos; in vec3 col; in float alpha; in float size;
uniform vec2 uView; uniform float uDpr;
out vec4 vCol;
void main() {
  vec2 c = pos / uView * 2.0 - 1.0;
  gl_Position = vec4(c.x, -c.y, 0.0, 1.0);
  gl_PointSize = size * uDpr;
  vCol = vec4(col, alpha);
}`;
const POINTS_FS = `#version 300 es
precision highp float;
in vec4 vCol; out vec4 o;
void main() {
  float d = length(gl_PointCoord - 0.5) * 2.0;
  float a = pow(max(0.0, 1.0 - d), 1.6) * vCol.a;
  o = vec4(vCol.rgb * a + a * a * 0.25, a);
}`;
const FADE_FS = `#version 300 es
precision highp float;
in vec2 uv; uniform sampler2D uPrev; uniform float uKeep; out vec4 o;
void main() { vec4 p = texture(uPrev, uv); o = max(p * uKeep - 2.0 / 255.0, 0.0); }`;
const BLIT_FS = `#version 300 es
precision highp float;
in vec2 uv; uniform sampler2D uTex; out vec4 o;
void main() { o = texture(uTex, uv); }`;

export interface BoardScene extends Scene {
  /** A dropped file's burst at a point in the board's space; its points then fly onto its card. */
  burst(file: number, color: RGB, bytes: number, x: number, y: number): void;
  /** A file sent elsewhere: its points leave where its card was (``from``, the board's space) for where it is now. */
  move(file: number, color: RGB, from: Rect): void;
  /** Upload: points rise off the card and fade. */
  lift(file: number, color: RGB, from: Rect): void;
  /** Made smaller: points from a ring wide round the card are pulled into a band across its middle. */
  squeeze(file: number, color: RGB, at: Rect): void;
  /** Removed: the card's points drift apart from its middle and fade. */
  scatter(file: number, color: RGB, at: Rect): void;
}

export function makeScene(gl: WebGL2RenderingContext, live: Live): BoardScene {
  const sim = makeSim();
  const pts = program(gl, POINTS_VS, POINTS_FS);
  const fade = program(gl, FULLSCREEN_VS, FADE_FS);
  const blit = program(gl, FULLSCREEN_VS, BLIT_FS);
  const drawFade = fullscreen(gl, fade);
  const drawBlit = fullscreen(gl, blit);
  const u = (p: WebGLProgram, name: string) => gl.getUniformLocation(p, name);

  const STRIDE = 7;
  const data = new Float32Array(MAX * STRIDE);
  const vao = gl.createVertexArray();
  gl.bindVertexArray(vao);
  const buf = gl.createBuffer();
  gl.bindBuffer(gl.ARRAY_BUFFER, buf);
  gl.bufferData(gl.ARRAY_BUFFER, data.byteLength, gl.DYNAMIC_DRAW);
  const attr = (name: string, size: number, offset: number) => {
    const loc = gl.getAttribLocation(pts, name);
    gl.enableVertexAttribArray(loc);
    gl.vertexAttribPointer(loc, size, gl.FLOAT, false, STRIDE * 4, offset * 4);
  };
  attr("pos", 2, 0);
  attr("col", 3, 2);
  attr("alpha", 1, 5);
  attr("size", 1, 6);
  gl.bindVertexArray(null);

  // Two textures the trails go back and forth between.
  let targets: { tex: WebGLTexture; fbo: WebGLFramebuffer }[] = [];
  const clearAll = () => {
    for (const t of targets) {
      gl.bindFramebuffer(gl.FRAMEBUFFER, t.fbo);
      gl.clearColor(0, 0, 0, 0);
      gl.clear(gl.COLOR_BUFFER_BIT);
    }
    gl.bindFramebuffer(gl.FRAMEBUFFER, null);
    gl.clearColor(0, 0, 0, 0);
    gl.clear(gl.COLOR_BUFFER_BIT);
  };
  const makeTargets = (width: number, height: number) => {
    for (const t of targets) {
      gl.deleteTexture(t.tex);
      gl.deleteFramebuffer(t.fbo);
    }
    targets = [0, 1].map(() => {
      const tex = gl.createTexture()!;
      gl.bindTexture(gl.TEXTURE_2D, tex);
      gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA8, width, height, 0, gl.RGBA, gl.UNSIGNED_BYTE, null);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
      const fbo = gl.createFramebuffer()!;
      gl.bindFramebuffer(gl.FRAMEBUFFER, fbo);
      gl.framebufferTexture2D(gl.FRAMEBUFFER, gl.COLOR_ATTACHMENT0, gl.TEXTURE_2D, tex, 0);
      return { tex, fbo };
    });
    clearAll();
  };
  let front = 0;
  let lastView = "";
  let owed = 0;
  let quiet = 0;

  const now = () => performance.now() / 1000;
  const add = (kind: number, file: number, x: number, y: number, vx: number, vy: number, color: readonly number[], size: number, born: number) => {
    if (sim.n >= MAX) return;
    const i = sim.n++;
    sim.x[i] = x;
    sim.y[i] = y;
    sim.vx[i] = vx;
    sim.vy[i] = vy;
    sim.born[i] = born;
    sim.u[i] = 0.06 + Math.random() * 0.88;
    sim.v[i] = 0.1 + Math.random() * 0.8;
    sim.file[i] = file;
    sim.kind[i] = kind;
    sim.done[i] = 0;
    sim.alpha[i] = kind === PORTAL ? 0 : 0.95;
    sim.size[i] = size;
    const j = 0.75 + Math.random() * 0.5;
    sim.col[i * 3] = Math.min(1, color[0] * j);
    sim.col[i * 3 + 1] = Math.min(1, color[1] * j);
    sim.col[i * 3 + 2] = Math.min(1, color[2] * j);
  };

  function stepPortal(i: number, t: number, dt: number) {
    const dx = sim.x[i] - live.hover.x;
    const dy = sim.y[i] - live.hover.y;
    const dist = Math.hypot(dx, dy) + 1;
    const shock = live.shock;
    if (shock && t - shock.t < 0.06) {
      const sx = sim.x[i] - shock.x;
      const sy = sim.y[i] - shock.y;
      const sd = Math.hypot(sx, sy) + 1;
      sim.vx[i] += (sx / sd) * 900;
      sim.vy[i] += (sy / sd) * 900;
    }
    if (live.dragging) {
      // Inward and round: a spiral into the pointer, taken in at its middle.
      sim.alpha[i] = Math.min(0.7, sim.alpha[i] + dt * 2);
      const pull = 260 + 90000 / (dist + 120);
      sim.vx[i] += (-(dx / dist) * pull - (dy / dist) * pull * 0.85) * dt;
      sim.vy[i] += (-(dy / dist) * pull + (dx / dist) * pull * 0.85) * dt;
      if (dist < 16) sim.done[i] = 1;
    } else sim.done[i] = 1;
    sim.vx[i] *= 0.95;
    sim.vy[i] *= 0.95;
    sim.x[i] += sim.vx[i] * dt;
    sim.y[i] += sim.vy[i] * dt;
  }

  function stepFly(i: number, t: number, dt: number) {
    const age = t - sim.born[i];
    if (age < 0) return;
    const r = live.targets.get(sim.file[i]);
    if (age > 0.22 && r) {
      // Home in on its spot in the card: a spring that firms up, and taken in on arrival.
      const tx = r.x + sim.u[i] * r.w;
      const ty = r.y + sim.v[i] * r.h;
      const k = Math.min(1, (age - 0.22) / 0.45);
      sim.vx[i] += ((tx - sim.x[i]) * 70 * k - sim.vx[i] * 11 * k) * dt;
      sim.vy[i] += ((ty - sim.y[i]) * 70 * k - sim.vy[i] * 11 * k) * dt;
      if (Math.hypot(tx - sim.x[i], ty - sim.y[i]) < 3 || age > 2.2) sim.done[i] = 1;
    } else if (age > 2.5) sim.done[i] = 1;
    sim.vx[i] *= 0.985;
    sim.vy[i] *= 0.985;
    sim.x[i] += sim.vx[i] * dt;
    sim.y[i] += sim.vy[i] * dt;
  }

  function stepLift(i: number, t: number, dt: number) {
    const age = t - sim.born[i];
    if (age < 0) return;
    sim.vy[i] -= 900 * dt;
    sim.vx[i] *= 0.98;
    sim.x[i] += sim.vx[i] * dt;
    sim.y[i] += sim.vy[i] * dt;
    if (age > 0.5) sim.done[i] = 1;
  }

  function stepScatter(i: number, t: number, dt: number) {
    const age = t - sim.born[i];
    sim.vx[i] *= 0.94;
    sim.vy[i] *= 0.94;
    sim.x[i] += sim.vx[i] * dt;
    sim.y[i] += sim.vy[i] * dt;
    if (age > 0.35) sim.done[i] = 1;
  }

  return {
    resize(w, h, dpr) {
      makeTargets(Math.round(w * dpr), Math.round(h * dpr));
    },
    burst(file, color, bytes, x, y) {
      const t = now();
      const zoom = live.view[2];
      for (let k = swarmSize(bytes); k > 0; k--) {
        const a = Math.random() * Math.PI * 2;
        const v = (140 + Math.random() * 480) / zoom;
        add(FLY, file, x + (Math.random() - 0.5) * 8, y + (Math.random() - 0.5) * 8, Math.cos(a) * v, Math.sin(a) * v - 60 / zoom, color, 1.6 + Math.random() * 2.4, t + Math.random() * 0.08);
      }
      live.wake();
    },
    move(file, color, from) {
      const t = now();
      const zoom = live.view[2];
      for (let k = 0; k < 70; k++) {
        const a = Math.random() * Math.PI * 2;
        const v = (40 + Math.random() * 160) / zoom;
        add(FLY, file, from.x + Math.random() * from.w, from.y + Math.random() * from.h, Math.cos(a) * v, Math.sin(a) * v, color, 1.4 + Math.random() * 2.2, t + Math.random() * 0.12);
      }
      live.wake();
    },
    lift(file, color, from) {
      const t = now();
      const zoom = live.view[2];
      for (let k = 0; k < 80; k++) {
        add(LIFT, file, from.x + Math.random() * from.w, from.y + Math.random() * from.h, ((Math.random() - 0.5) * 120) / zoom, (-60 - Math.random() * 200) / zoom, color, 1.4 + Math.random() * 2, t + Math.random() * 0.35);
      }
      live.wake();
    },
    squeeze(file, color, at) {
      const t = now();
      const zoom = live.view[2];
      const [cx, cy] = [at.x + at.w / 2, at.y + at.h / 2];
      for (let k = 0; k < 110; k++) {
        const a = Math.random() * Math.PI * 2;
        const [rx, ry] = [at.w * (0.7 + Math.random() * 0.45), at.h * (1.3 + Math.random() * 1.1)];
        const before = sim.n;
        add(FLY, file, cx + Math.cos(a) * rx, cy + Math.sin(a) * ry, (-Math.cos(a) * 30) / zoom, (-Math.sin(a) * 30) / zoom, color, 1.3 + Math.random() * 2, t + Math.random() * 0.18);
        if (sim.n > before) {
          sim.u[before] = 0.3 + Math.random() * 0.4;
          sim.v[before] = 0.42 + Math.random() * 0.16;
        }
      }
      live.wake();
    },
    scatter(file, color, at) {
      const t = now();
      const zoom = live.view[2];
      const [cx, cy] = [at.x + at.w / 2, at.y + at.h / 2];
      for (let k = 0; k < 90; k++) {
        const [x, y] = [at.x + Math.random() * at.w, at.y + Math.random() * at.h];
        const v = (120 + Math.random() * 260) / zoom;
        const d = Math.hypot(x - cx, y - cy) + 1;
        add(SCATTER, file, x, y, ((x - cx) / d) * v, ((y - cy) / d) * v, color, 1.2 + Math.random() * 1.8, t);
      }
      live.wake();
    },
    frame(t, dt, w, h, dpr) {
      const [ox, oy, zoom] = live.view;
      // While files are dragged over: points stream in from round the pointer.
      if (live.dragging) {
        owed += PORTAL_RATE * dt;
        for (; owed >= 1; owed--) {
          const a = Math.random() * Math.PI * 2;
          const r = 180 + Math.random() * 320;
          add(PORTAL, -1, live.hover.x + Math.cos(a) * r, live.hover.y + Math.sin(a) * r, 0, 0, [0.55, 0.68, 1], 1.2 + Math.random() * 1.8, t);
        }
      }
      for (let i = sim.n - 1; i >= 0; i--) {
        if (sim.done[i]) {
          sim.alpha[i] -= dt * (sim.kind[i] === LIFT ? 2 : 3.5);
          sim.size[i] *= 1 - dt * 1.5;
          if (sim.kind[i] !== FLY) {
            sim.x[i] += sim.vx[i] * dt;
            sim.y[i] += sim.vy[i] * dt;
          }
          if (sim.alpha[i] <= 0) removeAt(sim, i);
        } else if (sim.kind[i] === PORTAL) stepPortal(i, t, dt);
        else if (sim.kind[i] === FLY) stepFly(i, t, dt);
        else if (sim.kind[i] === SCATTER) stepScatter(i, t, dt);
        else stepLift(i, t, dt);
      }
      if (live.shock && t > live.shock.t + 0.06) live.shock = null;

      // Done when nothing is left and the trails have faded: the window is cleared and the loop stops.
      quiet = sim.n === 0 && !live.dragging ? quiet + dt : 0;
      if (quiet > 0.5) {
        clearAll();
        quiet = 0;
        return false;
      }

      const grow = Math.pow(Math.min(2.5, Math.max(0.35, zoom)), 0.6);
      for (let i = 0; i < sim.n; i++) {
        const o = i * STRIDE;
        const board = sim.kind[i] !== PORTAL;
        data[o] = board ? sim.x[i] * zoom + ox : sim.x[i];
        data[o + 1] = board ? sim.y[i] * zoom + oy : sim.y[i];
        data[o + 2] = sim.col[i * 3];
        data[o + 3] = sim.col[i * 3 + 1];
        data[o + 4] = sim.col[i * 3 + 2];
        data[o + 5] = Math.max(0, sim.alpha[i]);
        data[o + 6] = board ? sim.size[i] * grow : sim.size[i];
      }

      const [src, dst] = [targets[front], targets[1 - front]];
      const W = Math.round(w * dpr);
      const H = Math.round(h * dpr);
      // Trails, shortened while the board moves, so a pan does not smear.
      const viewKey = live.view.map((v) => v.toFixed(2)).join();
      const panning = viewKey !== lastView;
      lastView = viewKey;
      gl.bindFramebuffer(gl.FRAMEBUFFER, dst.fbo);
      gl.viewport(0, 0, W, H);
      gl.disable(gl.BLEND);
      gl.useProgram(fade);
      gl.activeTexture(gl.TEXTURE0);
      gl.bindTexture(gl.TEXTURE_2D, src.tex);
      gl.uniform1i(u(fade, "uPrev"), 0);
      gl.uniform1f(u(fade, "uKeep"), panning ? 0.45 : 0.8);
      drawFade();
      gl.enable(gl.BLEND);
      gl.blendFunc(gl.ONE, gl.ONE);
      gl.useProgram(pts);
      gl.uniform2f(u(pts, "uView"), w, h);
      gl.uniform1f(u(pts, "uDpr"), dpr);
      gl.bindVertexArray(vao);
      gl.bindBuffer(gl.ARRAY_BUFFER, buf);
      gl.bufferSubData(gl.ARRAY_BUFFER, 0, data, 0, sim.n * STRIDE);
      gl.drawArrays(gl.POINTS, 0, sim.n);
      gl.bindVertexArray(null);

      // The window: cleared, then the trails over the board.
      gl.bindFramebuffer(gl.FRAMEBUFFER, null);
      gl.viewport(0, 0, W, H);
      gl.disable(gl.BLEND);
      gl.clearColor(0, 0, 0, 0);
      gl.clear(gl.COLOR_BUFFER_BIT);
      gl.useProgram(blit);
      gl.bindTexture(gl.TEXTURE_2D, dst.tex);
      gl.uniform1i(u(blit, "uTex"), 0);
      drawBlit();
      front = 1 - front;
      return true;
    },
  };
}

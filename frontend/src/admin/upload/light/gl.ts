// The little WebGL2 the upload board's light is drawn with, written by hand rather than a library: a program from two
// shaders, a canvas kept at the page's pixel ratio, and a frame loop that runs only while its scene has something to
// draw, so an idle board asks for no frames.
import { useCallback, useEffect, useRef, type RefObject } from "react";

export function program(gl: WebGL2RenderingContext, vs: string, fs: string): WebGLProgram {
  const shader = (type: number, src: string) => {
    const s = gl.createShader(type)!;
    gl.shaderSource(s, src);
    gl.compileShader(s);
    if (!gl.getShaderParameter(s, gl.COMPILE_STATUS)) throw new Error(gl.getShaderInfoLog(s) ?? "shader");
    return s;
  };
  const p = gl.createProgram()!;
  gl.attachShader(p, shader(gl.VERTEX_SHADER, vs));
  gl.attachShader(p, shader(gl.FRAGMENT_SHADER, fs));
  gl.linkProgram(p);
  if (!gl.getProgramParameter(p, gl.LINK_STATUS)) throw new Error(gl.getProgramInfoLog(p) ?? "link");
  return p;
}

/** "#60a5fa" as 0–1 channels. */
export function rgb(hex: string): [number, number, number] {
  const n = parseInt(hex.slice(1), 16);
  return [((n >> 16) & 255) / 255, ((n >> 8) & 255) / 255, (n & 255) / 255];
}

/** A full-screen triangle, for the fragment-shader passes. */
export const FULLSCREEN_VS = `#version 300 es
in vec2 a; out vec2 uv;
void main() { uv = a * 0.5 + 0.5; gl_Position = vec4(a, 0.0, 1.0); }`;

export function fullscreen(gl: WebGL2RenderingContext, p: WebGLProgram): () => void {
  const vao = gl.createVertexArray();
  gl.bindVertexArray(vao);
  const buf = gl.createBuffer();
  gl.bindBuffer(gl.ARRAY_BUFFER, buf);
  gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1, -1, 3, -1, -1, 3]), gl.STATIC_DRAW);
  const loc = gl.getAttribLocation(p, "a");
  gl.enableVertexAttribArray(loc);
  gl.vertexAttribPointer(loc, 2, gl.FLOAT, false, 0, 0);
  gl.bindVertexArray(null);
  return () => {
    gl.bindVertexArray(vao);
    gl.drawArrays(gl.TRIANGLES, 0, 3);
  };
}

export interface Scene {
  /** ``w`` and ``h`` in CSS pixels; ``dpr`` the ratio of the canvas's pixels to them. False when there is nothing
   * left to draw: the loop then stops, until woken. */
  frame(t: number, dt: number, w: number, h: number, dpr: number): boolean;
  resize?(w: number, h: number, dpr: number): void;
}

/**
 * Runs ``make``'s scene on ``canvas`` until the component goes: the canvas is kept at its box's size times the
 * pixel ratio (at most ``maxDpr``), and the scene's frame is called each animation frame while it has something to
 * draw; ``wake`` starts the frames again. ``failed`` is set when the browser has no WebGL2.
 */
export function useScene(canvas: RefObject<HTMLCanvasElement | null>, make: (gl: WebGL2RenderingContext) => Scene, maxDpr = 2) {
  const failed = useRef(false);
  const wakeRef = useRef(() => {});
  const makeRef = useRef(make);
  makeRef.current = make;
  useEffect(() => {
    const el = canvas.current;
    if (!el) return;
    const gl = el.getContext("webgl2", { antialias: true, premultipliedAlpha: true, alpha: true });
    if (!gl) {
      failed.current = true;
      return;
    }
    const scene = makeRef.current(gl);
    let w = 1;
    let h = 1;
    let dpr = 1;
    const fit = () => {
      const box = el.getBoundingClientRect();
      dpr = Math.min(devicePixelRatio || 1, maxDpr);
      w = Math.max(1, box.width);
      h = Math.max(1, box.height);
      el.width = Math.round(w * dpr);
      el.height = Math.round(h * dpr);
      scene.resize?.(w, h, dpr);
    };
    fit();
    const observer = new ResizeObserver(fit);
    observer.observe(el);
    let raf = 0;
    let running = false;
    let last = performance.now();
    const loop = (now: number) => {
      const dt = Math.min(0.05, (now - last) / 1000);
      last = now;
      gl.viewport(0, 0, el.width, el.height);
      if (scene.frame(now / 1000, dt, w, h, dpr)) raf = requestAnimationFrame(loop);
      else running = false;
    };
    wakeRef.current = () => {
      if (running) return;
      running = true;
      last = performance.now();
      raf = requestAnimationFrame(loop);
    };
    return () => {
      cancelAnimationFrame(raf);
      running = false;
      wakeRef.current = () => {};
      observer.disconnect();
    };
  }, [canvas, maxDpr]);
  return { failed, wake: useCallback(() => wakeRef.current(), []) };
}

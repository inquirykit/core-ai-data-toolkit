import { describe, expect, it } from "vitest";
import { MOST_SPLIT, tiles, type Rect } from "./layout";

const inside = (r: Rect, w: number, h: number) => r.x >= -0.01 && r.y >= -0.01 && r.x + r.w <= w + 0.01 && r.y + r.h <= h + 0.01;
const apart = (a: Rect, b: Rect) => a.x + a.w <= b.x + 0.01 || b.x + b.w <= a.x + 0.01 || a.y + a.h <= b.y + 0.01 || b.y + b.h <= a.y + 0.01;

describe("tiles", () => {
  it("gives one file the most of the frame its shape allows, in the middle", () => {
    const [r] = tiles([0.75], 1400, 700).rects;
    expect(r.h).toBeCloseTo(700);
    expect(r.w).toBeCloseTo(525);
    expect(r.x).toBeCloseTo((1400 - 525) / 2);
  });

  it("sets two tall pictures side by side in a wide frame, the same height", () => {
    const [a, b] = tiles([0.7, 0.7], 1400, 700).rects;
    expect(a.y).toBeCloseTo(b.y);
    expect(a.h).toBeCloseTo(b.h);
    expect(b.x).toBeGreaterThan(a.x + a.w);
  });

  it("keeps every tile in the frame, apart, in the files' order, each near its own shape", () => {
    const aspects = [0.65, 1.78, 1.5, 0.8, 2, 1.33];
    const { rects } = tiles(aspects, 1500, 720);
    expect(rects).toHaveLength(aspects.length);
    rects.forEach((r, i) => {
      expect(inside(r, 1500, 720)).toBe(true);
      // The gaps take a little from each tile's shape.
      expect(Math.abs(Math.log(r.w / r.h / aspects[i]))).toBeLessThan(0.2);
      rects.slice(i + 1).forEach((o) => expect(apart(r, o)).toBe(true));
    });
    // Most of the frame is used.
    expect(rects.reduce((s, r) => s + r.w * r.h, 0) / (1500 * 720)).toBeGreaterThan(0.6);
  });

  it("lays more files in rows as wide as the frame, which scroll", () => {
    const aspects = Array.from({ length: MOST_SPLIT + 5 }, (_, i) => [1.5, 0.75, 1][i % 3]);
    const { rects, height } = tiles(aspects, 1200, 600);
    const first = rects.filter((r) => r.y === 0);
    const right = first[first.length - 1];
    expect(right.x + right.w).toBeCloseTo(1200);
    expect(height).toBeGreaterThan(600);
    rects.forEach((r, i) => rects.slice(i + 1).forEach((o) => expect(apart(r, o)).toBe(true)));
  });
});

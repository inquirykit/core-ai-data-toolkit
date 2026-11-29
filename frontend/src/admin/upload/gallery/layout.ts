// Where each file's tile goes in the gallery. A few files fill the window as a collage does: the window is split, and
// split again, side by side or one above the other, each tile at its own shape, in the order the files came. Of every
// way of splitting, the one whose whole is the window's shape (so the tiles are largest) and whose smallest tile is
// not lost is taken. More files than are worth trying that way are laid in rows of one height, which scroll.
// Plain numbers in pixels of the gallery's frame, so a test can check them.

export interface Rect {
  x: number;
  y: number;
  w: number;
  h: number;
}

/** A way of splitting: a tile (its index), or two parts side by side (``side``) or one above the other. */
type Split = { tile: number; aspect: number } | { side: boolean; a: Split; b: Split; aspect: number };

/** How many tiles are laid out by trying every way of splitting (8,448 ways for 7). */
export const MOST_SPLIT = 7;
/** The height a row of tiles is made about, past that many. */
const ROW_H = 280;

/** Every way the tiles ``from`` to ``to`` (not included) can be split, keeping their order. */
function splits(aspects: number[], from: number, to: number, memo: Map<string, Split[]>): Split[] {
  if (to - from === 1) return [{ tile: from, aspect: aspects[from] }];
  const key = `${from}:${to}`;
  const known = memo.get(key);
  if (known) return known;
  const out: Split[] = [];
  for (let k = from + 1; k < to; k++) {
    for (const a of splits(aspects, from, k, memo)) {
      for (const b of splits(aspects, k, to, memo)) {
        out.push({ side: true, a, b, aspect: a.aspect + b.aspect });
        out.push({ side: false, a, b, aspect: 1 / (1 / a.aspect + 1 / b.aspect) });
      }
    }
  }
  memo.set(key, out);
  return out;
}

/** The tiles of a split in a rectangle, with ``gap`` between them. */
function place(s: Split, r: Rect, gap: number, out: Rect[]) {
  if ("tile" in s) {
    out[s.tile] = r;
    return;
  }
  if (s.side) {
    const w = (r.w - gap) * (s.a.aspect / s.aspect);
    place(s.a, { x: r.x, y: r.y, w, h: r.h }, gap, out);
    place(s.b, { x: r.x + w + gap, y: r.y, w: r.w - gap - w, h: r.h }, gap, out);
  } else {
    const h = (r.h - gap) * (s.aspect / s.a.aspect);
    place(s.a, { x: r.x, y: r.y, w: r.w, h }, gap, out);
    place(s.b, { x: r.x, y: r.y + h + gap, w: r.w, h: r.h - gap - h }, gap, out);
  }
}

/** A split as large as the frame lets it be at its shape, in the frame's middle. */
function fitted(s: Split, aspects: number[], w: number, h: number, gap: number): Rect[] {
  const wide = s.aspect >= w / h;
  const [fw, fh] = wide ? [w, w / s.aspect] : [h * s.aspect, h];
  const out: Rect[] = new Array(aspects.length);
  place(s, { x: (w - fw) / 2, y: (h - fh) / 2, w: fw, h: fh }, gap, out);
  return out;
}

/** Rows of about ROW_H, each as wide as the frame; the last as high as the others, from the left. */
function rows(aspects: number[], w: number, gap: number): Rect[] {
  const out: Rect[] = [];
  let y = 0;
  for (let i = 0; i < aspects.length; ) {
    let j = i;
    let sum = 0;
    while (j < aspects.length && (j === i || sum * ROW_H + (j - i) * gap < w)) sum += aspects[j++];
    const full = sum * ROW_H + (j - i - 1) * gap >= w;
    const h = full ? (w - (j - i - 1) * gap) / sum : ROW_H;
    let x = 0;
    for (let k = i; k < j; k++) {
      out[k] = { x, y, w: aspects[k] * h, h };
      x += aspects[k] * h + gap;
    }
    y += h + gap;
    i = j;
  }
  return out;
}

/**
 * Each tile's place in a frame ``w`` by ``h``, the tiles of the shapes ``aspects`` (width over height), and how high
 * they reach (past ``h`` only for rows, which scroll).
 */
export function tiles(aspects: number[], w: number, h: number, gap = 16): { rects: Rect[]; height: number } {
  if (!aspects.length || w <= 0 || h <= 0) return { rects: [], height: 0 };
  if (aspects.length > MOST_SPLIT) {
    const rects = rows(aspects, w, gap);
    const last = rects[rects.length - 1];
    return { rects, height: last.y + last.h };
  }
  let best: { rects: Rect[]; score: number } | null = null;
  for (const s of splits(aspects, 0, aspects.length, new Map())) {
    const rects = fitted(s, aspects, w, h, gap);
    const areas = rects.map((r) => r.w * r.h);
    const total = areas.reduce((a, b) => a + b, 0);
    // The most of the frame, but no tile far smaller than the others.
    const score = total * Math.sqrt(Math.min(...areas) / (total / areas.length));
    if (!best || score > best.score) best = { rects, score };
  }
  return { rects: best!.rects, height: h };
}

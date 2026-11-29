// Where everything is on the upload board: a box per place, in rows about as wide as the window is for its height (or
// where the admin let one go), and the New bucket button last; in a box, its files in a group per kind, small groups
// side by side; in a group, its cards in rows. How large a card is depends on how many files there are (``tierOf``):
// a few are large, each at its file's own shape and showing the file itself; more are smaller; many are one line each.
// Plain numbers in the board's space, so the board and a test share them.
import type { Dropped, GroupKey } from "../read/sniff";
import type { Place } from "../route/rules";
import { aspectOf } from "./tile";

export const boxId = (place: string) => `p:${place}`;
export const groupId = (place: string, kind: GroupKey) => `g:${place}|${kind}`;
export const cardId = (file: string) => `f:${file}`;

/** How the files are drawn, by how many there are: large with the file itself, smaller, or one line each. */
export type Tier = "large" | "medium" | "small";
export const tierOf = (files: number): Tier => (files <= 6 ? "large" : files <= 24 ? "medium" : "small");

/** A card's height, and its least and most width (its file's shape decides between them); a video's is wider, and
 * taller, for its controls. */
const TIERS: Record<Tier, { h: number; minW: number; maxW: number; videoH: number; videoMinW: number }> = {
  large: { h: 210, minW: 140, maxW: 420, videoH: 240, videoMinW: 320 },
  medium: { h: 118, minW: 84, maxW: 236, videoH: 150, videoMinW: 220 },
  small: { h: 44, minW: 200, maxW: 200, videoH: 44, videoMinW: 200 },
};

/** A file's card size in a tier: a picture's at its shape, a one-line card always the same. */
export function cardSize(tier: Tier, d: Dropped): { w: number; h: number } {
  const t = TIERS[tier];
  const video = d.group === "video";
  const h = video ? t.videoH : t.h;
  return { w: Math.round(Math.min(Math.max(t.maxW, video ? t.videoMinW : 0), Math.max(video ? t.videoMinW : t.minW, aspectOf(d) * h))), h };
}

const GAP = 6;
const PAD = 10;
/** A box's head: its name, what it is and how many files it holds. */
export const HEAD = 52;
export const G_HEAD = 26;
const G_PAD = 6;
const G_GAP = 8;
const BOX_GAP = 22;
const EMPTY_W = 222;
const EMPTY_H = 128;
/** The New bucket button, which opens the dialog that makes one: a small place to click, or to drop files on. */
export const NEW_W = 200;
export const NEW_H = 48;
/** One-line cards side by side in a box, at most. */
const MOST_COLS = 3;
/** The widest a box of large or smaller cards grows before its cards wrap. */
const MOST_W: Record<Tier, number> = { large: 1000, medium: 780, small: Infinity };

export interface XY {
  x: number;
  y: number;
}
export interface Box extends XY {
  w: number;
  h: number;
}

/**
 * Where everything is: boxes on the board, in rows about as wide as the window is for its height (or where the admin
 * put them); a group's place inside its box; a card's inside its group, with its size.
 */
export interface Layout {
  box: Map<string, Box>;
  /** The New bucket button's. */
  maker: Box;
  group: Map<string, Box>;
  card: Map<string, Box>;
}

/** The shape a box of large or smaller cards is made nearest to: wider than high, as the window is. */
const BOX_SHAPE = 2.4;

/**
 * How wide a box's cards may run before they wrap: for one-line cards, as many columns as about the square root of
 * their count; for larger ones, of the widths the cards could wrap at, the one that makes the box nearest BOX_SHAPE.
 */
function cardsWide(tier: Tier, sizes: { w: number; h: number }[]): number {
  if (tier === "small") {
    const cols = Math.min(MOST_COLS, Math.max(1, Math.ceil(Math.sqrt(sizes.length))));
    return cols * (TIERS.small.minW + GAP) - GAP;
  }
  const widest = Math.max(...sizes.map((c) => c.w));
  let best = widest;
  let nearest = Infinity;
  let run = 0;
  for (const c of sizes) {
    run += (run ? GAP : 0) + c.w;
    const wide = Math.max(widest, Math.min(MOST_W[tier], run));
    let x = 0;
    let rows = 1;
    for (const k of sizes) {
      if (x > 0 && x + k.w > wide) {
        rows++;
        x = 0;
      }
      x += k.w + GAP;
    }
    const off = Math.abs(Math.log(wide / (rows * (Math.max(...sizes.map((k) => k.h)) + GAP)) / BOX_SHAPE));
    if (off < nearest) [best, nearest] = [wide, off];
    if (run >= MOST_W[tier]) break;
  }
  return best;
}

export function layout(places: Place[], groupsOf: Map<string, { kind: GroupKey; items: Dropped[] }[]>, put: ReadonlyMap<string, XY>, aspect: number, tier: Tier): Layout {
  const out: Layout = { box: new Map(), maker: { x: 0, y: 0, w: NEW_W, h: NEW_H }, group: new Map(), card: new Map() };
  const sized: { p: Place | null; w: number; h: number }[] = places.map((p) => {
    const groups = groupsOf.get(p.id) ?? [];
    const sizes = new Map(groups.flatMap((g) => g.items.map((d) => [d.id, cardSize(tier, d)] as const)));
    if (!sizes.size) return { p, w: EMPTY_W, h: EMPTY_H };
    // The cards run as wide as the box's share of them allows; groups narrower than that sit side by side, with room
    // for each one's edges. The box is as wide as what it holds.
    const rowW = cardsWide(tier, [...sizes.values()]);
    const inner = rowW + groups.length * 2 * G_PAD + (groups.length - 1) * G_GAP;
    let right = 0;
    let x = 0;
    let y = HEAD;
    let rowH = 0;
    for (const g of groups) {
      // The group's cards in rows, each row wrapping at the box's width.
      let cx = 0;
      let cy = G_HEAD;
      let lineH = 0;
      let widest = 0;
      for (const d of g.items) {
        const c = sizes.get(d.id)!;
        if (cx > 0 && cx + c.w > rowW) {
          cx = 0;
          cy += lineH + GAP;
          lineH = 0;
        }
        out.card.set(cardId(d.id), { x: G_PAD + cx, y: cy, w: c.w, h: c.h });
        cx += c.w + GAP;
        widest = Math.max(widest, cx - GAP);
        lineH = Math.max(lineH, c.h);
      }
      const w = widest + 2 * G_PAD;
      const h = cy + lineH + G_PAD;
      if (x > 0 && x + w > inner) {
        x = 0;
        y += rowH + G_GAP;
        rowH = 0;
      }
      out.group.set(groupId(p.id, g.kind), { x: PAD + x, y, w, h });
      right = Math.max(right, x + w);
      x += w + G_GAP;
      rowH = Math.max(rowH, h);
    }
    return { p, w: Math.max(EMPTY_W, right + 2 * PAD), h: y + rowH + PAD };
  });
  sized.push({ p: null, w: NEW_W, h: NEW_H });
  const area = sized.reduce((s, b) => s + (b.w + BOX_GAP) * (b.h + BOX_GAP), 0);
  const rowW = Math.max(...sized.map((b) => b.w), Math.sqrt(area * aspect));
  let x = 0;
  let y = 0;
  let rowH = 0;
  for (const b of sized) {
    if (x > 0 && x + b.w > rowW) {
      x = 0;
      y += rowH + BOX_GAP;
      rowH = 0;
    }
    const at = (b.p && put.get(b.p.id)) || { x, y };
    if (b.p) out.box.set(b.p.id, { x: at.x, y: at.y, w: b.w, h: b.h });
    else out.maker = { x: at.x, y: at.y, w: b.w, h: b.h };
    x += b.w + BOX_GAP;
    rowH = Math.max(rowH, b.h);
  }
  return out;
}

// Where everything is on the upload board: a box per place, in rows about as wide as the window is for its height (or
// where the admin let one go), and the New bucket button last; in a box, its files in a group per kind, small groups
// side by side; in a group, its cards. Plain numbers in the board's space, so the board, the light and a test share them.
import type { Dropped, GroupKey } from "../read/sniff";
import type { Place } from "../route/rules";

export const boxId = (place: string) => `p:${place}`;
export const groupId = (place: string, kind: GroupKey) => `g:${place}|${kind}`;
export const cardId = (file: string) => `f:${file}`;

export const CARD_W = 200;
export const CARD_H = 44;
const GAP = 6;
const PAD = 14;
export const HEAD = 84;
export const G_HEAD = 28;
const G_PAD = 8;
const G_GAP = 10;
const BOX_GAP = 34;
const EMPTY_H = 168;
/** The New bucket button, which opens the dialog that makes one: a small place to click, or to drop files on. */
export const NEW_W = 220;
export const NEW_H = 60;
const MAX_COLS = 3;
const GROUP_W = (cols: number) => cols * CARD_W + (cols - 1) * GAP + 2 * G_PAD;
const EMPTY_W = GROUP_W(1) + 2 * PAD;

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
 * put them); a group's place inside its box; a card's inside its group.
 */
export interface Layout {
  box: Map<string, Box>;
  /** The New bucket button's. */
  maker: Box;
  group: Map<string, Box>;
  card: Map<string, XY>;
}

export function layout(places: Place[], groupsOf: Map<string, { kind: GroupKey; items: Dropped[] }[]>, put: ReadonlyMap<string, XY>, aspect: number): Layout {
  const out: Layout = { box: new Map(), maker: { x: 0, y: 0, w: NEW_W, h: NEW_H }, group: new Map(), card: new Map() };
  const sized: { p: Place | null; w: number; h: number }[] = places.map((p) => {
    const groups = groupsOf.get(p.id) ?? [];
    const n = groups.reduce((s, g) => s + g.items.length, 0);
    // Room for ``cols`` cards side by side, each in a group of its own; a bigger group takes several of those slots.
    // Small groups sit side by side in rows, so a box of many kinds is not a tall tower.
    const cols = Math.min(MAX_COLS, Math.max(1, Math.ceil(Math.sqrt(n))));
    const inner = cols * (GROUP_W(1) + G_GAP) - G_GAP;
    let x = 0;
    let y = HEAD;
    let rowH = 0;
    for (const g of groups) {
      const k = Math.min(cols, g.items.length);
      const rows = Math.ceil(g.items.length / k);
      const w = GROUP_W(k);
      const h = G_HEAD + rows * CARD_H + (rows - 1) * GAP + G_PAD;
      if (x > 0 && x + w > inner) {
        x = 0;
        y += rowH + G_GAP;
        rowH = 0;
      }
      out.group.set(groupId(p.id, g.kind), { x: PAD + x, y, w, h });
      g.items.forEach((d, i) => out.card.set(cardId(d.id), { x: G_PAD + (i % k) * (CARD_W + GAP), y: G_HEAD + Math.floor(i / k) * (CARD_H + GAP) }));
      x += w + G_GAP;
      rowH = Math.max(rowH, h);
    }
    if (!n) return { p, w: EMPTY_W, h: EMPTY_H };
    return { p, w: inner + 2 * PAD, h: y + rowH + PAD };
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

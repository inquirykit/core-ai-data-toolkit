// Where new cards go: files dropped, in rows around the point, a card made by a step to the right of those it was made
// from; each in the first free spot near there. A card's height is its kind's, known before its file is read, so a card
// never grows over the one under it.
import type { Dropped, GroupKey } from "../read/sniff";
import type { At, Session } from "../session";

export const CARD = 264;
export const TEXT_HEIGHT = 236;
const NOTE_HEIGHT = 130;
/** A file's card but its picture: its tabs, its name and its target. */
const AROUND = 124;
const GAP = 40;

/** How high what is shown of a file is on its card, by its kind. */
export const FACE: Record<GroupKey, number> = { image: 168, video: 142, audio: 92, document: 142, data: 112, text: 112, archive: 112, model: 112, other: 112 };

interface Box extends At {
  w: number;
  h: number;
}

/** Every card's place and size. */
export function boxes(s: Session): Map<string, Box> {
  const out = new Map<string, Box>();
  for (const d of s.files) out.set(d.id, { ...s.at.get(d.id)!, w: CARD, h: FACE[d.group] + AROUND });
  for (const t of s.texts) out.set(t.id, { ...s.at.get(t.id)!, w: CARD, h: t.kind === "note" ? NOTE_HEIGHT : TEXT_HEIGHT });
  return out;
}

const meets = (a: Box, b: Box) => a.x < b.x + b.w + GAP / 2 && b.x < a.x + a.w + GAP / 2 && a.y < b.y + b.h + GAP / 2 && b.y < a.y + a.h + GAP / 2;

/** The first spot free at ``x`` from ``y`` down. */
function below(box: Box, taken: Box[]): Box {
  const free = { ...box };
  for (;;) {
    const hit = taken.find((t) => meets(free, t));
    if (!hit) return free;
    free.y = hit.y + hit.h + GAP;
  }
}

/** The free spot nearest to ``box``, there or further right: in its own column, or in one just past a card there. */
function nearest(box: Box, taken: Box[]): Box {
  const columns = new Set([box.x, ...taken.map((t) => t.x + t.w + GAP * 2).filter((x) => x > box.x)]);
  const free = [...columns].map((x) => below({ ...box, x }, taken));
  const far = (b: Box) => Math.hypot(b.x - box.x, b.y - box.y);
  return free.reduce((best, b) => (far(b) < far(best) ? b : best));
}

/** Places for new files in rows about as wide as they are high, the middle of them at ``around``. */
export function spread(files: Dropped[], s: Session, around: At): At[] {
  const taken = [...boxes(s).values()];
  const columns = Math.max(1, Math.min(8, Math.ceil(Math.sqrt(files.length))));
  const left = around.x - (columns * (CARD + GAP) - GAP) / 2;
  const top = files.length === 1 ? around.y - (FACE[files[0].group] + AROUND) / 2 : around.y - 120;
  return files.map((d, i) => {
    const spot = below({ x: left + (i % columns) * (CARD + GAP), y: top, w: CARD, h: FACE[d.group] + AROUND }, taken);
    taken.push(spot);
    return { x: spot.x, y: spot.y };
  });
}

/** A place for a card made from ``sources``: to their right, as high as they are, or as near to that as is free. */
export function beside(sources: string[], s: Session): At {
  const all = boxes(s);
  const from = sources.map((id) => all.get(id)).filter((b) => b !== undefined);
  const x = Math.max(...from.map((b) => b.x + b.w)) + GAP * 2;
  const y = from.reduce((sum, b) => sum + b.y, 0) / from.length;
  const spot = nearest({ x, y, w: CARD, h: TEXT_HEIGHT }, [...all.values()]);
  return { x: spot.x, y: spot.y };
}

/** A free place by ``at``, for one card. */
export function near(at: At, s: Session): At {
  const spot = nearest({ ...at, w: CARD, h: TEXT_HEIGHT }, [...boxes(s).values()]);
  return { x: spot.x, y: spot.y };
}

/** A free place under a card, for one like it. */
export function under(id: string, s: Session): At {
  const b = boxes(s).get(id)!;
  return near({ x: b.x, y: b.y + b.h + GAP }, s);
}

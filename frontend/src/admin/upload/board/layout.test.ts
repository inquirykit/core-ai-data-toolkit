import { describe, expect, it } from "vitest";
import type { Dropped, GroupKey } from "../read/sniff";
import type { Place } from "../route/rules";
import { boxId, cardId, cardSize, G_HEAD, groupId, HEAD, layout, NEW_H, NEW_W, tierOf, type Box } from "./layout";

const place = (name: string): Place => ({ id: `bucket:w/${name}`, kind: "bucket", workspace: "w", name });
const files = (kind: GroupKey, n: number, media?: Dropped["media"]) => Array.from({ length: n }, (_, i) => ({ id: `${kind}${i}`, group: kind, media, facts: [] }) as unknown as Dropped);
const apart = (a: Box, b: Box) => a.x + a.w <= b.x || b.x + b.w <= a.x || a.y + a.h <= b.y || b.y + b.h <= a.y;

describe("layout", () => {
  const photos = place("photos");
  const inbox = place("inbox");
  const empty = place("empty");
  const groups = new Map([
    [photos.id, [{ kind: "image" as GroupKey, items: files("image", 4) }]],
    [inbox.id, [{ kind: "text" as GroupKey, items: files("text", 1) }, { kind: "data" as GroupKey, items: files("data", 1) }]],
  ]);

  it("makes cards large for a few files, smaller for more, and a line each for many", () => {
    expect([tierOf(1), tierOf(6), tierOf(7), tierOf(24), tierOf(25)]).toEqual(["large", "large", "medium", "medium", "small"]);
    const tall = files("image", 1, { width: 780, height: 1225 })[0];
    const wide = files("image", 1, { width: 3000, height: 1000 })[0];
    expect(cardSize("large", tall).w).toBeLessThan(cardSize("large", wide).w);
    expect(cardSize("large", tall).h).toBe(cardSize("large", wide).h);
    expect(cardSize("small", tall)).toEqual(cardSize("small", wide));
    expect(cardSize("medium", tall).h).toBeLessThan(cardSize("large", tall).h);
    // A video's card is wider and taller, for its controls, even a tall video's.
    const clip = files("video", 1, { width: 1080, height: 1920 })[0];
    expect(cardSize("large", clip).w).toBeGreaterThanOrEqual(320);
    expect(cardSize("large", clip).h).toBeGreaterThan(cardSize("large", tall).h);
  });

  it("puts a box's cards in a group under its head, in rows, apart", () => {
    for (const tier of ["large", "medium", "small"] as const) {
      const at = layout([photos, inbox, empty], groups, new Map(), 1.6, tier);
      const g = at.group.get(groupId(photos.id, "image"))!;
      expect(g.y).toBe(HEAD);
      const cards = [0, 1, 2, 3].map((i) => at.card.get(cardId(`image${i}`))!);
      expect(cards[0]).toMatchObject({ y: G_HEAD });
      cards.forEach((c, i) => {
        expect(c.x + c.w).toBeLessThanOrEqual(g.w);
        cards.slice(i + 1).forEach((o) => expect(apart(c, o)).toBe(true));
      });
      // Four one-line cards are two columns of two.
      if (tier === "small") expect(cards[2].y).toBeGreaterThan(cards[0].y);
    }
  });

  it("sets small groups side by side, gives an empty box room to drop into, and New bucket after the boxes", () => {
    const at = layout([photos, inbox, empty], groups, new Map(), 1.6, "large");
    const [text, data] = [at.group.get(groupId(inbox.id, "text"))!, at.group.get(groupId(inbox.id, "data"))!];
    expect(data.y).toBe(text.y);
    expect(data.x).toBeGreaterThan(text.x + text.w);
    expect(at.box.get(empty.id)!.h).toBeGreaterThan(HEAD);
    expect(at.maker).toMatchObject({ w: NEW_W, h: NEW_H });
    const boxes = [photos, inbox, empty].map((p) => at.box.get(p.id)!);
    boxes.forEach((b, i) => [...boxes.slice(i + 1), at.maker].forEach((o) => expect(apart(b, o)).toBe(true)));
  });

  it("keeps a box where the admin let it go", () => {
    const at = layout([photos, inbox, empty], groups, new Map(), 1.6, "small");
    expect(at.box.get(photos.id)).toMatchObject({ x: 0, y: 0 });
    const moved = layout([photos, inbox, empty], groups, new Map([[empty.id, { x: -500, y: 900 }]]), 1.6, "small");
    expect(moved.box.get(empty.id)).toMatchObject({ x: -500, y: 900 });
    expect(moved.box.get(photos.id)).toEqual(at.box.get(photos.id));
    expect(boxId(photos.id)).toBe("p:bucket:w/photos");
  });
});

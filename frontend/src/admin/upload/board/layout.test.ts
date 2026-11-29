import { describe, expect, it } from "vitest";
import type { Dropped, GroupKey } from "../read/sniff";
import type { Place } from "../route/rules";
import { boxId, CARD_H, CARD_W, cardId, G_HEAD, groupId, HEAD, layout, NEW_H, NEW_W } from "./layout";

const place = (name: string): Place => ({ id: `bucket:w/${name}`, kind: "bucket", workspace: "w", name });
const files = (kind: GroupKey, n: number) => Array.from({ length: n }, (_, i) => ({ id: `${kind}${i}`, group: kind }) as Dropped);

describe("layout", () => {
  const photos = place("photos");
  const inbox = place("inbox");
  const empty = place("empty");
  const groups = new Map([
    [photos.id, [{ kind: "image" as GroupKey, items: files("image", 4) }]],
    [inbox.id, [{ kind: "text" as GroupKey, items: files("text", 1) }, { kind: "data" as GroupKey, items: files("data", 1) }]],
  ]);
  const at = layout([photos, inbox, empty], groups, new Map(), 1.6);

  it("puts a box's cards in a group, rows of up to as many as the box is wide, under its head", () => {
    const g = at.group.get(groupId(photos.id, "image"))!;
    expect(g.y).toBe(HEAD);
    // Four files: two columns of two.
    expect(at.card.get(cardId("image0"))).toEqual({ x: 8, y: G_HEAD });
    expect(at.card.get(cardId("image1"))!.x).toBe(8 + CARD_W + 6);
    expect(at.card.get(cardId("image2"))!.y).toBe(G_HEAD + CARD_H + 6);
    expect(g.h).toBe(G_HEAD + 2 * CARD_H + 6 + 8);
  });

  it("sets small groups side by side, and gives an empty box room to drop into", () => {
    const [text, data] = [at.group.get(groupId(inbox.id, "text"))!, at.group.get(groupId(inbox.id, "data"))!];
    expect(data.y).toBe(text.y);
    expect(data.x).toBeGreaterThan(text.x + text.w);
    expect(at.box.get(empty.id)).toMatchObject({ w: CARD_W + 16 + 28, h: 168 });
    // A new bucket made empty is a box to drop into like the others; New bucket, a small button, comes after them all.
    const fresh: Place = { id: "new-bucket:w/scans", kind: "new-bucket", workspace: "w", name: "scans" };
    const made = layout([photos, fresh], groups, new Map(), 1.6);
    expect(made.box.get(fresh.id)).toMatchObject({ w: CARD_W + 16 + 28, h: 168 });
    const last = made.box.get(fresh.id)!;
    expect(made.maker).toMatchObject({ w: NEW_W, h: NEW_H });
    expect(made.maker.y > last.y || made.maker.x >= last.x + last.w).toBe(true);
  });

  it("lays boxes out in rows, but keeps one where the admin let it go", () => {
    const boxes = [photos, inbox, empty].map((p) => at.box.get(p.id)!);
    expect(boxes[0]).toMatchObject({ x: 0, y: 0 });
    expect(boxes.every((b, i) => i === 0 || b.x > 0 || b.y > 0)).toBe(true);
    const moved = layout([photos, inbox, empty], groups, new Map([[empty.id, { x: -500, y: 900 }]]), 1.6);
    expect(moved.box.get(empty.id)).toMatchObject({ x: -500, y: 900 });
    expect(moved.box.get(photos.id)).toEqual(at.box.get(photos.id));
    expect(boxId(photos.id)).toBe("p:bucket:w/photos");
  });
});

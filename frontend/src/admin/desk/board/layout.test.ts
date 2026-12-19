import { describe, expect, it } from "vitest";
import type { Dropped } from "../read/sniff";
import { EMPTY, session, type At, type Session } from "../session";
import { beside, boxes, CARD, near, spread } from "./layout";

const file = (id: string): Dropped => ({ id, file: new File(["x"], id), name: id, ext: "", size: 1, group: "image", kind: "PNG image", told: "signature", facts: [], ready: true });
const put = (s: Session, files: Dropped[], at: At[]) => session(s, { type: "add", files, at });

/** No card lies on another. */
function apart(s: Session) {
  const all = [...boxes(s).values()];
  return all.every((a, i) => all.slice(i + 1).every((b) => a.x >= b.x + b.w || b.x >= a.x + a.w || a.y >= b.y + b.h || b.y >= a.y + a.h));
}

describe("places for new cards", () => {
  it("spreads a drop in rows, over no card there", () => {
    const some = Array.from({ length: 10 }, (_, i) => file(`a${i}`));
    let s = put(EMPTY, some, spread(some, EMPTY, { x: 0, y: 0 }));
    const more = [file("b1"), file("b2")];
    s = put(s, more, spread(more, s, { x: 0, y: 0 }));
    expect(apart(s)).toBe(true);
    expect(new Set(some.map((d) => s.at.get(d.id)!.x)).size).toBe(4);
  });

  it("puts what is made from cards to their right, each in a place of its own", () => {
    const a = file("a");
    let s = put(EMPTY, [a], [{ x: 0, y: 0 }]);
    for (const id of ["t1", "t2", "t3"]) s = session(s, { type: "write", card: { id, kind: "text", name: id, text: "" }, at: beside(["a"], s) });
    expect(s.at.get("t1")!.x).toBeGreaterThan(CARD);
    expect(apart(s)).toBe(true);
    expect(near({ x: 0, y: 0 }, s)).not.toEqual({ x: 0, y: 0 });
  });
});

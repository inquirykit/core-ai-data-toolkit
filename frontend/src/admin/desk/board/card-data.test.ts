import { describe, expect, it } from "vitest";
import type { Dropped } from "../read/sniff";
import { EMPTY, session, type Action } from "../session";
import { cardsOver } from "./card-data";

const file = (id: string): Dropped => ({ id, file: new File(["x"], id), name: id, ext: "", size: 1, group: "image", kind: "PNG image", told: "signature", facts: [], ready: true });
const place = () => ({ id: "bucket:w/x", kind: "bucket" as const, workspace: "w", name: "x" });
/** A desk, its plan made anew each time, as the page does. */
const desk = (...actions: Action[]) => ({
  session: actions.reduce(session, EMPTY),
  plan: { places: [place()], routes: new Map([["a", { place: "bucket:w/x", why: "fits" }]]) },
  shrunk: new Map(),
  sending: false,
});
const ADD: Action = { type: "add", files: [file("a"), file("b")], at: [{ x: 0, y: 0 }, { x: 300, y: 0 }] };

describe("what the board draws", () => {
  it("is the same map while no card changed, so the board does not draw itself again for ever", () => {
    const empty = cardsOver(new Map(), desk());
    expect(cardsOver(empty, desk())).toBe(empty);
    const now = desk(ADD);
    const cards = cardsOver(empty, now);
    expect(cardsOver(cards, { ...now, ...desk(), session: now.session })).toBe(cards);
  });

  it("is another for the card that changed alone", () => {
    const now = desk(ADD);
    const cards = cardsOver(new Map(), now);
    const next = cardsOver(cards, { ...now, session: session(now.session, { type: "rename", names: [["a", "sun"]] }) });
    expect(next).not.toBe(cards);
    expect([next.get("a") === cards.get("a"), next.get("b") === cards.get("b")]).toEqual([false, true]);
  });
});

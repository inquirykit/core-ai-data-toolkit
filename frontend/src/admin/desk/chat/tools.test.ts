import { describe, expect, it, vi } from "vitest";
import type { Acts } from "../context";
import type { Dropped } from "../read/sniff";
import type { Known } from "../route/rules";
import { EMPTY, session } from "../session";
import { deskInWords, proposals, type Board } from "./tools";

const scan: Dropped = { id: "x1", file: new File(["1"], "scan.png"), name: "scan.png", ext: "png", size: 2048, group: "image", kind: "PNG image", told: "signature", facts: [], ready: true };
const s = [
  { type: "add" as const, files: [scan], at: [{ x: 0, y: 0 }] },
  { type: "write" as const, card: { id: "x2", kind: "text" as const, name: "notes.txt", text: "Call Ann" }, at: { x: 0, y: 0 } },
].reduce(session, { ...EMPTY, title: "Spring" });
const known = { here: {}, workspaces: [{ name: "crm", managed: null, tables: [{ name: "photos", bucket: true, kept: false }] }], fields: new Map(), files: new Map(), made: [] } as unknown as Known;
const board: Board = { session: s, plan: { places: [], routes: new Map() }, known, selected: new Set(["x1"]) };
const call = (name: string, args: unknown) => ({ function: { name, arguments: typeof args === "string" ? args : JSON.stringify(args) } });

describe("the desk told to the chat's model", () => {
  it("numbers the cards, says which are selected, and gives the words of the selected texts, else of all", () => {
    const told = deskInWords(board);
    expect(told).toContain("#1 scan.png (PNG image, 2.0 KB) [selected]");
    expect(told).toContain("Buckets and tables: crm/photos");
    expect(told).not.toContain("Call Ann");
    expect(deskInWords({ ...board, selected: new Set() })).toContain("#2 notes.txt:\nCall Ann");
  });
});

describe("what it proposes", () => {
  it("does nothing until accepted", () => {
    const acts = { make: vi.fn(), dispatch: vi.fn() } as unknown as Acts;
    const [step, target] = proposals([call("run_step", { step: "read", cards: [1] }), call("set_target", { cards: [1], target: "crm/photos" })], board);
    expect([step.says, target.says]).toEqual(["Read the text in it: scan.png", "Send scan.png to crm / photos"]);
    expect(acts.make).not.toHaveBeenCalled();
    step.accept!(acts);
    target.accept!(acts);
    expect(acts.make).toHaveBeenCalledWith(expect.objectContaining({ action: "read" }), ["x1"], { prompt: undefined, each: false });
    expect(acts.dispatch).toHaveBeenCalledWith({ type: "choose", ids: ["x1"], place: "bucket:crm/photos" });
  });

  it("makes a card from each of several when asked to", () => {
    const acts = { make: vi.fn() } as unknown as Acts;
    const [p] = proposals([call("run_step", { step: "summarize", cards: [1, 2], each: true })], board);
    expect(p.says).toBe("Summarize, each on its own: scan.png, notes.txt");
    p.accept!(acts);
    expect(acts.make).toHaveBeenCalledWith(expect.anything(), ["x1", "x2"], { prompt: undefined, each: true });
  });

  it("refuses what cannot be done, saying why", () => {
    const refused = proposals(
      [call("run_step", { step: "transcribe", cards: [1] }), call("rename_card", { card: 9, name: "x" }), call("set_target", { cards: [1], target: "crm/nothing" }), call("write_text", "{not json"), call("launch", { cards: [1] })],
      board,
    );
    expect(refused.every((p) => p.refused && !p.accept)).toBe(true);
    expect(refused[1].refused).toBe("There is no card #9");
  });

  it("keeps a renamed file's extension", () => {
    const acts = { dispatch: vi.fn() } as unknown as Acts;
    proposals([call("rename_card", { card: 1, name: "invoice may.pdf" })], board)[0].accept!(acts);
    expect(acts.dispatch).toHaveBeenCalledWith({ type: "rename", names: [["x1", "invoice may.png"]] });
  });
});

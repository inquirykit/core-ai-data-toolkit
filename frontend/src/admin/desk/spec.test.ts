import { describe, expect, it } from "vitest";
import type { Dropped } from "./read/sniff";
import { placeless, sendable, senders } from "./send/senders";
import { asFile, EMPTY, session, type Action } from "./session";
import { PRESETS } from "./shrink/targets";
import { fromSpec, toSpec, type DeskInfo } from "./spec";

const scan: Dropped = { id: "a", file: new File(["12345"], "scan.png", { type: "image/png" }), name: "may.png", ext: "png", size: 5, group: "image", kind: "PNG image", told: "signature", facts: [], ready: true, sha256: "0".repeat(64), fields: { label: "cat" } };
const NONE = { places: [], routes: new Map() };
const CHAT = { conversation: null, model: "" };

const ACTIONS: Action[] = [
  { type: "title", title: "Spring" },
  { type: "add", files: [scan, { ...scan, id: "b", fields: undefined }], at: [{ x: 10.4, y: 20 }, { x: 300, y: 20 }] },
  { type: "version", id: "a", setting: PRESETS.image.smaller },
  { type: "write", card: { id: "t", kind: "text", name: "words.txt", text: "Hello" }, at: { x: 400, y: 0 }, making: { step: { action: "read", model: "m", prompt: "p" }, sources: ["a"], stale: false } },
  { type: "write", card: { id: "n", kind: "note", name: "Note", text: "look" }, at: { x: 0, y: 500 } },
  { type: "keep", id: "a", keep: true },
  { type: "choose", ids: ["a"], place: "bucket:crm/photos" },
  { type: "sent", id: "a", sent: { state: "done", note: "Sent this version", at: { workspace: "crm", name: "photos", file_id: "f1" } } },
];

describe("a desk kept and opened again", () => {
  it("comes back as it was, but for its files' bytes", () => {
    const spec = toSpec(ACTIONS.reduce(session, EMPTY), NONE, CHAT);
    const again = fromSpec(spec as DeskInfo);
    expect(toSpec(again, NONE, CHAT)).toEqual(spec);
    expect(again.files[0]).toMatchObject({ name: "may.png", size: 5, group: "image", kind: "PNG image", away: "reading", fields: { label: "cat" } });
    expect(again.versions.get("a")).toEqual({ list: [{ name: "Smaller", setting: PRESETS.image.smaller }], open: 1 });
    expect(again.keep.get("a")).toBe(true);
    expect(again.making.get("t")).toEqual({ step: { action: "read", model: "m", prompt: "p" }, sources: ["a"], stale: false });
  });

  it("keeps that a step's words were changed by hand", () => {
    const s = session(ACTIONS.reduce(session, EMPTY), { type: "text", id: "t", text: "Hello, corrected" });
    expect(fromSpec(toSpec(s, NONE, CHAT) as DeskInfo).making.get("t")?.edited).toBe(true);
  });

  it("sends a step's card once the step has made it, not before nor while it runs", () => {
    const make = (text: string, run: Action[]) => [{ ...ACTIONS[3], card: { id: "t", kind: "text", name: "words.txt", text } } as Action, ...run].reduce(session, session(EMPTY, ACTIONS[1]));
    const plan = { places: [], routes: new Map([["t", { place: "bucket:crm/notes", why: "" }]]) };
    const goes = (s: ReturnType<typeof make>) => sendable(s, plan, asFile(s.texts[0]));
    expect([goes(make("", [])), goes(make("Hello", [{ type: "run", id: "t", run: { state: "running" } }])), goes(make("Hello", []))]).toEqual([false, false, true]);
  });

  it("opens again with a card whose step was still running out of date", () => {
    const s = session(ACTIONS.reduce(session, EMPTY), { type: "run", id: "t", run: { state: "running" }, stale: false });
    expect(fromSpec(toSpec(s, NONE, CHAT) as DeskInfo).making.get("t")?.stale).toBe(true);
  });

  it("keeps where the rules send a file, as that may change under the admin; a choice that is gone stays the choice", () => {
    const s = ACTIONS.reduce(session, EMPTY);
    const p = { id: "bucket:default/inbox", kind: "bucket" as const, workspace: "default", name: "inbox" };
    const plan = { places: [p], routes: new Map([["a", { place: p.id, why: "" }], ["b", { place: p.id, why: "" }]]) };
    const targets = toSpec(s, plan, CHAT).nodes!.map((n) => (n.kind === "file" ? n.target?.name : undefined));
    expect(targets).toEqual(["photos", "inbox", undefined, undefined]);
  });

  it("sends the cards that were given a place, and counts those without one", () => {
    const s = [
      { type: "write", card: { id: "t", kind: "text", name: "t.txt", text: "words" }, at: { x: 0, y: 0 } },
      { type: "write", card: { id: "u", kind: "text", name: "u.txt", text: "words" }, at: { x: 0, y: 0 } },
      { type: "write", card: { id: "empty", kind: "text", name: "e.txt", text: "" }, at: { x: 0, y: 0 } },
      { type: "write", card: { id: "n", kind: "note", name: "Note", text: "mine" }, at: { x: 0, y: 0 } },
    ].reduce((was, a) => session(was, a as Action), EMPTY);
    const plan = { places: [], routes: new Map([["t", { place: "bucket:crm/notes" }], ["u", { suggested: "bucket:crm/notes" }]]) };
    expect(senders(s).filter((d) => sendable(s, plan, d)).map((d) => d.id)).toEqual(["t"]);
    expect(placeless(s, plan)).toEqual(["u"]);
    expect(placeless(session(s, { type: "sent", id: "u", sent: { state: "done", note: "Sent", at: { workspace: "crm", name: "old", file_id: "1" } } }), plan)).toEqual([]);
    expect(placeless(s, { places: [], routes: new Map() })).toEqual([]);
  });
});

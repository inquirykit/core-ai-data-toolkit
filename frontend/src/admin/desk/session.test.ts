import { describe, expect, it } from "vitest";
import type { Dropped } from "./read/sniff";
import { asFile, EMPTY, madeFrom, session, settingsOf, type Action, type Making, type Session } from "./session";
import { PRESETS } from "./shrink/targets";

const file = (id: string): Dropped => ({ id, file: new File(["x"], id), name: id, ext: "", size: 1, group: "image", kind: "PNG image", told: "signature", facts: [], ready: false });
const run = (...actions: Action[]): Session => actions.reduce(session, EMPTY);
const add = (...ids: string[]): Action => ({ type: "add", files: ids.map(file), at: ids.map((_, i) => ({ x: i * 300, y: 0 })) });
const from = (...sources: string[]): Making => ({ step: { action: "read", model: "m", prompt: "" }, sources, stale: true });
const text = (id: string, making?: Making): Action => ({ type: "write", card: { id, kind: "text", name: `${id}.txt`, text: "" }, at: { x: 0, y: 400 }, making });
/** A step's run, from reading its sources to its words. */
const made = (id: string, words: string): Action[] => [{ type: "run", id, run: { state: "running" }, stale: false }, { type: "text", id, text: words, made: true }, { type: "run", id, run: null }];
const DONE = { state: "done" as const, note: "Sent", at: { workspace: "w", name: "x", file_id: "f" } };

describe("the cards of a desk", () => {
  it("adds files, then their facts; a file with an earlier one's bytes is marked", () => {
    const s = run(
      add("a", "b", "c"),
      { type: "read", id: "b", extra: { facts: [["Rows", "2"]], sha256: "h1" } },
      { type: "read", id: "a", extra: { facts: [], sha256: "h1" } },
      { type: "read", id: "c", extra: { facts: [], sha256: "h2" } },
    );
    expect(s.files.map((d) => [d.id, d.ready, Boolean(d.duplicate)])).toEqual([
      ["a", true, false],
      ["b", true, true],
      ["c", true, false],
    ]);
    expect(session(s, { type: "remove", ids: ["a"] }).files.map((d) => Boolean(d.duplicate))).toEqual([false, false]);
  });

  it("forgets everything of a card it takes off, also as a source, and puts it back as it was", () => {
    const s = run(add("a", "b"), text("t", from("a")), { type: "choose", ids: ["a"], place: "bucket:w/x" }, { type: "version", id: "a", setting: PRESETS.image.smaller }, { type: "sent", id: "a", sent: DONE });
    const gone = session(s, { type: "remove", ids: ["a"] });
    expect([gone.files.length, gone.chosen.size, gone.versions.size, gone.sent.size, gone.at.size]).toEqual([1, 0, 0, 0, 2]);
    expect(gone.making.get("t")?.sources).toEqual([]);
    const back = session(gone, { type: "back", ids: ["a"], from: s });
    expect(back.files.map((d) => d.id).sort()).toEqual(["a", "b"]);
    expect([back.making.get("t")?.sources, back.chosen.get("a"), back.versions.get("a")?.open]).toEqual([["a"], "bucket:w/x", 1]);
  });

  it("puts a removed step's card back without a source that has gone since", () => {
    const s = run(add("a"), text("t", from("a")));
    const gone = session(session(s, { type: "remove", ids: ["t"] }), { type: "remove", ids: ["a"] });
    expect(session(gone, { type: "back", ids: ["t"], from: s }).making.get("t")?.sources).toEqual([]);
  });

  it("names files anew, and gives one back the name it was dropped with", () => {
    let s = run(add("a", "b"), { type: "rename", names: [["a", "trip 01"], ["b", "trip 02"]] });
    expect(s.files.map((d) => d.name)).toEqual(["trip 01", "trip 02"]);
    s = session(s, { type: "rename", names: [["a", null]] });
    expect(s.files.map((d) => d.name)).toEqual(["a", "trip 02"]);
  });

  it("sets files' own fields, each name given, and takes one off with null", () => {
    let s = run(add("a", "b"), { type: "fields", fields: [["a", { label: "cat", source: "x" }], ["b", { label: "dog" }]] });
    expect(s.files.map((d) => d.fields)).toEqual([{ label: "cat", source: "x" }, { label: "dog" }]);
    s = session(s, { type: "fields", fields: [["a", { source: null }], ["b", { label: null }]] });
    expect(s.files.map((d) => d.fields)).toEqual([{ label: "cat" }, undefined]);
  });

  it("gives a text the same file while its words are the same", () => {
    const s = run(text("t"));
    expect(asFile(s.texts[0])).toBe(asFile(s.texts[0]));
    expect(asFile(session(s, { type: "text", id: "t", text: "words" }).texts[0]).size).toBe(5);
  });
});

describe("versions", () => {
  it("opens the version made a way, adding it once", () => {
    const s = run(add("a"), { type: "version", id: "a", setting: PRESETS.image.smaller }, { type: "version", id: "a", setting: PRESETS.image.smallest }, { type: "version", id: "a", setting: PRESETS.image.smaller });
    expect([s.versions.get("a")?.list.map((v) => v.name), s.versions.get("a")?.open]).toEqual([["Smaller", "Smallest"], 1]);
    expect(settingsOf(s.versions).get("a")).toEqual(PRESETS.image.smaller);
    expect(settingsOf(session(s, { type: "open", id: "a", open: 0 }).versions).size).toBe(0);
  });

  it("changes the open version's setting, its name following; the original's makes a version", () => {
    let s = run(add("a"), { type: "version", id: "a", setting: PRESETS.image.smaller }, { type: "set", id: "a", setting: { ...PRESETS.image.smaller, level: "custom", turn: 90 } });
    expect(s.versions.get("a")?.list.map((v) => v.name)).toEqual(["Turned"]);
    s = session(session(s, { type: "open", id: "a", open: 0 }), { type: "set", id: "a", setting: PRESETS.image.smallest });
    expect([s.versions.get("a")?.list.length, s.versions.get("a")?.open]).toEqual([2, 2]);
    expect(session(s, { type: "unversion", id: "a", index: 1 }).versions.get("a")).toMatchObject({ open: 1, list: [{ name: "Smallest" }] });
  });

  it("makes what was made from the file out of date, and unsends it, when another version opens", () => {
    const s = run(add("a"), text("t", from("a")), ...made("t", "read"), { type: "sent", id: "a", sent: DONE });
    expect(s.making.get("t")?.stale).toBe(false);
    const other = session(s, { type: "version", id: "a", setting: PRESETS.image.smaller });
    expect([other.making.get("t")?.stale, other.sent.has("a")]).toEqual([true, false]);
  });
});

describe("what is made from what", () => {
  const chain = run(add("a"), text("t", from("a")), text("u", from("t")), ...made("t", "1"), ...made("u", "2"));

  it("marks everything after a changed card out of date, through the cards between", () => {
    expect([...madeFrom(chain.making, "a")].sort()).toEqual(["t", "u"]);
    const s = session(chain, { type: "text", id: "t", text: "mine" });
    expect([s.making.get("t")?.stale, s.making.get("u")?.stale]).toEqual([false, true]);
  });

  it("leaves a card out of date when a source changed while its step ran, or when the step failed", () => {
    const running = session(chain, { type: "run", id: "u", run: { state: "running" }, stale: false });
    const edited = session(running, { type: "text", id: "t", text: "other" });
    expect(session(edited, { type: "text", id: "u", text: "of the old words", made: true }).making.get("u")?.stale).toBe(true);
    expect(session(running, { type: "run", id: "u", run: { state: "failed", why: "no" }, stale: true }).making.get("u")?.stale).toBe(true);
  });

  it("knows what was changed by hand of what a step wrote, until the step writes it anew or it is emptied", () => {
    const edited = (...actions: Action[]) => Boolean(actions.reduce(session, chain).making.get("t")?.edited);
    const mine: Action = { type: "text", id: "t", text: "mine" };
    expect([edited(), edited(mine), edited(mine, { type: "text", id: "t", text: "" })]).toEqual([false, true, false]);
    expect(edited(mine, { type: "text", id: "t", text: "new", made: true })).toBe(false);
    // The step wrote the very same words.
    expect(edited(mine, { type: "text", id: "t", text: "mine", made: true })).toBe(false);
  });

  it("sets the step of several cards at once", () => {
    const s = session(chain, { type: "step", ids: ["t", "u"], step: { model: "other" } });
    expect([...s.making.values()].map((m) => [m.step.model, m.step.action, m.stale])).toEqual([["other", "read", true], ["other", "read", true]]);
    // The same as they have is no change.
    expect([...session(chain, { type: "step", ids: ["t", "u"], step: { model: "m" } }).making.values()].map((m) => m.stale)).toEqual([false, false]);
  });

  it("names a file a step made for what it is", () => {
    const s = run({ type: "add", files: [{ ...file("i"), name: "sun image.png" }], at: [{ x: 0, y: 0 }], making: from() });
    expect(session(s, { type: "arrived", id: "i", file: { ...file("i"), ext: "jpg", name: "image.jpg" }, made: true }).files[0].name).toBe("sun image.jpg");
  });

  it("joins a card to a step's once, and never round in a circle", () => {
    expect(session(chain, { type: "link", from: "u", to: "t" })).toBe(chain);
    expect(session(chain, { type: "link", from: "a", to: "t" })).toBe(chain);
    const s = session(chain, { type: "link", from: "a", to: "u" });
    expect(s.making.get("u")).toMatchObject({ sources: ["t", "a"], stale: true });
    expect(session(s, { type: "link", from: "a", to: "u", off: true }).making.get("u")?.sources).toEqual(["t"]);
  });
});

describe("where cards go", () => {
  it("keeps the admin's place until it is given back to the rules, and unsends a card that moves", () => {
    const s = run(add("a", "b"), { type: "choose", ids: ["a", "b"], place: "bucket:w/x" }, { type: "sent", id: "a", sent: DONE }, { type: "choose", ids: ["b"], place: null });
    expect([[...s.chosen], s.sent.has("a")]).toEqual([[["a", "bucket:w/x"]], true]);
    expect(session(s, { type: "choose", ids: ["a"], place: "bucket:w/y" }).sent.has("a")).toBe(false);
  });

  it("does not change the version or the place of a card on its way", () => {
    const s = run(add("a"), { type: "choose", ids: ["a"], place: "bucket:w/x" }, { type: "sent", id: "a", sent: { state: "sending", sent: 1, total: 2 } });
    expect(session(s, { type: "version", id: "a", setting: PRESETS.image.smaller })).toBe(s);
    const moved = session(s, { type: "choose", ids: ["a"], place: "bucket:w/y" });
    expect([moved.chosen.get("a"), moved.sent.has("a")]).toEqual(["bucket:w/x", true]);
  });

  it("keeps the buckets made on the desk, each once, with the cards sent there", () => {
    const s = run(add("a", "b"), { type: "made", place: "bucket:default/scans", ids: ["a"] }, { type: "made", place: "bucket:default/scans", ids: ["b"] });
    expect(s.made).toEqual(["bucket:default/scans"]);
    expect([...s.chosen.keys()]).toEqual(["a", "b"]);
  });
});

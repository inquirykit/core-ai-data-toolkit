import { describe, expect, it } from "vitest";
import type { Dropped } from "./read/sniff";
import { EMPTY, session, type Action, type Session } from "./session";
import { PRESETS } from "./shrink/targets";

const file = (id: string): Dropped => ({ id, file: new File(["x"], id), name: id, ext: "", size: 1, group: "image", kind: "PNG image", told: "signature", facts: [], ready: false });
const run = (...actions: Action[]): Session => actions.reduce(session, EMPTY);

describe("session", () => {
  it("adds files, then their facts; a file with an earlier one's bytes is marked", () => {
    const s = run(
      { type: "add", files: [file("a"), file("b"), file("c")] },
      { type: "read", id: "b", extra: { facts: [["Rows", "2"]], sha256: "h1" } },
      { type: "read", id: "a", extra: { facts: [], sha256: "h1" } },
      { type: "read", id: "c", extra: { facts: [], sha256: "h2" } },
    );
    expect(s.files.map((d) => [d.id, d.ready, Boolean(d.duplicate)])).toEqual([
      ["a", true, false],
      ["b", true, true],
      ["c", true, false],
    ]);
    // The first one gone, the second is no longer a copy.
    expect(session(s, { type: "remove", id: "a" }).files.map((d) => Boolean(d.duplicate))).toEqual([false, false]);
  });

  it("keeps the admin's place for files until it is given back to the rules", () => {
    const s = run({ type: "add", files: [file("a"), file("b")] }, { type: "choose", ids: ["a", "b"], place: "bucket:w/x" }, { type: "choose", ids: ["b"], place: null });
    expect([...s.chosen]).toEqual([["a", "bucket:w/x"]]);
  });

  it("keeps the buckets made on the board, each once, with the files put in them", () => {
    const s = run({ type: "add", files: [file("a"), file("b")] }, { type: "made", place: "bucket:default/scans", ids: ["a"] }, { type: "made", place: "bucket:default/scans", ids: ["b"] });
    expect(s.made).toEqual(["bucket:default/scans"]);
    expect([...s.chosen]).toEqual([
      ["a", "bucket:default/scans"],
      ["b", "bucket:default/scans"],
    ]);
  });

  it("forgets everything of a file it removes, and everything when it clears", () => {
    const s = run(
      { type: "add", files: [file("a")] },
      { type: "choose", ids: ["a"], place: "bucket:w/x" },
      { type: "size", id: "a", setting: PRESETS.image.smaller },
      { type: "keep", id: "a", keep: true },
      { type: "sent", id: "a", sent: { state: "failed", why: "413" } },
    );
    const gone = session(s, { type: "remove", id: "a" });
    expect([gone.files.length, gone.chosen.size, gone.sizes.size, gone.keep.size, gone.sent.size]).toEqual([0, 0, 0, 0, 0]);
    expect(session({ ...s, made: ["bucket:default/scans"] }, { type: "clear" })).toEqual(EMPTY);
  });

  it("sets a file's own size and keeping, and takes them back with null", () => {
    let s = run({ type: "add", files: [file("a")] }, { type: "size", id: "a", setting: PRESETS.image.smallest }, { type: "keep", id: "a", keep: false });
    expect([s.sizes.get("a"), s.keep.get("a")]).toEqual([PRESETS.image.smallest, false]);
    s = session(session(s, { type: "size", id: "a", setting: null }), { type: "keep", id: "a", keep: null });
    expect([s.sizes.size, s.keep.size]).toEqual([0, 0]);
  });

  it("sets files' own fields, each name given, and takes one off with null", () => {
    let s = run({ type: "add", files: [file("a"), file("b")] }, { type: "fields", fields: [["a", { label: "cat", source: "x" }], ["b", { label: "dog" }]] });
    expect(s.files.map((d) => d.fields)).toEqual([{ label: "cat", source: "x" }, { label: "dog" }]);
    s = session(s, { type: "fields", fields: [["a", { source: null }], ["b", { label: null }]] });
    expect(s.files.map((d) => d.fields)).toEqual([{ label: "cat" }, undefined]);
  });

  it("names files anew, and gives one back the name it was dropped with", () => {
    let s = run({ type: "add", files: [file("a"), file("b")] }, { type: "rename", names: [["a", "trip 01"], ["b", "trip 02"]] });
    expect(s.files.map((d) => d.name)).toEqual(["trip 01", "trip 02"]);
    s = session(s, { type: "rename", names: [["a", null]] });
    expect(s.files.map((d) => d.name)).toEqual([s.files[0].file.name, "trip 02"]);
  });
});

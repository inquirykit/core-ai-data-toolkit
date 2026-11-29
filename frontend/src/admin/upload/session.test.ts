import { describe, expect, it } from "vitest";
import type { Dropped } from "./read/sniff";
import type { Place } from "./route/rules";
import { EMPTY, session, type Action, type Session } from "./session";
import { PRESETS } from "./shrink/targets";

const file = (id: string): Dropped => ({ id, file: new File(["x"], id), name: id, ext: "", size: 1, group: "image", kind: "PNG image", told: "signature", facts: [], ready: false });
const run = (...actions: Action[]): Session => actions.reduce(session, EMPTY);
const bucket = (workspace: string, name: string): Place => ({ id: `new-bucket:${workspace}/${name}`, kind: "new-bucket", workspace, name });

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

  it("makes new buckets with the files put in them, each once", () => {
    const scans = bucket("default", "scans");
    const s = run({ type: "add", files: [file("a"), file("b")] }, { type: "bucket", place: scans, ids: ["a"] }, { type: "bucket", place: scans, ids: ["b"] });
    expect(s.newBuckets).toEqual([scans]);
    expect([...s.chosen]).toEqual([["a", scans.id], ["b", scans.id]]);
    // A bucket there already takes the files, and is not a new one.
    const inbox: Place = { id: "bucket:default/inbox", kind: "bucket", workspace: "default", name: "inbox" };
    expect(session(s, { type: "bucket", place: inbox, ids: ["a"] }).newBuckets).toEqual([scans]);
  });

  it("renames a new bucket in its place, with its files; renaming the one made when there is no bucket names it", () => {
    const [scans, other, papers] = [bucket("default", "scans"), bucket("crm", "other"), bucket("crm", "papers")];
    let s = run({ type: "add", files: [file("a")] }, { type: "bucket", place: scans, ids: ["a"] }, { type: "bucket", place: other, ids: [] });
    s = session(s, { type: "bucket", place: papers, ids: [], from: scans.id });
    expect([s.newBuckets, s.chosen.get("a"), s.fallback]).toEqual([[papers, other], papers.id, null]);
    s = session(s, { type: "bucket", place: bucket("default", "photos"), ids: [], from: "new-bucket:default/uploads" });
    expect(s.fallback).toBe("new-bucket:default/photos");
    expect(session(s, { type: "bucket", place: bucket("default", "pics"), ids: [], from: s.fallback! }).fallback).toBe("new-bucket:default/pics");
  });

  it("takes a new bucket off the board, its files back to the rules", () => {
    const scans = bucket("default", "scans");
    const s = run({ type: "add", files: [file("a")] }, { type: "bucket", place: scans, ids: ["a"], from: "new-bucket:default/uploads" }, { type: "unbucket", id: scans.id });
    expect([s.newBuckets, s.chosen.size, s.fallback]).toEqual([[], 0, null]);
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
    expect(session({ ...s, newBuckets: [bucket("default", "scans")] }, { type: "clear" })).toEqual(EMPTY);
  });

  it("sets a file's own size and keeping, and takes them back with null", () => {
    let s = run({ type: "add", files: [file("a")] }, { type: "size", id: "a", setting: PRESETS.image.smallest }, { type: "keep", id: "a", keep: false });
    expect([s.sizes.get("a"), s.keep.get("a")]).toEqual([PRESETS.image.smallest, false]);
    s = session(session(s, { type: "size", id: "a", setting: null }), { type: "keep", id: "a", keep: null });
    expect([s.sizes.size, s.keep.size]).toEqual([0, 0]);
  });
});

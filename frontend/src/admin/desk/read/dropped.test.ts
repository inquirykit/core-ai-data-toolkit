import { describe, expect, it } from "vitest";
import { MOST, walk, type Entry } from "./dropped";

const file = (name: string, readable = true): Entry => ({
  isFile: true,
  isDirectory: false,
  name,
  file: (ok, fail) => (readable ? ok(new File(["x"], name)) : fail(new Error("gone"))),
});
const folder = (name: string, children: Entry[], batch = 2): Entry => ({
  isFile: false,
  isDirectory: true,
  name,
  createReader: () => {
    let at = 0;
    return {
      readEntries: (ok) => {
        ok(children.slice(at, at + batch));
        at += batch;
      },
    };
  },
});

describe("walk", () => {
  it("opens folders, batch after batch, and leaves their hidden files out", async () => {
    const { files, folders, skipped } = await walk([file("a.txt"), folder("photos", [file("b.jpg"), file(".DS_Store"), folder("raw", [file("c.cr2")]), file("d.jpg")])]);
    expect(files.map((f) => f.name)).toEqual(["a.txt", "b.jpg", "c.cr2", "d.jpg"]);
    expect(files.map((f) => folders.get(f))).toEqual([undefined, "photos", "photos/raw", "photos"]);
    expect(skipped).toEqual([]);
  });

  it("names what it could not read and takes the rest", async () => {
    const { files, skipped } = await walk([file("gone.txt", false), file("here.txt")]);
    expect([files.map((f) => f.name), skipped]).toEqual([["here.txt"], ["gone.txt"]]);
  });

  it("stops after so many files", async () => {
    const many = Array.from({ length: MOST + 5 }, (_, i) => file(`f${i}`));
    const { files, skipped } = await walk([folder("all", many, 500)]);
    expect(files.length).toBe(MOST);
    expect(skipped).toEqual(["the files past the first 2,000"]);
  });
});

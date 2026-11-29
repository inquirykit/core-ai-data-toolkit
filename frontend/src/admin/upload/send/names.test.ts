import { describe, expect, it } from "vitest";
import type { Dropped } from "../read/sniff";
import { extOf, filled, nameProblem, patterned, stemOf } from "./names";

const file = (name: string, over: Partial<Dropped> = {}) => ({ id: name, name, file: new File(["x"], name, { lastModified: new Date(2026, 0, 5, 12).getTime() }), ...over }) as Dropped;

describe("names", () => {
  it("takes what the service takes", () => {
    expect(nameProblem("IMG 2041.jpg")).toBeNull();
    expect(nameProblem("   ")).toMatch(/spaces/);
    expect(nameProblem("a\nb")).toMatch(/control/);
    expect(nameProblem("x".repeat(256))).toMatch(/255/);
  });

  it("keeps an extension apart from the name, but a leading dot", () => {
    expect([extOf("a.tar.gz"), stemOf("a.tar.gz")]).toEqual([".gz", "a.tar"]);
    expect([extOf(".env"), stemOf(".env")]).toEqual(["", ".env"]);
    expect(extOf("README")).toBe("");
  });

  it("names files by a pattern, each its own extension, the day it was taken or last changed", () => {
    const photo = file("IMG_2041.JPG", { taken: "2025-08-14 09:12:00" });
    const scan = file("scan.pdf");
    expect(patterned("{date} trip {n}", photo, 0, 3)).toBe("2025-08-14 trip 01.JPG");
    expect(patterned("{date} trip {n}", scan, 2, 120)).toBe("2026-01-05 trip 003.pdf");
    // From the name it was dropped with, so a pattern used twice does not grow it.
    expect(patterned("old {name}", { ...photo, name: "old IMG_2041.JPG" }, 0, 1)).toBe("old IMG_2041.JPG");
    // Its folders, or none for a file dropped alone.
    expect(patterned("{folder}/{name}", file("a.jpg", { folder: "trip/day1" }), 0, 1)).toBe("trip/day1/a.jpg");
    expect(patterned("{folder}/{name}", file("a.jpg"), 0, 1)).toBe("a.jpg");
    // A field's value: the folder it was in, no extension.
    expect(filled("{parent}", file("a.jpg", { folder: "pets/cats" }), 0, 1)).toBe("cats");
  });
});

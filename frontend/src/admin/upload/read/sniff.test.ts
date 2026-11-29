import { describe, expect, it } from "vitest";
import { factLine, flags, grouped, sniff } from "./sniff";

const PNG = new Uint8Array([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a, 0, 0, 0, 13]);
const bytes = (name: string, data: BlobPart, type = "") => new File([data], name, { type });

describe("sniff", () => {
  it("tells a file by its bytes first, and says when its name does not match them", async () => {
    const d = await sniff(bytes("holiday.jpg", PNG, "image/jpeg"));
    expect(d).toMatchObject({ group: "image", kind: "PNG image", told: "signature", mismatch: "Named .jpg, but its bytes are PNG", ready: false });
  });

  it("tells text by its name, and an unnamed text by its bytes", async () => {
    expect(await sniff(bytes("may.csv", "id,name\n1,a\n"))).toMatchObject({ group: "data", kind: "CSV table", told: "extension" });
    expect(await sniff(bytes("README", "plain words\n"))).toMatchObject({ group: "text", kind: "Text", told: "guess" });
  });

  it("calls what it cannot tell by its extension, and catches a binary named as text", async () => {
    expect(await sniff(bytes("capture.bin", new Uint8Array([0, 1, 2, 250])))).toMatchObject({ group: "other", kind: ".bin file" });
    expect((await sniff(bytes("notes.md", new Uint8Array([0, 159, 146, 150])))).mismatch).toBe("Named .md, but it is not text");
  });

  it("takes UTF-16 text for text, not for the MP3 its mark looks like, and says a table must be UTF-8", async () => {
    const wide = new Uint8Array([0xff, 0xfe, ...[..."id,name\n1,a\n"].flatMap((c) => [c.charCodeAt(0), 0])]);
    expect(await sniff(bytes("contacts.csv", wide))).toMatchObject({ group: "data", kind: "CSV table", mismatch: "UTF-16 text: rows are imported from UTF-8, so save it as UTF-8 first" });
    expect(await sniff(bytes("notes", wide))).toMatchObject({ group: "text", kind: "Text" });
  });

  it("gives each file its own id", async () => {
    const [a, b] = await Promise.all([sniff(bytes("a.txt", "a")), sniff(bytes("a.txt", "a"))]);
    expect(a.id).not.toBe(b.id);
  });
});

describe("what the board says", () => {
  it("flags what to look at, groups by kind in the groups' order, and puts facts in a line", async () => {
    const png = await sniff(bytes("a.jpg", PNG));
    const csv = { ...(await sniff(bytes("b.csv", "x\n1\n"))), facts: [["Columns", "6"], ["Rows", "240"], ["Delimiter", ";"]] as [string, string][] };
    expect(flags({ ...png, duplicate: true, size: 0 })).toEqual(["Named .jpg, but its bytes are PNG", "Same bytes as another dropped file", "Empty"]);
    expect(grouped([csv, png]).map((g) => [g.group.key, g.items.length])).toEqual([
      ["image", 1],
      ["data", 1],
    ]);
    expect(factLine(csv)).toBe("6 columns · 240 rows · ;-separated");
  });
});

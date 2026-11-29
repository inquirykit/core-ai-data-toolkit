import { describe, expect, it } from "vitest";
import { exifOf, placeWords, unlocated, withoutLocation } from "./exif";

/** A little-endian TIFF: the first IFD points to an EXIF IFD (when) and a GPS IFD (where: 52°22'12.72" N, 4°53'42.6" W). */
function tiff(): number[] {
  const out: number[] = [];
  const u16 = (v: number) => out.push(v & 0xff, v >> 8);
  const u32 = (v: number) => out.push(v & 0xff, (v >> 8) & 0xff, (v >> 16) & 0xff, v >>> 24);
  const entry = (tag: number, type: number, count: number, value: number[] | number) => {
    u16(tag);
    u16(type);
    u32(count);
    if (typeof value === "number") u32(value);
    else out.push(...value, ...Array(4 - value.length).fill(0));
  };
  out.push(0x49, 0x49, 0x2a, 0);
  u32(8);
  // The first IFD, at 8: 2 entries, then 0 for no next IFD.
  u16(2);
  entry(0x8769, 4, 1, 38);
  entry(0x8825, 4, 1, 56);
  u32(0);
  // The EXIF IFD, at 38: when it was taken, its text at 110.
  u16(1);
  entry(0x9003, 2, 20, 110);
  u32(0);
  // The GPS IFD, at 56: its degrees at 130 and 154.
  u16(4);
  entry(1, 2, 2, [0x4e, 0]);
  entry(2, 5, 3, 130);
  entry(3, 2, 2, [0x57, 0]);
  entry(4, 5, 3, 154);
  u32(0);
  out.push(..."2026:11:29 14:03:12\0".split("").map((c) => c.charCodeAt(0)));
  for (const [n, d] of [[52, 1], [22, 1], [1272, 100], [4, 1], [53, 1], [426, 10]]) {
    u32(n);
    u32(d);
  }
  return out;
}

const segment = (marker: number, body: number[]) => [0xff, marker, (body.length + 2) >> 8, (body.length + 2) & 0xff, ...body];
const ascii = (s: string) => s.split("").map((c) => c.charCodeAt(0));

/** A JPEG: its EXIF, an XMP packet naming where it was taken too, then its picture (a few bytes standing in). */
export function photo(): Uint8Array<ArrayBuffer> {
  const xmp = ascii('http://ns.adobe.com/xap/1.0/\0<x:xmpmeta><rdf:Description exif:GPSLatitude="52,22.2N"/></x:xmpmeta>');
  return new Uint8Array([0xff, 0xd8, ...segment(0xe1, [...ascii("Exif\0\0"), ...tiff()]), ...segment(0xe1, xmp), 0xff, 0xda, 0, 4, 1, 2, 9, 9, 9, 0xff, 0xd9]);
}

describe("exif", () => {
  it("reads when and where a JPEG was taken", () => {
    const { taken, at } = exifOf(photo());
    expect(taken).toBe("2026-11-29 14:03:12");
    expect(at!.lat).toBeCloseTo(52.37020, 4);
    expect(at!.lon).toBeCloseTo(-4.8952, 4);
    expect(placeWords(at!)).toBe("52.3702° N, 4.8952° W");
  });

  it("reads nothing of other bytes, and what it can of EXIF cut short", () => {
    expect(exifOf(new Uint8Array([0x89, 0x50, 0x4e, 0x47]))).toEqual({});
    const cut = photo().slice(0, 60);
    expect(() => exifOf(cut)).not.toThrow();
  });

  it("leaves out where it was taken, and nothing else", async () => {
    const b = photo();
    const bare = withoutLocation(b)!;
    expect(exifOf(bare)).toEqual({ taken: "2026-11-29 14:03:12" });
    const words = new TextDecoder("latin1").decode(bare);
    expect(words).not.toMatch(/GPSLatitude/);
    // The picture, after the metadata, is as it was.
    expect([...bare.slice(-10)]).toEqual([...b.slice(-10)]);
    expect(withoutLocation(bare)).toBeNull();
    expect(withoutLocation(new Uint8Array([0x89, 0x50]))).toBeNull();
    // The file: its first bytes made anew, the rest as it was.
    const file = new File([b, new Uint8Array(300_000).fill(7)], "a.jpg", { type: "image/jpeg" });
    const sent = (await unlocated(file))!;
    expect([sent.size, sent.type]).toEqual([file.size - (b.length - bare.length), "image/jpeg"]);
    expect(exifOf(new Uint8Array(await sent.slice(0, 4096).arrayBuffer())).at).toBeUndefined();
  });
});

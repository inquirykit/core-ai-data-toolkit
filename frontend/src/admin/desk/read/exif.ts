// What a JPEG photo's EXIF says of when and where it was taken, read from the segments before its picture. When names
// a file ({date} in a rename); where is shown, and left out of the photo when it is sent as it is (``unlocated``), as
// it would go to everyone who can read its bucket: its GPS entries emptied, an XMP packet naming a place dropped, the
// picture and the rest of the EXIF (when, the camera, which way up) as they were. Only JPEG, and only its first
// picture's: a HEIC photo, or a second picture inside the file, is not read.

/** How much of a file is read for its EXIF: the segments before the picture fit in it. */
export const HEAD = 256 * 1024;

export interface Exif {
  /** When it was taken, as the camera's clock said: "2026-11-29 14:03:12". */
  taken?: string;
  /** Where, in degrees: north and east are positive. */
  at?: { lat: number; lon: number };
}

/** A JPEG's segments before its picture: each one's marker and where it starts (its 0xFF) and ends. */
interface Segment {
  marker: number;
  start: number;
  end: number;
}

/** The segments of a JPEG's first bytes, and where they stop; null for bytes that are not a JPEG. */
export function segmentsOf(b: Uint8Array): { list: Segment[]; end: number } | null {
  if (b[0] !== 0xff || b[1] !== 0xd8) return null;
  const list: Segment[] = [];
  let p = 2;
  while (p + 4 <= b.length && b[p] === 0xff) {
    const marker = b[p + 1];
    // The picture starts (SOS), or the file ends: no more metadata.
    if (marker === 0xda || marker === 0xd9) break;
    const length = (b[p + 2] << 8) | b[p + 3];
    if (length < 2 || p + 2 + length > b.length) break;
    list.push({ marker, start: p, end: p + 2 + length });
    p += 2 + length;
  }
  return { list, end: p };
}

const LATIN1 = new TextDecoder("latin1");
const text = (b: Uint8Array, from: number, to: number) => LATIN1.decode(b.subarray(from, Math.min(to, b.length)));

/** Bytes per value of each TIFF type. */
const SIZE: Record<number, number> = { 1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 7: 1, 9: 4, 10: 8 };

/** A TIFF structure (an EXIF segment's body) read at ``t``, in its byte order, every read kept inside ``b``. */
export class Tiff {
  private readonly little: boolean;
  constructor(
    readonly b: Uint8Array,
    readonly t: number,
  ) {
    this.little = b[t] === 0x49;
  }
  u16(at: number): number {
    if (at + 2 > this.b.length) throw new RangeError("past the segment");
    return this.little ? this.b[at] | (this.b[at + 1] << 8) : (this.b[at] << 8) | this.b[at + 1];
  }
  u32(at: number): number {
    if (at + 4 > this.b.length) throw new RangeError("past the segment");
    const [a, c] = this.little ? [this.u16(at + 2), this.u16(at)] : [this.u16(at), this.u16(at + 2)];
    return a * 0x10000 + c;
  }
  /** The entries of the IFD at ``offset`` (from the TIFF's start): each one's tag, type, count, and where its value is. */
  entries(offset: number): { tag: number; type: number; count: number; at: number; value: number; bytes: number }[] {
    const start = this.t + offset;
    const n = this.u16(start);
    return Array.from({ length: n }, (_, i) => {
      const at = start + 2 + 12 * i;
      const [tag, type, count] = [this.u16(at), this.u16(at + 2), this.u32(at + 4)];
      const bytes = (SIZE[type] ?? 1) * count;
      return { tag, type, count, at, bytes, value: bytes <= 4 ? at + 8 : this.t + this.u32(at + 8) };
    });
  }
  /** The first IFD's offset. */
  first(): number {
    return this.u32(this.t + 4);
  }
}

/** Where an EXIF segment's TIFF starts, if ``s`` is one ("Exif\0\0" in an APP1). */
export const tiffAt = (b: Uint8Array, s: Segment): number | null => (s.marker === 0xe1 && text(b, s.start + 4, s.start + 10) === "Exif\0\0" ? s.start + 10 : null);

/** The tags that point to the EXIF and GPS IFDs from the first one, and those read in them. */
export const TAG = { exif: 0x8769, gps: 0x8825, dateTime: 0x0132, taken: 0x9003, latRef: 1, lat: 2, lonRef: 3, lon: 4 } as const;

/** What a JPEG's first bytes say of when and where it was taken; nothing for other bytes, or EXIF it cannot read. */
export function exifOf(b: Uint8Array): Exif {
  const out: Exif = {};
  const segs = segmentsOf(b);
  for (const s of segs?.list ?? []) {
    const t = tiffAt(b, s);
    if (t === null) continue;
    try {
      const tiff = new Tiff(b, t);
      const first = tiff.entries(tiff.first());
      const ascii = (e?: { value: number; count: number }) => (e ? text(b, e.value, e.value + e.count).replace(/\0.*$/, "").trim() : "");
      const pointer = (tag: number) => first.find((e) => e.tag === tag);
      const exif = pointer(TAG.exif);
      const taken = (exif && ascii(tiff.entries(tiff.u32(exif.value)).find((e) => e.tag === TAG.taken))) || ascii(pointer(TAG.dateTime));
      // "2026:11:29 14:03:12"; a camera with no clock set writes zeros or spaces.
      const m = /^(\d{4}):(\d\d):(\d\d) (\d\d:\d\d:\d\d)/.exec(taken);
      if (m && m[1] !== "0000") out.taken = `${m[1]}-${m[2]}-${m[3]} ${m[4]}`;
      const gps = pointer(TAG.gps);
      if (gps) {
        const g = tiff.entries(tiff.u32(gps.value));
        const degrees = (tag: number) => {
          const e = g.find((x) => x.tag === tag && x.type === 5 && x.count === 3);
          if (!e) return null;
          const [d, mi, se] = [0, 1, 2].map((i) => tiff.u32(e.value + 8 * i) / (tiff.u32(e.value + 8 * i + 4) || 1));
          return d + mi / 60 + se / 3600;
        };
        const [lat, lon] = [degrees(TAG.lat), degrees(TAG.lon)];
        const ref = (tag: number) => ascii(g.find((x) => x.tag === tag));
        if (lat !== null && lon !== null && (lat || lon)) out.at = { lat: ref(TAG.latRef) === "S" ? -lat : lat, lon: ref(TAG.lonRef) === "W" ? -lon : lon };
      }
    } catch {
      // EXIF cut short or wrong: what was read is kept.
    }
    break;
  }
  return out;
}

/** "52.3702° N, 4.8952° E" */
export const placeWords = ({ lat, lon }: { lat: number; lon: number }) => `${Math.abs(lat).toFixed(4)}° ${lat < 0 ? "S" : "N"}, ${Math.abs(lon).toFixed(4)}° ${lon < 0 ? "W" : "E"}`;

/** An XMP packet ("http://ns.adobe.com/..." in an APP1) that says where the photo was taken. */
const xmpPlace = (b: Uint8Array, s: Segment) => s.marker === 0xe1 && text(b, s.start + 4, s.start + 24) === "http://ns.adobe.com/" && /GPS(Latitude|Longitude)/.test(text(b, s.start + 4, s.end));

/**
 * ``b``, a JPEG's first bytes, without where it was taken: its GPS IFD emptied (its entries and their values zeroed,
 * its count 0) and an XMP packet that names a place dropped. Null when they name none.
 */
export function withoutLocation(b: Uint8Array): Uint8Array<ArrayBuffer> | null {
  const segs = segmentsOf(b);
  if (!segs) return null;
  const out = b.slice();
  let changed = false;
  const dropped: Segment[] = [];
  for (const s of segs.list) {
    const t = tiffAt(out, s);
    if (t === null) {
      if (xmpPlace(out, s)) dropped.push(s);
      continue;
    }
    try {
      const tiff = new Tiff(out, t);
      const gps = tiff.entries(tiff.first()).find((e) => e.tag === TAG.gps);
      if (!gps) continue;
      const offset = tiff.u32(gps.value);
      const entries = tiff.entries(offset);
      if (!entries.length) continue;
      // Zeroed only inside the segment: an offset pointing out of it is not followed.
      const zero = (from: number, to: number) => from >= s.start && out.fill(0, from, Math.min(to, s.end));
      for (const e of entries) if (e.bytes > 4) zero(e.value, e.value + e.bytes);
      zero(t + offset, t + offset + 2 + 12 * entries.length + 4);
      changed = true;
    } catch {
      // EXIF it cannot read is left as it is.
    }
  }
  if (!changed && !dropped.length) return null;
  const kept: Uint8Array[] = [];
  let at = 0;
  for (const s of dropped) {
    kept.push(out.subarray(at, s.start));
    at = s.end;
  }
  kept.push(out.subarray(at));
  const joined = new Uint8Array(kept.reduce((n, k) => n + k.length, 0));
  kept.reduce((n, k) => (joined.set(k, n), n + k.length), 0);
  return joined;
}

/** A photo without where it was taken, as it goes up; null when it says none (or is not a JPEG). */
export async function unlocated(file: File): Promise<Blob | null> {
  const head = new Uint8Array(await file.slice(0, HEAD).arrayBuffer());
  const bare = withoutLocation(head);
  return bare ? new Blob([bare, file.slice(head.length)], { type: file.type }) : null;
}

import { describe, expect, it } from "vitest";
import { Sha256, sha256Of } from "./sha256";

/** The standard's answer: the runtime's own SHA-256. */
const standard = async (b: Uint8Array) => [...new Uint8Array(await crypto.subtle.digest("SHA-256", new Uint8Array(b)))].map((x) => x.toString(16).padStart(2, "0")).join("");
function randomBytes(n: number): Uint8Array<ArrayBuffer> {
  const b = new Uint8Array(n);
  for (let at = 0; at < n; at += 65536) crypto.getRandomValues(b.subarray(at, Math.min(n, at + 65536)));
  return b;
}

describe("sha256", () => {
  it("hashes as the standard does, around every padding edge", async () => {
    for (const n of [0, 1, 55, 56, 57, 63, 64, 65, 119, 120, 128, 1000]) {
      const b = randomBytes(n);
      expect(new Sha256().update(b).hex(), `${n} bytes`).toBe(await standard(b));
    }
    expect(new Sha256().update(new TextEncoder().encode("abc")).hex()).toBe("ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad");
  });

  it("gives the same hash whatever the parts it is fed in", async () => {
    const b = randomBytes(300_001);
    const h = new Sha256();
    for (let at = 0, n = 1; at < b.length; at += n, n = (n * 7 + 3) % 4099) h.update(b.subarray(at, at + n));
    expect(h.hex()).toBe(await standard(b));
  });

  it("hashes a file a slice at a time without the browser's own, as with it", async () => {
    const b = randomBytes(9 * 1024 * 1024 + 17);
    const file = new Blob([b]);
    expect(await sha256Of(file, false)).toBe(await standard(b));
    expect(await sha256Of(file)).toBe(await standard(b));
  });
});

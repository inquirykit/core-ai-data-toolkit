import { describe, expect, it } from "vitest";
import type { Dropped } from "../read/sniff";
import { aspectOf, measures, progressOf } from "./tile";

const file = (over: Partial<Dropped> = {}): Dropped => ({
  id: "a",
  file: new File(["x"], "a"),
  name: "a.png",
  ext: "png",
  size: 600_000,
  group: "image",
  kind: "PNG image",
  told: "signature",
  facts: [],
  ready: true,
  ...over,
});

describe("a card that shows its file", () => {
  it("takes a picture's shape, none too thin, and a shape for its kind otherwise", () => {
    expect(aspectOf(file({ media: { width: 780, height: 1225 } }))).toBeCloseTo(780 / 1225);
    expect(aspectOf(file({ media: { width: 5000, height: 500 } }))).toBe(2.4);
    expect(aspectOf(file({ group: "document", kind: "PDF document" }))).toBe(0.78);
  });

  it("says what the file is as it will be sent: the smaller one's format and size", () => {
    const d = file({ media: { width: 3120, height: 4900 } });
    expect(measures(d)).toBe("3,120 × 4,900 · 586 KB");
    const made = { state: "done" as const, blob: new Blob([new Uint8Array(30_000)]), width: 780, height: 1225, note: "WebP · 780 × 1,225 · quality 72" };
    expect(measures(d, made)).toBe("WebP · 780 × 1,225 · 29 KB");
    expect(measures(file({ group: "video", kind: "MP4 video", media: { width: 1920, height: 1080 }, facts: [["Duration", "0:42"]] }))).toBe("1,920 × 1,080 · 0:42 · 586 KB");
    expect(measures(file({ group: "document", kind: "PDF document", facts: [["Pages", "12"]] }))).toBe("12 pages · 586 KB");
    expect(measures(file({ group: "document", kind: "PDF document", facts: [["Pages", "1"]] }))).toBe("1 page · 586 KB");
  });

  it("says how far it got: made smaller against before, then sending, sent or not", () => {
    const d = file();
    expect(progressOf(d, undefined, undefined)).toEqual({ words: "", tone: "plain" });
    expect(progressOf(d, { state: "working", progress: 0.4 }, undefined)).toMatchObject({ words: "Making it smaller 40%", share: 0.4 });
    const made = { state: "done" as const, blob: new Blob([new Uint8Array(30_000)]) };
    expect(progressOf(d, made, undefined)).toMatchObject({ words: "95% smaller", share: 0.05 });
    expect(progressOf(d, made, { state: "sending", sent: 15_000, total: 30_000 })).toMatchObject({ words: "Sending 50%", share: 0.5 });
    expect(progressOf(d, made, { state: "done", note: "Sent" }).tone).toBe("sent");
    expect(progressOf(d, made, { state: "failed", why: "413" }).words).toBe("Not sent");
  });
});

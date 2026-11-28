import { describe, expect, it } from "vitest";
import type { Dropped } from "../read/sniff";
import { containerOf, jobOf, ORIGINAL, PRESETS, renamed, sentSize, settingOf, settingWords, squeezable } from "./targets";

const file = (over: Partial<Dropped>): Dropped => ({ id: "a", file: new File(["x"], "a"), name: "a", ext: "", size: 1000, group: "image", kind: "PNG image", told: "signature", facts: [], ready: true, ...over });

describe("which files", () => {
  it("makes images a browser can draw, videos and recordings smaller; nothing else", () => {
    expect(squeezable(file({}))).toBe("image");
    expect(squeezable(file({ kind: "SVG drawing" }))).toBeNull();
    expect(squeezable(file({ group: "video", kind: "MP4 video" }))).toBe("video");
    expect(squeezable(file({ group: "audio", kind: "WAV audio" }))).toBe("audio");
    expect(squeezable(file({ group: "document", kind: "PDF document" }))).toBeNull();
  });

  it("follows a file's own choice, else its kind's, else sends it as it is", () => {
    const img = file({});
    expect(settingOf({}, new Map(), img)).toBe(ORIGINAL);
    expect(settingOf({ image: PRESETS.image.smaller }, new Map(), img)).toBe(PRESETS.image.smaller);
    expect(settingOf({ image: PRESETS.image.smaller }, new Map([["a", PRESETS.image.smallest]]), img)).toBe(PRESETS.image.smallest);
    expect(settingOf({ image: PRESETS.image.smaller }, new Map(), file({ group: "data", kind: "CSV table" }))).toBe(ORIGINAL);
  });
});

describe("the worker's jobs", () => {
  it("turns each choice into what to make", () => {
    expect(jobOf("image", PRESETS.image.smallest)).toEqual({ kind: "image", mime: "image/webp", quality: 0.72, maxSide: 1600 });
    expect(jobOf("video", { ...PRESETS.video.smaller, format: "av1" })).toEqual({ kind: "video", codec: "av1", height: 1080, bitrate: 5_000_000, audioBitrate: 128_000 });
    expect(jobOf("audio", PRESETS.audio.smallest)).toEqual({ kind: "audio", codec: "opus", bitrate: 24_000, channels: 1 });
  });

  it("names what was made by its container", () => {
    expect(containerOf({ kind: "image", mime: "image/jpeg" })).toEqual({ ext: "jpg", type: "image/jpeg" });
    expect(containerOf({ kind: "video", codec: "vp9" })).toEqual({ ext: "webm", type: "video/webm" });
    expect(containerOf({ kind: "video", codec: "avc" })).toEqual({ ext: "mp4", type: "video/mp4" });
    expect(containerOf({ kind: "audio", codec: "opus" })).toEqual({ ext: "ogg", type: "audio/ogg" });
    expect(renamed("IMG_2041.HEIC", "webp")).toBe("IMG_2041.webp");
    expect(renamed("README", "ogg")).toBe("README.ogg");
  });

  it("says a choice in a few words, and counts the smaller file's bytes once it is made", () => {
    expect(settingWords("image", PRESETS.image.smallest)).toBe("WebP · quality 72 · 1,600 px at most");
    expect(settingWords("video", PRESETS.video.smallest)).toBe("H.264 · 720p · 1.8 Mbit/s");
    expect(settingWords("audio", PRESETS.audio.smallest)).toBe("Opus · 24 kbit/s · one channel");
    const d = file({});
    expect(sentSize(d)).toBe(1000);
    expect(sentSize(d, { state: "working" })).toBe(1000);
    expect(sentSize(d, { state: "done", blob: new Blob(["12345"]) })).toBe(5);
  });
});

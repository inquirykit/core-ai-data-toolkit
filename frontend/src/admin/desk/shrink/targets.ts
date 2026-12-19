// What a version of a file is made by. In plain words: as it is, smaller (looks the same), smallest (for previews, for
// speech), or settings of one's own, which can also keep only a part of a video or a recording, and turn an image or
// take its colours away. Each is a job for the worker (shrink.worker.ts): what to make, in Mediabunny's and the
// canvas's terms. Data only: the worker does it, the board shows it.
import { readLocal, writeLocal } from "../../../shared/storage";
import type { Dropped } from "../read/sniff";

export type Squeezable = "image" | "video" | "audio";
export type Level = "original" | "smaller" | "smallest" | "custom";

export interface Setting {
  level: Level;
  /** Images: webp, jpeg or avif; videos: h264, vp9 or av1; recordings: opus or aac. */
  format?: string;
  /** Images: 0 to 1. */
  quality?: number;
  /** Images: the longest side in pixels at most; 0 keeps it. */
  maxSide?: number;
  /** Videos: the height in pixels at most; 0 keeps it. */
  height?: number;
  /** Videos and recordings: kbit/s. */
  kbps?: number;
  /** Recordings: one channel. */
  mono?: boolean;
  /** Videos and recordings: the part kept, in seconds from the start; unset, from the start, or to the end. */
  start?: number;
  end?: number;
  /** Images: turned clockwise, in degrees: 90, 180 or 270. */
  turn?: number;
  /** Images: its colours taken away. */
  grey?: boolean;
}

export const ORIGINAL: Setting = { level: "original" };

export const PRESETS: Record<Squeezable, Record<"smaller" | "smallest", Setting>> = {
  image: { smaller: { level: "smaller", format: "webp", quality: 0.85, maxSide: 4096 }, smallest: { level: "smallest", format: "webp", quality: 0.72, maxSide: 1600 } },
  video: { smaller: { level: "smaller", format: "h264", height: 1080, kbps: 5000 }, smallest: { level: "smallest", format: "h264", height: 720, kbps: 1800 } },
  audio: { smaller: { level: "smaller", format: "opus", kbps: 96 }, smallest: { level: "smallest", format: "opus", kbps: 24, mono: true } },
};

/** The versions the board offers for each kind, under its tabs' "+". */
export const OFFERED: Record<Squeezable, Setting[]> = {
  image: [
    PRESETS.image.smaller,
    PRESETS.image.smallest,
    { level: "custom", format: "webp", quality: 0.92, maxSide: 0, turn: 90 },
    { level: "custom", format: "webp", quality: 0.92, maxSide: 0, grey: true },
  ],
  video: [PRESETS.video.smaller, PRESETS.video.smallest, { level: "custom", format: "h264", height: 0, kbps: 8000, start: 0 }],
  audio: [PRESETS.audio.smaller, PRESETS.audio.smallest, { level: "custom", format: "opus", kbps: 128, start: 0 }],
};

export const LEVEL_LABEL: Record<Level, string> = { original: "Original", smaller: "Smaller", smallest: "Smallest", custom: "Custom" };

/** What each choice does, by kind, in words anyone can follow. */
export const SAYS: Record<Squeezable, Record<Level, string>> = {
  image: {
    original: "Sent exactly as it is",
    smaller: "Looks the same, a fraction of the size",
    smallest: "1,600 pixels wide at most: for previews and sharing",
    custom: "Your own settings",
  },
  video: {
    original: "Sent exactly as it is",
    smaller: "Full HD at most: looks the same on most screens",
    smallest: "720p: for previews and sharing",
    custom: "Your own settings",
  },
  audio: {
    original: "Sent exactly as it is",
    smaller: "Sounds the same",
    smallest: "One channel, low rate: good enough for speech and transcription",
    custom: "Your own settings",
  },
};

export const NOUN: Record<Squeezable, string> = { image: "image", video: "video", audio: "recording" };
export const FORMATS: Record<Squeezable, string[]> = { image: ["webp", "jpeg", "avif"], video: ["h264", "vp9", "av1"], audio: ["opus", "aac"] };
export const FORMAT_WORD: Record<string, string> = { webp: "WebP", jpeg: "JPEG", avif: "AVIF", h264: "H.264", vp9: "VP9", av1: "AV1", opus: "Opus", aac: "AAC" };
export const FORMAT_HINT: Record<string, string> = {
  webp: "small, every browser shows it",
  jpeg: "opens anywhere, a little bigger",
  avif: "smallest, slower to make",
  h264: "plays everywhere",
  vp9: "smaller, plays in browsers",
  av1: "about half H.264's bytes, slower to make",
  opus: "best for speech and music",
  aac: "plays on every Apple device",
};

/** Images a browser can read and draw again (HEIC only Safari can: elsewhere the worker says so, and it is sent as it is). */
const IMAGE_KINDS = new Set(["PNG image", "JPEG image", "WebP image", "AVIF image", "HEIC image", "Bitmap image", "TIFF image", "Image"]);

/** Whether a file can be made smaller, and as what. */
export function squeezable(d: Dropped): Squeezable | null {
  if (d.group === "image") return IMAGE_KINDS.has(d.kind) ? "image" : null;
  if (d.group === "video" || d.group === "audio") return d.group;
  return null;
}

// --- The choices, remembered in this browser ----------------------------------------------------------------------

/** The version each kind's new files start with, whether a file's version is sent with its original too, and whether a
 * photo sent as it is keeps where it was taken. */
export interface Defaults {
  image?: Setting;
  video?: Setting;
  audio?: Setting;
  keep?: boolean;
  keepLocation?: boolean;
}

const STORED = "upload.sizes";
export const readDefaults = (): Defaults => readLocal<Defaults>(STORED);
export const writeDefaults = (d: Defaults) => writeLocal(STORED, d);

/** A setting in a few words: "WebP · quality 80 · 2,560 px at most". */
export function settingWords(kind: Squeezable, s: Setting): string {
  if (s.level === "original") return "as it is";
  const f = [s.start || s.end !== undefined ? `${s.start ?? 0} s to ${s.end === undefined ? "the end" : `${s.end} s`}` : "", s.turn ? `turned ${s.turn}°` : "", s.grey ? "no colours" : "", FORMAT_WORD[s.format ?? ""] ?? ""].filter(Boolean).join(" · ");
  if (kind === "image") return `${f} · quality ${Math.round((s.quality ?? 0.85) * 100)}${s.maxSide ? ` · ${s.maxSide.toLocaleString("en-US")} px at most` : ""}`;
  if (kind === "video") return `${f} · ${s.height ? `${s.height}p` : "its own frame"} · ${((s.kbps ?? 0) / 1000).toFixed(1)} Mbit/s`;
  return `${f} · ${s.kbps} kbit/s${s.mono ? " · one channel" : ""}`;
}

/** What a version's tab says when the admin has not named it. */
export function versionName(s: Setting): string {
  if (s.start !== undefined || s.end !== undefined) return "Trimmed";
  if (s.turn) return "Turned";
  if (s.grey) return "Black and white";
  return LEVEL_LABEL[s.level];
}

/** A setting as a key: two with the same one make the same file. */
export const settingKey = (s: Setting) => JSON.stringify(Object.entries(s).filter(([k, v]) => k !== "level" && v !== undefined).sort(([a], [b]) => (a < b ? -1 : 1)));

/** It changes what the file shows, not only its size: made even when it comes out no smaller. */
export const edits = (s: Setting) => Boolean(s.turn || s.grey || s.start || s.end !== undefined);

// --- The worker's jobs --------------------------------------------------------------------------------------------

/** What the worker makes of a file: an image drawn again, or a video or recording encoded again (only its first
 * ``clip`` seconds, for a sample of what a choice makes). ``must``: made whatever its size comes to. */
export type Job = { must?: boolean } & (
  | { kind: "image"; mime: "image/webp" | "image/jpeg" | "image/avif"; quality: number; maxSide: number; turn?: number; grey?: boolean }
  | { kind: "video"; codec: "avc" | "vp9" | "av1"; height: number; bitrate: number; audioBitrate: number; clip?: number; start?: number; end?: number }
  | { kind: "audio"; codec: "opus" | "aac"; bitrate: number; channels: number; clip?: number; start?: number; end?: number }
);

const IMAGE_MIME = { webp: "image/webp", jpeg: "image/jpeg", avif: "image/avif" } as const;
const VIDEO_CODEC = { h264: "avc", vp9: "vp9", av1: "av1" } as const;

/** The job for a setting that is not ``original``. */
export function jobOf(kind: Squeezable, s: Setting): Job {
  const must = edits(s) || undefined;
  if (kind === "image") return { kind, must, turn: s.turn, grey: s.grey, mime: IMAGE_MIME[(s.format ?? "webp") as keyof typeof IMAGE_MIME] ?? "image/webp", quality: s.quality ?? 0.85, maxSide: s.maxSide ?? 0 };
  if (kind === "video") {
    const codec = VIDEO_CODEC[(s.format ?? "h264") as keyof typeof VIDEO_CODEC] ?? "avc";
    return { kind, must, start: s.start, end: s.end, codec, height: s.height ?? 0, bitrate: (s.kbps ?? 5000) * 1000, audioBitrate: 128_000 };
  }
  return { kind, must, start: s.start, end: s.end, codec: s.format === "aac" ? "aac" : "opus", bitrate: (s.kbps ?? 96) * 1000, channels: s.mono ? 1 : 2 };
}

/** The file's container for what the worker made: its extension and media type. */
export function containerOf(made: { kind: Squeezable; codec?: string; mime?: string }): { ext: string; type: string } {
  if (made.kind === "image") return { ext: made.mime === "image/jpeg" ? "jpg" : (made.mime ?? "image/webp").slice(6), type: made.mime ?? "image/webp" };
  if (made.kind === "video") return made.codec === "vp9" ? { ext: "webm", type: "video/webm" } : { ext: "mp4", type: "video/mp4" };
  return made.codec === "aac" ? { ext: "m4a", type: "audio/mp4" } : { ext: "ogg", type: "audio/ogg" };
}

/** ``name`` with the extension of what it became. */
export const renamed = (name: string, ext: string) => `${name.includes(".") ? name.replace(/\.[^.]+$/, "") : name}.${ext}`;

// --- What it came to ----------------------------------------------------------------------------------------------

/** Making a file smaller: under way, done, left as it was, or not possible here. */
export interface Squeezed {
  state: "working" | "done" | "same" | "failed";
  /** 0 to 1, while working. */
  progress?: number;
  /** Done: the smaller file, its extension (its name is the file's, with it) and type, and the image's size in pixels. */
  blob?: Blob;
  ext?: string;
  type?: string;
  width?: number;
  height?: number;
  /** The smaller image's object URL, to compare before and after. */
  preview?: string;
  /** "WebP · 1,600 × 1,200 · quality 72", or why it is sent as it is. */
  note?: string;
}

/** The bytes a file would send: the smaller one's, once made. */
export const sentSize = (d: Dropped, sq?: Squeezed) => (sq?.state === "done" && sq.blob ? sq.blob.size : d.size);

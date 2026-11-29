// What a card that shows its file says of it: its shape (a picture's own, or one for its kind), what it is in numbers as it
// will be sent ("WebP · 780 × 1,225 · 30 KB"), and how far it got, with the line under it: how far it is made smaller
// or sent, or, made smaller, how big it is now against before.
import { fmtBytes, fmtInt } from "../../../shared/format";
import type { GroupKey, Dropped } from "../read/sniff";
import type { Sent } from "../session";
import { sentSize, type Squeezed } from "../shrink/targets";

/** A tile's shape, width over height, for a file that is not a picture. */
const SHAPE: Record<GroupKey, number> = { image: 4 / 3, video: 16 / 9, audio: 2, document: 0.78, data: 1.45, text: 0.85, archive: 1.2, model: 1.2, other: 1.2 };

/** A tile's shape: a picture's or a video's own (none too thin), else its kind's. */
export function aspectOf(d: Dropped): number {
  const { width, height } = d.media ?? {};
  if ((d.group === "image" || d.group === "video") && width && height) return Math.min(2.4, Math.max(0.5, width / height));
  return SHAPE[d.group];
}

const fact = (d: Dropped, label: string) => d.facts.find(([l]) => l === label)?.[1];

/** What the file is in numbers, as it will be sent: its new format, its size in pixels, its length or pages, its bytes. */
export function measures(d: Dropped, sq?: Squeezed): string {
  const made = sq?.state === "done" && sq.blob ? sq : undefined;
  const parts: string[] = [];
  const format = made?.note?.split(" · ")[0];
  if (format && format.length <= 16) parts.push(format);
  const [w, h] = made?.width && made.height ? [made.width, made.height] : [d.media?.width, d.media?.height];
  if (w && h) parts.push(`${fmtInt(w)} × ${fmtInt(h)}`);
  const length = d.group === "audio" || d.group === "video" ? fact(d, "Duration") : undefined;
  if (length) parts.push(length);
  const count = ([["Pages", "page"], ["Rows", "row"], ["Lines", "line"]] as const).find(([label]) => fact(d, label));
  if (count && !w) {
    const n = fact(d, count[0])!;
    parts.push(`${n} ${count[1]}${n === "1" ? "" : "s"}`);
  }
  parts.push(fmtBytes(sentSize(d, sq)));
  return parts.join(" · ");
}

/** How far the file got, in a few words, and the line under them (0 to 1): its progress, or its new size against before. */
export interface Progress {
  words: string;
  share?: number;
  tone: "plain" | "working" | "sending" | "sent" | "failed";
}

export function progressOf(d: Dropped, sq: Squeezed | undefined, sent: Sent | undefined): Progress {
  if (sent?.state === "failed") return { words: "Not sent", tone: "failed" };
  if (sent?.state === "done") return { words: "Sent", share: 1, tone: "sent" };
  if (sent?.state === "sending") {
    const share = sent.total ? sent.sent / sent.total : 0;
    return { words: sent.note ?? `Sending ${Math.round(share * 100)}%`, share, tone: "sending" };
  }
  if (sq?.state === "working") return { words: `Making it smaller ${Math.round((sq.progress ?? 0) * 100)}%`, share: sq.progress ?? 0, tone: "working" };
  const after = sentSize(d, sq);
  if (after < d.size * 0.995) return { words: `${Math.round((1 - after / d.size) * 100)}% smaller`, share: after / d.size, tone: "plain" };
  return { words: "", tone: "plain" };
}

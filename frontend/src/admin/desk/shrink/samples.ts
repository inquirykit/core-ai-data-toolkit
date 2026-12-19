// Samples of what each size choice makes of one file, for the panel to show side by side before one is chosen: an
// image made whole (it is quick), a video or a recording only its first seconds, its whole size reckoned from them.
// Made on the shared queue (queue.ts) under keys of their own, stopped when the panel closes, and kept for the file
// while the page is open, so the panel opened again shows them at once.
import { useEffect, useReducer } from "react";
import type { Dropped } from "../read/sniff";
import { SETTLE_MS, shrinkQueue } from "./queue";
import { jobOf, type Setting, type Squeezable } from "./targets";

/** How a choice's sample went, and, made, what it came to. */
export interface Sample {
  state: "working" | "done" | "same" | "failed";
  progress?: number;
  /** The sample itself: the whole image, or the first seconds of a video or recording. */
  blob?: Blob;
  width?: number;
  height?: number;
  /** The whole file's bytes at this choice: an image's own, reckoned from the first seconds for the rest. */
  bytes?: number;
  /** Reckoned from the first seconds, not made whole. */
  reckoned?: boolean;
  /** "WebP · 1,600 × 1,200 · quality 72", or why it would be sent as it is. */
  note?: string;
}

/** How many seconds of a video or a recording a sample is. */
export const CLIP_SECONDS = 4;

const kept = new WeakMap<File, Map<string, Sample>>();

/** A choice as the key its sample is kept under: the whole of it, to be read back. */
export const sampleKey = (s: Setting) => JSON.stringify(s);

/** The samples of ``settings`` (but ``original``) for a file, by sampleKey; made while the caller is shown. */
export function useSamples(d: Dropped, kind: Squeezable | null, settings: Setting[]): ReadonlyMap<string, Sample> {
  const keys = settings.filter((s) => s.level !== "original").map(sampleKey);
  const wanted = keys.join("\n");
  const [, redraw] = useReducer((n: number) => n + 1, 0);
  useEffect(() => {
    if (!kind || !d.ready || !wanted) return;
    let samples = kept.get(d.file);
    if (!samples) kept.set(d.file, (samples = new Map()));
    const queue = shrinkQueue();
    const started: string[] = [];
    // Started once the choices settle, as the files to send are (queue.ts): a slider dragged across its range makes
    // one sample, not one per step.
    const settle = setTimeout(() => {
      for (const key of wanted.split("\n")) {
        const was = samples.get(key);
        if (was && was.state !== "working") continue;
        const job = jobOf(kind, JSON.parse(key) as Setting);
        if (job.kind !== "image") job.clip = CLIP_SECONDS;
        const name = `sample:${d.id}:${key}`;
        started.push(name);
        samples.set(key, { state: "working", progress: 0 });
        void queue
          .run(name, d.file, job, (progress) => {
            samples.set(key, { state: "working", progress });
            redraw();
          })
          .then((o) => {
            // Stopped, it stays working, so the next time it is wanted it is made again.
            if ("stopped" in o) return;
            if ("same" in o) samples.set(key, { state: "same", note: o.same });
            else if ("failed" in o) samples.set(key, { state: "failed", note: o.failed });
            else {
              const share = o.done.share ?? 1;
              const { blob, width, height, note } = o.done;
              samples.set(key, { state: "done", blob, width, height, note, bytes: Math.round(blob.size / share), reckoned: share < 1 });
            }
            redraw();
          });
      }
      redraw();
    }, SETTLE_MS);
    // Closed before they are made: they stop, and are made again next time.
    return () => {
      clearTimeout(settle);
      started.forEach((name) => queue.stop(name));
    };
  }, [d.file, d.id, d.ready, kind, wanted]);
  const samples = kept.get(d.file);
  return new Map(keys.flatMap((k) => (samples?.has(k) ? [[k, samples.get(k)!] as const] : [])));
}

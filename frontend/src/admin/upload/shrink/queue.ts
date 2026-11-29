// Making files smaller without holding up the page. Jobs go to one worker (shrink.worker.ts, started with the first
// job, the only code that loads Mediabunny): one video or recording at a time, as encoding one takes the machine's
// encoder, and two images beside it. A file's job is stopped when its choice changes or the file leaves the board;
// useShrink keeps each file's result as what applies to it says.
import { useCallback, useEffect, useRef, useState } from "react";
import type { Dropped } from "../read/sniff";
import { containerOf, jobOf, renamed, settingOf, squeezable, type Defaults, type Job, type Setting, type Squeezable, type Squeezed } from "./targets";

/** What the worker made: the smaller file, what it is, and its few words. */
export interface Made {
  blob: Blob;
  kind: Squeezable;
  /** A video's or a recording's codec, as Mediabunny names it. */
  codec?: string;
  /** An image's type. */
  mime?: string;
  width?: number;
  height?: number;
  note: string;
}

export type ToWorker = { id: number; file: File; job: Job } | { id: number; cancel: true } | { id: number; probe: true };
export type FromWorker =
  | { id: number; progress: number }
  | { id: number; done: Made }
  | { id: number; same: string }
  | { id: number; failed: string }
  | { id: number; formats: Record<string, boolean> };
/** How a job ended: made smaller, left as it was (why), not possible here (why), or stopped. */
export type Outcome = { done: Made } | { same: string } | { failed: string } | { stopped: true };

/** What the queue needs of a worker: a test stands in for it. */
export interface WorkerLike {
  postMessage(message: ToWorker): void;
  onmessage: ((e: MessageEvent<FromWorker>) => void) | null;
  onerror: ((e: Event) => void) | null;
  terminate(): void;
}

type Lane = "image" | "media";
/** How many jobs of each lane run at once. */
const LANES: Record<Lane, number> = { image: 2, media: 1 };

interface Queued {
  key: string;
  id: number;
  file: File;
  job: Job;
  lane: Lane;
  onProgress?: (share: number) => void;
  resolve: (o: Outcome) => void;
}

export class ShrinkQueue {
  private worker: WorkerLike | null = null;
  private next = 0;
  private waiting: Queued[] = [];
  private running = new Map<number, Queued>();
  private byKey = new Map<string, Queued>();
  private probes = new Map<number, (formats: Record<string, boolean>) => void>();

  constructor(private readonly makeWorker: () => WorkerLike) {}

  /** Make ``file`` smaller as ``job`` says, under ``key`` (a file's id): a job already under it is stopped first. */
  run(key: string, file: File, job: Job, onProgress?: (share: number) => void): Promise<Outcome> {
    this.stop(key);
    return new Promise((resolve) => {
      const q: Queued = { key, id: ++this.next, file, job, lane: job.kind === "image" ? "image" : "media", onProgress, resolve };
      this.byKey.set(key, q);
      this.waiting.push(q);
      this.pump();
    });
  }

  /** Stop the job under ``key``, waiting or running: it answers ``stopped``. */
  stop(key: string): void {
    const q = this.byKey.get(key);
    if (!q) return;
    this.byKey.delete(key);
    this.waiting = this.waiting.filter((w) => w !== q);
    if (this.running.delete(q.id)) this.ensure().postMessage({ id: q.id, cancel: true });
    q.resolve({ stopped: true });
    this.pump();
  }

  /** The formats this browser can make: images by trying one, videos and recordings by asking its encoders. */
  probe(): Promise<Record<string, boolean>> {
    const id = ++this.next;
    return new Promise((resolve) => {
      this.probes.set(id, resolve);
      this.ensure().postMessage({ id, probe: true });
    });
  }

  /** Stop every job and the worker. */
  close(): void {
    for (const key of [...this.byKey.keys()]) this.stop(key);
    this.worker?.terminate();
    this.worker = null;
  }

  private ensure(): WorkerLike {
    if (!this.worker) {
      this.worker = this.makeWorker();
      this.worker.onmessage = (e) => this.answer(e.data);
      this.worker.onerror = () => this.died();
    }
    return this.worker;
  }

  /** The worker stopped (out of memory, say): its jobs fail, and the next job starts another. */
  private died(): void {
    this.worker?.terminate();
    this.worker = null;
    for (const q of [...this.running.values()]) {
      this.running.delete(q.id);
      this.byKey.delete(q.key);
      q.resolve({ failed: "The encoder stopped (too large for this browser's memory?), so it is sent as it is" });
    }
    for (const [id, resolve] of this.probes) {
      resolve({});
      this.probes.delete(id);
    }
    this.pump();
  }

  private pump(): void {
    for (const lane of ["image", "media"] as const) {
      let busy = [...this.running.values()].filter((q) => q.lane === lane).length;
      for (const q of this.waiting.filter((w) => w.lane === lane)) {
        if (busy >= LANES[lane]) break;
        this.waiting = this.waiting.filter((w) => w !== q);
        this.running.set(q.id, q);
        busy++;
        this.ensure().postMessage({ id: q.id, file: q.file, job: q.job });
      }
    }
  }

  private answer(m: FromWorker): void {
    if ("formats" in m) {
      this.probes.get(m.id)?.(m.formats);
      this.probes.delete(m.id);
      return;
    }
    // A job stopped meanwhile: what it still says is not heard.
    const q = this.running.get(m.id);
    if (!q) return;
    if ("progress" in m) return q.onProgress?.(m.progress);
    this.running.delete(m.id);
    this.byKey.delete(q.key);
    q.resolve("done" in m ? { done: m.done } : "same" in m ? { same: m.same } : { failed: m.failed });
    this.pump();
  }
}

/** How long the choices must stay as they are before files are made smaller again. */
const SETTLE_MS = 250;

let shared: ShrinkQueue | null = null;

/** The page's one queue; its worker starts with the first job or probe. */
export function shrinkQueue(): ShrinkQueue {
  shared ??= new ShrinkQueue(() => new Worker(new URL("./shrink.worker.ts", import.meta.url), { type: "module" }) as unknown as WorkerLike);
  return shared;
}

/**
 * Each file's result, as what applies to it says (its own size, else its kind's: ``defaults``, ``sizes``): made
 * again when that changes, stopped when the file leaves. ``onDone`` is told of each file made smaller.
 */
export function useShrink(files: Dropped[], defaults: Defaults, sizes: ReadonlyMap<string, Setting>, onDone?: (id: string) => void): ReadonlyMap<string, Squeezed> {
  const [results, setResults] = useState<ReadonlyMap<string, Squeezed>>(new Map());
  // A file's id to the choice it was last made with.
  const ran = useRef(new Map<string, string>());
  const urls = useRef(new Map<string, string>());
  const doneRef = useRef(onDone);
  doneRef.current = onDone;

  const put = useCallback((id: string, r: Squeezed | null) => {
    const old = urls.current.get(id);
    if (old && old !== r?.preview) URL.revokeObjectURL(old);
    if (r?.preview) urls.current.set(id, r.preview);
    else urls.current.delete(id);
    setResults((prev) => {
      const next = new Map(prev);
      if (r) next.set(id, r);
      else next.delete(id);
      return next;
    });
  }, []);

  // Acted on once the choices settle: a quality slider dragged across its range starts one job per file, not one per step.
  useEffect(() => {
    // Meanwhile a file whose choice changed shows as being made smaller, so it is not sent as it was.
    for (const d of files) {
      const kind = squeezable(d);
      if (!kind || !d.ready) continue;
      const s = settingOf(defaults, sizes, d);
      if (s.level !== "original" && ran.current.get(d.id) !== JSON.stringify(s)) put(d.id, { state: "working", progress: 0 });
    }
    const settle = setTimeout(() => {
      const queue = shrinkQueue();
      const present = new Set(files.map((d) => d.id));
      for (const id of [...ran.current.keys()]) {
        if (present.has(id)) continue;
        ran.current.delete(id);
        queue.stop(id);
        put(id, null);
      }
      for (const d of files) {
        const kind = squeezable(d);
        if (!kind || !d.ready) continue;
        const s = settingOf(defaults, sizes, d);
        const key = JSON.stringify(s);
        if (ran.current.get(d.id) === key) continue;
        const first = !ran.current.has(d.id);
        ran.current.set(d.id, key);
        if (s.level === "original") {
          queue.stop(d.id);
          if (!first) put(d.id, null);
          continue;
        }
        put(d.id, { state: "working", progress: 0 });
        void queue
          .run(d.id, d.file, jobOf(kind, s), (progress) => {
            if (ran.current.get(d.id) === key) put(d.id, { state: "working", progress });
          })
          .then((o) => {
            if ("stopped" in o || ran.current.get(d.id) !== key) return;
            if ("same" in o) return put(d.id, { state: "same", note: o.same });
            if ("failed" in o) return put(d.id, { state: "failed", note: o.failed });
            const { blob, width, height, note } = o.done;
            const { ext, type } = containerOf(o.done);
            put(d.id, { state: "done", blob, name: renamed(d.name, ext), type, width, height, note, preview: kind === "image" ? URL.createObjectURL(blob) : undefined });
            doneRef.current?.(d.id);
          });
      }
    }, SETTLE_MS);
    return () => clearTimeout(settle);
  }, [files, defaults, sizes, put]);

  // Leaving the page stops its jobs; what was made goes with it.
  useEffect(
    () => () => {
      for (const id of ran.current.keys()) shrinkQueue().stop(id);
      ran.current.clear();
      for (const url of urls.current.values()) URL.revokeObjectURL(url);
      urls.current.clear();
    },
    [],
  );
  return results;
}

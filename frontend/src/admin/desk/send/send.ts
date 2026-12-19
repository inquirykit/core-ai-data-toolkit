// Sending what the board settled: each file to its place, two at a time, telling how far it got. A file for a bucket
// goes up as it is, or made smaller, saying what it was made from (with the original beside it when that was asked
// for); a photo's original goes without where it was taken, unless that is kept, and so says what it was made from too; rows go to their table's import, which makes the table when it is new, and are followed until they are in; a
// new bucket is made before its first file. A failure is that file's alone and the others go on, but for being signed
// out, which stops them all. Only a file the service failed to keep (a 5xx) is sent again by itself: a connection
// lost may have kept it, and an import may have been queued, so those wait for the admin, who sees on the board
// whether the file is there. A part that went up (the original beside a smaller copy) is not sent again.
import { ApiError, AuthError, type ApiClient } from "../../../shared/api";
import { fmtInt } from "../../../shared/format";
import type { Dropped } from "../read/sniff";
import type { Place, Plan } from "../route/rules";
import type { Sent } from "../session";
import { renamed, type Squeezed } from "../shrink/targets";

/** What sending needs of the page's client: a test stands in for it. */
export type Sender = Pick<ApiClient, "upload" | "post" | "get">;

/** The parts of a file that go up: itself, and a smaller copy. */
export type Part = "original" | "smaller";

export interface Sending {
  client: Sender;
  plan: Plan;
  /** What making each file smaller came to. */
  shrunk: ReadonlyMap<string, Squeezed>;
  /** Whether a file made smaller goes with its original. */
  keep(d: Dropped): boolean;
  /** A photo without where it was taken, as its original goes up; null to send it as it is. */
  unlocated?(d: Dropped): Promise<Blob | null>;
  /** Told of each step of each file. */
  report(id: string, sent: Sent): void;
  /** The parts of each file that are in, kept from one try to the next. */
  parts: Map<string, Set<Part>>;
  signal?: AbortSignal;
  /** Waits before a try again or a look at an import: a test does not wait. */
  pause?(ms: number): Promise<void>;
}

/** How many files go up at once. */
const AT_ONCE = 2;
/** The waits before sending a file again that the service failed to keep. */
const AGAIN = [1000, 3000];
/** How often, and how long, an import is followed until its rows are in; past that it goes on in the queue. */
const LOOK_MS = 1000;
const FOLLOW_MS = 10 * 60 * 1000;

/** POST .../_import's name for a kind of rows. */
const FORMAT: Record<string, "csv" | "tsv" | "jsonl" | "json"> = { "CSV table": "csv", "TSV table": "tsv", "JSON Lines": "jsonl", JSON: "json" };
const ROWS_TYPE = { csv: "text/csv", tsv: "text/tab-separated-values", jsonl: "application/jsonl", json: "application/json" };

/** What a failure says, in a few words. */
const why = (e: unknown) => (e instanceof Error ? e.message : String(e));
/** The service failed to keep it (a 5xx): nothing of it stayed, so it can go again. */
const unkept = (e: unknown) => e instanceof ApiError && e.status >= 500;

/** Send every file that goes somewhere and is not in yet; resolves once each has its outcome. */
export async function sendAll(files: Dropped[], sending: Sending, done: ReadonlySet<string> = new Set()): Promise<void> {
  const { plan, report, signal } = sending;
  const place = (d: Dropped) => plan.places.find((p) => p.id === plan.routes.get(d.id)?.place);
  const todo = files.filter((d) => !done.has(d.id) && place(d));
  for (const d of todo) report(d.id, { state: "waiting" });

  // A new bucket is made once, before the first of its files; a bucket made already (an earlier try) is fine.
  const made = new Map<string, Promise<void>>();
  const make = (p: Place) => {
    let m = made.get(p.id);
    if (!m) {
      m = sending.client
        .post("/db/{workspace}", { params: { path: { workspace: p.workspace } }, body: { name: p.name, bucket: true } })
        .then(
          () => undefined,
          (e: unknown) => {
            if (!(e instanceof ApiError && e.status === 409)) throw e;
          },
        );
      made.set(p.id, m);
    }
    return m;
  };

  let signedOut = false;
  const queue = [...todo];
  const worker = async () => {
    for (let d = queue.shift(); d; d = queue.shift()) {
      if (signedOut || signal?.aborted) {
        report(d.id, { state: "failed", why: signedOut ? "Not sent: signed out" : "Not sent: stopped" });
        continue;
      }
      try {
        const p = place(d)!;
        const { note, file_id } = await one(d, p, sending, make);
        report(d.id, { state: "done", note, at: { workspace: p.workspace, name: p.name, file_id } });
      } catch (e) {
        if (e instanceof AuthError) signedOut = true;
        report(d.id, { state: "failed", why: e instanceof DOMException && e.name === "AbortError" ? "Not sent: stopped" : why(e) });
      }
    }
  };
  await Promise.all(Array.from({ length: Math.min(AT_ONCE, todo.length) }, worker));
}

/** One file to its place: what it came to, in a few words, and the file in its bucket (the version, over its original). */
async function one(d: Dropped, p: Place, sending: Sending, make: (p: Place) => Promise<void>): Promise<{ note: string; file_id: string | null }> {
  const { client, report, signal } = sending;
  const pause = sending.pause ?? ((ms: number) => new Promise<void>((r) => setTimeout(r, ms)));
  const tried = async <T>(go: () => Promise<T>): Promise<T> => {
    for (let n = 0; ; n++) {
      try {
        return await go();
      } catch (e) {
        if (n >= AGAIN.length || !unkept(e) || signal?.aborted) throw e;
        await pause(AGAIN[n]);
      }
    }
  };

  if (p.kind === "table" || p.kind === "new-table") {
    const total = d.size;
    // Never sent again by itself: the service may have queued it, and its rows would go in twice.
    const task = await client.upload("/db/{workspace}/{table}/_import", {
      params: { path: { workspace: p.workspace, table: p.name }, query: { _format: FORMAT[d.kind] } },
      file: d.file,
      contentType: ROWS_TYPE[FORMAT[d.kind]],
      onProgress: (sent) => report(d.id, { state: "sending", sent, total }),
      signal,
    });
    report(d.id, { state: "sending", sent: total, total, note: "Adding its rows…" });
    return { note: await followed(task.id, p, sending, pause), file_id: null };
  }

  if (p.kind === "new-bucket") await make(p);
  const path = { workspace: p.workspace, bucket: p.name };
  const parts = sending.parts.get(d.id) ?? new Set<Part>();
  sending.parts.set(d.id, parts);
  const sq = sending.shrunk.get(d.id);
  const smaller = sq?.state === "done" && sq.blob ? sq : null;
  const original = (!smaller || sending.keep(d)) && !parts.has("original");
  const bare = original ? ((await sending.unlocated?.(d)) ?? null) : null;
  const first = bare ?? d.file;
  const total = (original ? first.size : 0) + (smaller?.blob?.size ?? 0);
  // What it was made from goes with a file made from another, when its hash was read; its own fields with each part.
  const was = d.sha256 ? { original_sha256: d.sha256, original_size: d.size } : {};
  const own = d.fields ? { fields: JSON.stringify(d.fields) } : {};
  let before = 0;
  let file_id: string | null = null;
  if (original) {
    ({ id: file_id } = await tried(() =>
      client.upload("/db/{workspace}/{bucket}/_files", {
        params: { path, query: { name: d.name, ...(bare && was), ...own } },
        file: first,
        contentType: d.file.type || "application/octet-stream",
        onProgress: (sent) => report(d.id, { state: "sending", sent, total }),
        signal,
      }),
    ));
    parts.add("original");
    before = first.size;
  }
  if (smaller) {
    ({ id: file_id } = await tried(() =>
      client.upload("/db/{workspace}/{bucket}/_files", {
        params: { path, query: { name: smaller.ext ? renamed(d.name, smaller.ext) : d.name, ...was, ...own } },
        file: smaller.blob!,
        contentType: smaller.type,
        onProgress: (sent) => report(d.id, { state: "sending", sent: before + sent, total }),
        signal,
      }),
    ));
    parts.add("smaller");
    return { note: parts.has("original") ? "Sent this version, with its original" : "Sent this version", file_id };
  }
  return { note: bare ? "Sent without where it was taken" : "Sent", file_id };
}

/** An import followed in the queue until its rows are in: how many were added, or why it failed. */
async function followed(id: string, p: Place, sending: Sending, pause: (ms: number) => Promise<void>): Promise<string> {
  const until = Date.now() + FOLLOW_MS;
  const ongoing = "Its rows are being added: the queue shows how it goes";
  for (;;) {
    if (sending.signal?.aborted) return ongoing;
    const page = await sending.client.get("/queue", { params: { query: { kind: "import", ref: `${p.workspace}/${p.name}`, limit: 20 } } });
    const task = page.tasks.find((t) => t.id === id);
    if (!task || Date.now() > until) return ongoing;
    if (task.status === "failed" || task.status === "cancelled") throw new Error(task.error ?? `The import was ${task.status}`);
    if (task.status === "succeeded") {
      const r = (task.result ?? {}) as { written?: number; skipped?: number; errors?: string[] };
      const added = `${fmtInt(r.written ?? 0)} ${r.written === 1 ? "row" : "rows"} ${p.kind === "new-table" ? "in the new table" : "added"}`;
      if (!r.skipped) return added;
      return `${added}, ${fmtInt(r.skipped)} skipped${r.errors?.[0] ? `: ${r.errors[0]}` : ""}`;
    }
    await pause(LOOK_MS);
  }
}

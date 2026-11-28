// Sending what the board settled: each file to its place, two at a time, telling how far it got. A file for a bucket
// goes up as it is, or made smaller, saying what it was made from (with the original beside it when that was asked
// for); rows go to their table's import, which makes the table when it is new; a new bucket is made before its first
// file. A failure is that file's alone and the others go on, but for being signed out, which stops them all; a
// failure of the network or the service is tried again twice, a refusal is not.
import { ApiError, AuthError, type ApiClient } from "../../../shared/api";
import type { Dropped } from "../read/sniff";
import type { Place, Plan } from "../route/rules";
import type { Sent } from "../session";
import type { Squeezed } from "../shrink/targets";

/** What sending needs of the page's client: a test stands in for it. */
export type Sender = Pick<ApiClient, "upload" | "post">;

export interface Sending {
  client: Sender;
  plan: Plan;
  /** What making each file smaller came to. */
  shrunk: ReadonlyMap<string, Squeezed>;
  /** Whether a file made smaller goes with its original. */
  keep(d: Dropped): boolean;
  /** Told of each step of each file. */
  report(id: string, sent: Sent): void;
  signal?: AbortSignal;
  /** Waits before a try again: a test does not wait. */
  pause?(ms: number): Promise<void>;
}

/** How many files go up at once. */
const AT_ONCE = 2;
/** The waits before trying a file again. */
const AGAIN = [1000, 3000];

/** POST .../_import's name for a kind of rows. */
const FORMAT: Record<string, "csv" | "tsv" | "jsonl" | "json"> = { "CSV table": "csv", "TSV table": "tsv", "JSON Lines": "jsonl", JSON: "json" };
const ROWS_TYPE = { csv: "text/csv", tsv: "text/tab-separated-values", jsonl: "application/jsonl", json: "application/json" };

/** What a failure says, in a few words. */
const why = (e: unknown) => (e instanceof Error ? e.message : String(e));
/** Worth trying again: the network or the service failed, not a refusal of the file. */
const passing = (e: unknown) => e instanceof ApiError && (e.status === 0 || e.status >= 500);

/** Send every file that goes somewhere and is not in yet; resolves once each has its outcome. */
export async function sendAll(files: Dropped[], sending: Sending, done: ReadonlySet<string> = new Set()): Promise<void> {
  const { plan, report, signal } = sending;
  const place = (d: Dropped) => plan.places.find((p) => p.id === plan.routes.get(d.id)?.place);
  const todo = files.filter((d) => !done.has(d.id) && place(d) && place(d)!.kind !== "out");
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
        const note = await one(d, place(d)!, sending, make);
        report(d.id, { state: "done", note });
      } catch (e) {
        if (e instanceof AuthError) signedOut = true;
        report(d.id, { state: "failed", why: e instanceof DOMException && e.name === "AbortError" ? "Not sent: stopped" : why(e) });
      }
    }
  };
  await Promise.all(Array.from({ length: Math.min(AT_ONCE, todo.length) }, worker));
}

/** One file to its place: what it came to, in a few words. */
async function one(d: Dropped, p: Place, sending: Sending, make: (p: Place) => Promise<void>): Promise<string> {
  const { client, report, signal } = sending;
  const pause = sending.pause ?? ((ms: number) => new Promise<void>((r) => setTimeout(r, ms)));
  // Each try tells its bytes over the whole of what this file sends (the original and the smaller one, when both go).
  const tried = async <T>(go: () => Promise<T>): Promise<T> => {
    for (let n = 0; ; n++) {
      try {
        return await go();
      } catch (e) {
        if (n >= AGAIN.length || !passing(e) || signal?.aborted) throw e;
        await pause(AGAIN[n]);
      }
    }
  };

  if (p.kind === "table" || p.kind === "new-table") {
    const total = d.size;
    await tried(() =>
      client.upload("/db/{workspace}/{table}/_import", {
        params: { path: { workspace: p.workspace, table: p.name }, query: { _format: FORMAT[d.kind] } },
        file: d.file,
        contentType: ROWS_TYPE[FORMAT[d.kind]],
        onProgress: (sent) => report(d.id, { state: "sending", sent, total }),
        signal,
      }),
    );
    return p.kind === "new-table" ? "The table is made from its rows" : "Its rows are being added";
  }

  if (p.kind === "new-bucket") await make(p);
  const path = { workspace: p.workspace, bucket: p.name };
  const sq = sending.shrunk.get(d.id);
  const smaller = sq?.state === "done" && sq.blob ? sq : null;
  const original = !smaller || sending.keep(d);
  const total = (original ? d.size : 0) + (smaller?.blob?.size ?? 0);
  let before = 0;
  if (original) {
    await tried(() =>
      client.upload("/db/{workspace}/{bucket}/_files", {
        params: { path, query: { name: d.name } },
        file: d.file,
        contentType: d.file.type || "application/octet-stream",
        onProgress: (sent) => report(d.id, { state: "sending", sent, total }),
        signal,
      }),
    );
    before = d.size;
  }
  if (smaller) {
    // What it was made from goes with it, when its hash was read (a file too large to hash goes without).
    const was = d.sha256 ? { original_sha256: d.sha256, original_size: d.size } : {};
    await tried(() =>
      client.upload("/db/{workspace}/{bucket}/_files", {
        params: { path, query: { name: smaller.name ?? d.name, ...was } },
        file: smaller.blob!,
        contentType: smaller.type,
        onProgress: (sent) => report(d.id, { state: "sending", sent: before + sent, total }),
        signal,
      }),
    );
    return original ? "Sent smaller, with its original" : "Sent smaller";
  }
  return "Sent";
}

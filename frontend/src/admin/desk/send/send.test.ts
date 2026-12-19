import { describe, expect, it } from "vitest";
import { ApiError, AuthError } from "../../../shared/api";
import type { Dropped } from "../read/sniff";
import type { Place, Plan } from "../route/rules";
import type { Sent } from "../session";
import type { Squeezed } from "../shrink/targets";
import { sendAll, type Part, type Sender } from "./send";

const file = (id: string, over: Partial<Dropped> = {}): Dropped => ({ id, file: new File(["0123456789"], id, { type: "image/png" }), name: id, ext: "", size: 10, group: "image", kind: "PNG image", told: "signature", facts: [], ready: true, sha256: `sha-${id}`, ...over });
const place = (kind: Place["kind"], workspace: string, name: string): Place => ({ id: `${kind}:${workspace}/${name}`, kind, workspace, name });

function planOf(routes: [string, Place][]): Plan {
  return { places: [...new Map(routes.map(([, p]) => [p.id, p])).values()], routes: new Map(routes.map(([id, p]) => [id, { place: p.id, why: "" }])) };
}

/** A client that keeps what it was asked and answers as ``answer`` says; the queue says each import ran as ``task`` says. */
function client(answer: (path: string, query: Record<string, unknown>) => unknown = () => ({ id: "t1" }), task: Record<string, unknown> = { status: "succeeded", result: { written: 40, skipped: 0, errors: [] } }) {
  const calls: string[] = [];
  const sender: Sender = {
    get: (async (path: string, init: { params: { query: Record<string, unknown> } }) => {
      calls.push(`get ${path} ${JSON.stringify(init.params.query)}`);
      return { tasks: [{ id: "t1", error: null, ...task }] };
    }) as Sender["get"],
    upload: (async (path: string, s: { params: { path: Record<string, string>; query: Record<string, unknown> }; file: Blob; contentType?: string; onProgress?: (a: number, b: number) => void }) => {
      calls.push(`upload ${path.replace(/\{(\w+)\}/g, (_, k: string) => s.params.path[k])} ${JSON.stringify(s.params.query)} ${s.file.size}B ${s.contentType}`);
      s.onProgress?.(s.file.size, s.file.size);
      const a = answer(path, s.params.query);
      if (a instanceof Error) throw a;
      return a;
    }) as Sender["upload"],
    post: (async (path: string, init: { params: { path: { workspace: string } }; body: { name: string } }) => {
      calls.push(`post ${path.replace("{workspace}", init.params.path.workspace)} ${init.body.name}`);
      const a = answer(path, {});
      if (a instanceof Error) throw a;
      return a;
    }) as Sender["post"],
  };
  return { sender, calls };
}

async function send(files: Dropped[], plan: Plan, sender: Sender, extra: { shrunk?: Map<string, Squeezed>; keep?: boolean; done?: Set<string>; parts?: Map<string, Set<Part>>; bare?: Blob } = {}) {
  const outcomes = new Map<string, Sent>();
  const unlocated = async () => extra.bare ?? null;
  const sending = { client: sender, plan, shrunk: extra.shrunk ?? new Map(), keep: () => extra.keep ?? false, unlocated, report: (id: string, s: Sent) => outcomes.set(id, s), parts: extra.parts ?? new Map(), pause: async () => {} };
  await sendAll(files, sending, extra.done);
  return outcomes;
}

describe("sendAll", () => {
  it("sends a file to its bucket as it is, and not one that is in already", async () => {
    const { sender, calls } = client();
    const inbox = place("bucket", "demo", "inbox");
    const out = await send([file("a.png"), file("c.png")], planOf([["a.png", inbox], ["c.png", inbox]]), sender, { done: new Set(["c.png"]) });
    expect(calls).toEqual(['upload /db/demo/inbox/_files {"name":"a.png"} 10B image/png']);
    expect(out.get("a.png")).toEqual({ state: "done", note: "Sent", at: { workspace: "demo", name: "inbox", file_id: "t1" } });
    expect(out.has("c.png")).toBe(false);
  });

  it("sends a file's own fields with it", async () => {
    const { sender, calls } = client();
    await send([file("a.png", { fields: { label: "cat" } })], planOf([["a.png", place("bucket", "demo", "inbox")]]), sender);
    expect(calls).toEqual(['upload /db/demo/inbox/_files {"name":"a.png","fields":"{\\"label\\":\\"cat\\"}"} 10B image/png']);
  });

  it("sends a photo without where it was taken, saying the file it was made from", async () => {
    const { sender, calls } = client();
    const out = await send([file("a.png")], planOf([["a.png", place("bucket", "demo", "inbox")]]), sender, { bare: new Blob(["0123456"]) });
    expect(calls).toEqual(['upload /db/demo/inbox/_files {"name":"a.png","original_sha256":"sha-a.png","original_size":10} 7B image/png']);
    expect(out.get("a.png")).toMatchObject({ state: "done", note: "Sent without where it was taken" });
  });

  it("sends a smaller file with what it was made from, and its original first when that is kept", async () => {
    const shrunk = new Map<string, Squeezed>([["a.png", { state: "done", blob: new Blob(["abc"]), ext: "webp", type: "image/webp" }]]);
    const plan = planOf([["a.png", place("bucket", "demo", "inbox")]]);
    const alone = client();
    expect((await send([file("a.png")], plan, alone.sender, { shrunk })).get("a.png")).toMatchObject({ state: "done", note: "Sent this version" });
    expect(alone.calls).toEqual(['upload /db/demo/inbox/_files {"name":"a.webp","original_sha256":"sha-a.png","original_size":10} 3B image/webp']);
    const both = client();
    await send([file("a.png")], plan, both.sender, { shrunk, keep: true });
    expect(both.calls).toEqual([
      'upload /db/demo/inbox/_files {"name":"a.png"} 10B image/png',
      'upload /db/demo/inbox/_files {"name":"a.webp","original_sha256":"sha-a.png","original_size":10} 3B image/webp',
    ]);
    // Renamed after it was made smaller: both go up under the new name.
    const renamed = client();
    await send([file("a.png", { name: "beach.png" })], plan, renamed.sender, { shrunk, keep: true });
    expect(renamed.calls.map((c) => c.split(" ")[2])).toEqual(['{"name":"beach.png"}', '{"name":"beach.webp","original_sha256":"sha-a.png","original_size":10}']);
  });

  it("imports rows into their table as their format, and follows the import until they are in", async () => {
    const { sender, calls } = client();
    const rows = (id: string, kind: string) => file(id, { group: "data", kind });
    const out = await send([rows("may.csv", "CSV table")], planOf([["may.csv", place("table", "crm", "customers")]]), sender);
    expect(calls).toEqual(['upload /db/crm/customers/_import {"_format":"csv"} 10B text/csv', 'get /queue {"kind":"import","ref":"crm/customers","limit":20}']);
    expect(out.get("may.csv")).toMatchObject({ state: "done", note: "40 rows added" });

    const skipped = client(undefined, { status: "succeeded", result: { written: 3, skipped: 1, errors: ["line 4: price: not a number"] } });
    expect((await send([rows("ev.jsonl", "JSON Lines")], planOf([["ev.jsonl", place("new-table", "default", "ev")]]), skipped.sender)).get("ev.jsonl")).toMatchObject({
      state: "done",
      note: "3 rows in the new table, 1 skipped: line 4: price: not a number",
    });
    const failed = client(undefined, { status: "failed", error: "Two columns are the field name" });
    expect((await send([rows("a.csv", "CSV table")], planOf([["a.csv", place("table", "crm", "customers")]]), failed.sender)).get("a.csv")).toEqual({ state: "failed", why: "Two columns are the field name" });
  });

  it("never sends an import again by itself, nor a file whose connection was lost: either may be in", async () => {
    const inbox = place("bucket", "demo", "inbox");
    const lost = client(() => new ApiError("The connection was lost", 0));
    await send([file("a.png")], planOf([["a.png", inbox]]), lost.sender);
    expect(lost.calls).toHaveLength(1);
    const busy = client(() => new ApiError("Bad gateway", 502));
    await send([file("a.csv", { group: "data", kind: "CSV table" })], planOf([["a.csv", place("table", "crm", "customers")]]), busy.sender);
    expect(busy.calls).toHaveLength(1);
  });

  it("does not send the original again when only its smaller copy failed", async () => {
    let refuse = true;
    const { sender, calls } = client((_, q) => (q.name === "a.webp" && refuse ? new ApiError("The file is larger than MAX_FILE_BYTES", 413) : { id: "f" }));
    const shrunk = new Map<string, Squeezed>([["a.png", { state: "done", blob: new Blob(["abc"]), ext: "webp", type: "image/webp" }]]);
    const plan = planOf([["a.png", place("bucket", "demo", "inbox")]]);
    const parts = new Map<string, Set<Part>>();
    expect((await send([file("a.png")], plan, sender, { shrunk, keep: true, parts })).get("a.png")?.state).toBe("failed");
    refuse = false;
    expect((await send([file("a.png")], plan, sender, { shrunk, keep: true, parts })).get("a.png")).toMatchObject({ state: "done", note: "Sent this version, with its original" });
    expect(calls.filter((c) => c.includes('"name":"a.png"'))).toHaveLength(1);
  });

  it("makes a new bucket once, before its files, and takes one already made", async () => {
    const { sender, calls } = client((path) => (path === "/db/{workspace}" ? new ApiError("exists", 409) : {}));
    const fresh = place("new-bucket", "default", "scans");
    await send([file("a.png"), file("b.png")], planOf([["a.png", fresh], ["b.png", fresh]]), sender);
    expect(calls.filter((c) => c.startsWith("post"))).toEqual(["post /db/default scans"]);
    expect(calls.filter((c) => c.startsWith("upload"))).toHaveLength(2);
  });

  it("sends again a file the service failed to keep, not a refused one; a failure is the file's alone; signed out stops the rest", async () => {
    let tries = 0;
    const { sender } = client((_, q) => {
      if (q.name === "flaky.png") return ++tries < 3 ? new ApiError("Bad gateway", 502) : {};
      if (q.name === "big.png") return new ApiError("The file is larger than MAX_FILE_BYTES", 413);
      return {};
    });
    const inbox = place("bucket", "demo", "inbox");
    const out = await send([file("flaky.png"), file("big.png"), file("ok.png")], planOf([["flaky.png", inbox], ["big.png", inbox], ["ok.png", inbox]]), sender);
    expect([tries, out.get("flaky.png")?.state, out.get("big.png"), out.get("ok.png")?.state]).toEqual([3, "done", { state: "failed", why: "The file is larger than MAX_FILE_BYTES" }, "done"]);

    const gone = client(() => new AuthError("Not signed in"));
    const after = await send([file("a.png"), file("b.png"), file("c.png")], planOf([["a.png", inbox], ["b.png", inbox], ["c.png", inbox]]), gone.sender);
    expect(after.get("c.png")).toEqual({ state: "failed", why: "Not sent: signed out" });
  });
});

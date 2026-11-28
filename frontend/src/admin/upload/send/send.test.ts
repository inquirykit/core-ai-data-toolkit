import { describe, expect, it } from "vitest";
import { ApiError, AuthError } from "../../../shared/api";
import type { Dropped } from "../read/sniff";
import type { Place, Plan } from "../route/rules";
import type { Sent } from "../session";
import type { Squeezed } from "../shrink/targets";
import { sendAll, type Sender } from "./send";

const file = (id: string, over: Partial<Dropped> = {}): Dropped => ({ id, file: new File(["0123456789"], id, { type: "image/png" }), name: id, ext: "", size: 10, group: "image", kind: "PNG image", told: "signature", facts: [], ready: true, sha256: `sha-${id}`, ...over });
const place = (kind: Place["kind"], workspace: string, name: string): Place => ({ id: `${kind}:${workspace}/${name}`, kind, workspace, name });
const OUT: Place = { id: "out", kind: "out", workspace: "", name: "Leave out" };

function planOf(routes: [string, Place][]): Plan {
  return { places: [...new Map(routes.map(([, p]) => [p.id, p])).values(), OUT], routes: new Map(routes.map(([id, p]) => [id, { place: p.id, why: "" }])) };
}

/** A client that keeps what it was asked and answers as ``answer`` says. */
function client(answer: (path: string, query: Record<string, unknown>) => unknown = () => ({})) {
  const calls: string[] = [];
  const sender: Sender = {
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

async function send(files: Dropped[], plan: Plan, sender: Sender, extra: { shrunk?: Map<string, Squeezed>; keep?: boolean; done?: Set<string> } = {}) {
  const outcomes = new Map<string, Sent>();
  await sendAll(files, { client: sender, plan, shrunk: extra.shrunk ?? new Map(), keep: () => extra.keep ?? false, report: (id, s) => outcomes.set(id, s), pause: async () => {} }, extra.done);
  return outcomes;
}

describe("sendAll", () => {
  it("sends a file to its bucket as it is, and leaves out what goes nowhere or is in already", async () => {
    const { sender, calls } = client();
    const inbox = place("bucket", "demo", "inbox");
    const out = await send([file("a.png"), file("b.png"), file("c.png")], planOf([["a.png", inbox], ["b.png", OUT], ["c.png", inbox]]), sender, { done: new Set(["c.png"]) });
    expect(calls).toEqual(['upload /db/demo/inbox/_files {"name":"a.png"} 10B image/png']);
    expect(out.get("a.png")).toEqual({ state: "done", note: "Sent" });
    expect(out.has("b.png") || out.has("c.png")).toBe(false);
  });

  it("sends a smaller file with what it was made from, and its original first when that is kept", async () => {
    const shrunk = new Map<string, Squeezed>([["a.png", { state: "done", blob: new Blob(["abc"]), name: "a.webp", type: "image/webp" }]]);
    const plan = planOf([["a.png", place("bucket", "demo", "inbox")]]);
    const alone = client();
    expect((await send([file("a.png")], plan, alone.sender, { shrunk })).get("a.png")).toEqual({ state: "done", note: "Sent smaller" });
    expect(alone.calls).toEqual(['upload /db/demo/inbox/_files {"name":"a.webp","original_sha256":"sha-a.png","original_size":10} 3B image/webp']);
    const both = client();
    await send([file("a.png")], plan, both.sender, { shrunk, keep: true });
    expect(both.calls).toEqual([
      'upload /db/demo/inbox/_files {"name":"a.png"} 10B image/png',
      'upload /db/demo/inbox/_files {"name":"a.webp","original_sha256":"sha-a.png","original_size":10} 3B image/webp',
    ]);
  });

  it("imports rows into their table, new or not, as their format", async () => {
    const { sender, calls } = client();
    const rows = (id: string, kind: string) => file(id, { group: "data", kind });
    const out = await send([rows("may.csv", "CSV table"), rows("ev.jsonl", "JSON Lines")], planOf([["may.csv", place("table", "crm", "customers")], ["ev.jsonl", place("new-table", "default", "ev")]]), sender);
    expect(calls).toEqual(['upload /db/crm/customers/_import {"_format":"csv"} 10B text/csv', 'upload /db/default/ev/_import {"_format":"jsonl"} 10B application/jsonl']);
    expect(out.get("ev.jsonl")).toEqual({ state: "done", note: "The table is made from its rows" });
  });

  it("makes a new bucket once, before its files, and takes one already made", async () => {
    const { sender, calls } = client((path) => (path === "/db/{workspace}" ? new ApiError("exists", 409) : {}));
    const fresh = place("new-bucket", "default", "scans");
    await send([file("a.png"), file("b.png")], planOf([["a.png", fresh], ["b.png", fresh]]), sender);
    expect(calls.filter((c) => c.startsWith("post"))).toEqual(["post /db/default scans"]);
    expect(calls.filter((c) => c.startsWith("upload"))).toHaveLength(2);
  });

  it("tries a failing service again, not a refusal; a failure is the file's alone; signed out stops the rest", async () => {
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

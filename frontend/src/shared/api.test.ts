import { describe, expect, it, vi } from "vitest";

import { ApiError, AuthError, createClient, fillPath, queryString, type ApiClient } from "./api";
import type { Job } from "./types";

describe("fillPath", () => {
  it("fills the path's parameters, encoded", () => {
    expect(fillPath("/jobs/{id}/cancel", { id: "a b" })).toBe("/jobs/a%20b/cancel");
    expect(fillPath("/db/{workspace}/{table}", { workspace: "n", table: "t?x" })).toBe("/db/n/t%3Fx");
  });

  it("keeps a model ID's slash, but not a dot segment", () => {
    expect(fillPath("/models/{model_id}/{task}", { model_id: "Qwen/Qwen2.5-0.5B", task: "chat" })).toBe("/models/Qwen/Qwen2.5-0.5B/chat");
    expect(fillPath("/models/{model_id}/{task}", { model_id: "../admin", task: "chat" })).toBe("/models/%2E%2E/admin/chat");
  });

  it("refuses a missing parameter", () => {
    expect(() => fillPath("/jobs/{id}", {})).toThrow("no value for {id}");
  });
});

describe("queryString", () => {
  it("leaves unset values out and repeats an array's key", () => {
    expect(queryString({ limit: 5, status: undefined, x: null })).toBe("limit=5");
    expect(queryString({ _type: ["a", "b"], q: "é&" })).toBe("_type=a&_type=b&q=%C3%A9%26");
    expect(queryString({})).toBe("");
  });
});

function reply(status: number, body: string | null, type = "application/json"): Response {
  return new Response(status === 204 ? null : body, { status, headers: { "Content-Type": type } });
}

const ORIGIN = "http://toolkit.test";

/** A client whose requests get ``replies`` in turn; ``sent`` holds the requests. */
function fake(replies: Response[], key = "", onUnauthorized: (hadKey: boolean) => void = () => {}, fixed: Record<string, string> = {}) {
  const sent: Request[] = [];
  const fetch = vi.fn(async (request: Request) => {
    sent.push(request);
    return replies.shift()!;
  });
  return { client: createClient(() => key, onUnauthorized, fixed, { baseUrl: ORIGIN, fetch }), sent };
}

describe("createClient", () => {
  it("sends the key, the fixed headers and a JSON body", async () => {
    const { client, sent } = fake([reply(200, '{"id":"j1"}'), reply(200, "{}")], "k", () => {}, { "X-Trace-Tag": "t" });
    await client.post("/jobs/{id}/cancel", { params: { path: { id: "j1" } } });
    expect(sent[0].url).toBe(`${ORIGIN}/jobs/j1/cancel`);
    expect(sent[0].method).toBe("POST");
    expect(sent[0].headers.get("X-API-Key")).toBe("k");
    expect(sent[0].headers.get("X-Trace-Tag")).toBe("t");

    await client.put("/jobs/schedules/{id}", { params: { path: { id: "s" } }, body: { job: "x", params: {}, enabled: true, interval_s: 60 } });
    expect(sent[1].headers.get("Content-Type")).toBe("application/json");
    expect(await sent[1].json()).toMatchObject({ job: "x", interval_s: 60 });
  });

  it("sends no key when there is none, and the query string", async () => {
    const { client, sent } = fake([reply(200, '{"jobs":[]}')]);
    await client.get("/jobs", { params: { query: { limit: 5, status: undefined } } });
    expect(sent[0].url).toBe(`${ORIGIN}/jobs?limit=5`);
    expect(sent[0].headers.has("X-API-Key")).toBe(false);
  });

  it("answers with JSON, text when asked, or nothing", async () => {
    const { client } = fake([
      reply(200, '{"jobs":[]}'),
      reply(200, "line 1\n", "text/plain; charset=utf-8"),
      reply(204, null),
    ]);
    expect(await client.get("/jobs")).toEqual({ jobs: [] });
    expect(await client.get("/jobs/{id}/log", { params: { path: { id: "j" } }, parseAs: "text" })).toBe("line 1\n");
    expect(await client.delete("/jobs/schedules/{id}", { params: { path: { id: "s" } } })).toBeUndefined();
  });

  it("hands over the reply itself, unread, for streams and files", async () => {
    const { client } = fake([reply(200, '{"a":1}\n', "application/jsonl")]);
    const response = await client.raw("get", "/admin/datasets/{dataset_id}/export", { params: { path: { dataset_id: "d" } } });
    expect(await response.text()).toBe('{"a":1}\n');
  });

  it("refuses a web page where a reply should be", async () => {
    const { client } = fake([reply(200, "<!doctype html><html></html>", "text/html")]);
    await expect(client.get("/admin/setup/status")).rejects.toThrow("got a web page");
  });

  it("hands over a file whose type is a web page: a bucket's .html is a download, not a stray page", async () => {
    const page = "<!doctype html><script>alert(1)</script>";
    const headers = { "Content-Type": "text/html; charset=utf-8", "Content-Disposition": 'attachment; filename="page.html"' };
    const { client } = fake([new Response(page, { status: 200, headers }), reply(200, page, "text/html; charset=utf-8")]);
    const path = { workspace: "default", bucket: "scans", file_id: "f".repeat(32) };
    const response = await client.raw("get", "/db/{workspace}/{bucket}/_files/{file_id}", { params: { path } });
    expect(await response.text()).toBe(page);
    // The same page without the attachment is what a proxy's fallback sends: still refused.
    await expect(client.raw("get", "/db/{workspace}/{bucket}/_files/{file_id}", { params: { path } })).rejects.toThrow("got a web page");
  });

  it("throws AuthError on 401, after telling the page whether a key was sent", async () => {
    const onUnauthorized = vi.fn();
    const { client } = fake([reply(401, '{"detail":"no"}')], "k", onUnauthorized);
    await expect(client.get("/jobs")).rejects.toBeInstanceOf(AuthError);
    expect(onUnauthorized).toHaveBeenCalledWith(true);
  });

  it("throws ApiError with the server's detail and status", async () => {
    const { client } = fake([
      reply(404, '{"detail":"No such job"}'),
      reply(422, '{"detail":[{"loc":["body","limit"],"msg":"too big"}]}'),
      reply(500, "oops", "text/plain"),
    ]);
    await expect(client.get("/jobs/{id}", { params: { path: { id: "x" } } })).rejects.toMatchObject({ message: "No such job", status: 404 });
    await expect(client.get("/jobs")).rejects.toThrow("limit: too big");
    await expect(client.get("/jobs")).rejects.toEqual(new ApiError("HTTP 500", 500));
  });

  it("keys a query by method, path and options", () => {
    const { client } = fake([]);
    expect(client.queryOptions("get", "/jobs/{id}", { params: { path: { id: "x" } } }).queryKey).toEqual([
      "get",
      "/jobs/{id}",
      { params: { path: { id: "x" } } },
    ]);
  });
});

// Checked by tsc, never run: each @ts-expect-error fails the build if its line stops being an error.
function typeChecks(client: ApiClient) {
  // @ts-expect-error a path the API does not have
  void client.get("/jobz");
  // @ts-expect-error a method the path does not have
  void client.put("/jobs/{id}", { params: { path: { id: "x" } } });
  // @ts-expect-error the path's parameter left out
  void client.get("/jobs/{id}");
  // @ts-expect-error a parameter misnamed
  void client.get("/jobs/{id}", { params: { path: { job_id: "x" } } });
  // @ts-expect-error a body that is not the route's
  void client.post("/jobs/schedules", { body: { nope: 1 } });
  // @ts-expect-error a query parameter the route does not take
  void client.get("/jobs", { params: { query: { lim: 5 } } });

  const job: Promise<Job> = client.get("/jobs/{id}", { params: { path: { id: "x" } } });
  const gone: Promise<void> = client.delete("/jobs/schedules/{id}", { params: { path: { id: "x" } } });
  const log: Promise<string> = client.get("/jobs/{id}/log", { params: { path: { id: "x" }, query: { tail: 100 } }, parseAs: "text" });
  const jobs: Job[] | undefined = client.useQuery("get", "/jobs", {}, { select: (d) => d.jobs }).data;
  return [job, gone, log, jobs, client.get("/jobs"), client.get("/jobs", { params: { query: { limit: 5 } } })];
}

describe("the client's types", () => {
  it("are checked by tsc", () => expect(typeChecks).toBeTypeOf("function"));
});

/** An XMLHttpRequest that answers when told: what was sent, and its upload's progress, are there to see. */
class FakeXhr {
  method = "";
  url = "";
  headers: Record<string, string> = {};
  body: unknown = null;
  status = 0;
  responseText = "";
  type = "application/json";
  aborted = false;
  upload: { onprogress: ((e: { loaded: number; total: number; lengthComputable: boolean }) => void) | null } = { onprogress: null };
  onload: (() => void) | null = null;
  onerror: (() => void) | null = null;
  onabort: (() => void) | null = null;
  open(method: string, url: string) {
    this.method = method;
    this.url = url;
  }
  setRequestHeader(name: string, value: string) {
    this.headers[name] = value;
  }
  getResponseHeader(name: string) {
    return name.toLowerCase() === "content-type" ? this.type : null;
  }
  send(body: unknown) {
    this.body = body;
  }
  abort() {
    this.aborted = true;
    this.onabort?.();
  }
  answer(status: number, text: string) {
    this.status = status;
    this.responseText = text;
    this.onload?.();
  }
}

describe("upload", () => {
  const sent: FakeXhr[] = [];
  const uploader = (key = "k", onUnauthorized: (hadKey: boolean) => void = () => {}) =>
    createClient(() => key, onUnauthorized, { "X-Trace-Tag": "t" }, {
      baseUrl: ORIGIN,
      xhr: () => {
        const x = new FakeXhr();
        sent.push(x);
        return x as unknown as XMLHttpRequest;
      },
    });
  const file = new Blob(["0123456789"], { type: "image/webp" });
  const params = { path: { workspace: "w", bucket: "b" }, query: { name: "a b.webp", original_sha256: "f".repeat(64), original_size: 99 } };

  it("posts the file to the path, with its type, the key and the query, telling its progress", async () => {
    const progress: [number, number][] = [];
    const done = uploader().upload("/db/{workspace}/{bucket}/_files", { params, file, onProgress: (a, b) => progress.push([a, b]) });
    const x = sent.at(-1)!;
    expect(x.method).toBe("POST");
    expect(x.url).toBe(`${ORIGIN}/db/w/b/_files?name=a%20b.webp&original_sha256=${"f".repeat(64)}&original_size=99`);
    expect(x.headers).toMatchObject({ "Content-Type": "image/webp", "X-API-Key": "k", "X-Trace-Tag": "t" });
    expect(x.body).toBe(file);
    x.upload.onprogress?.({ loaded: 4, total: 10, lengthComputable: true });
    x.answer(201, '{"id":"f1","size":10}');
    expect(await done).toEqual({ id: "f1", size: 10 });
    expect(progress).toEqual([
      [4, 10],
      [10, 10],
    ]);
  });

  it("fails as every call does: signed out, refused with the server's words, or a web page", async () => {
    const told: boolean[] = [];
    const signedOut = uploader("k", (had) => told.push(had)).upload("/db/{workspace}/{bucket}/_files", { params, file });
    sent.at(-1)!.answer(401, "");
    await expect(signedOut).rejects.toBeInstanceOf(AuthError);
    expect(told).toEqual([true]);

    const tooBig = uploader().upload("/db/{workspace}/{bucket}/_files", { params, file });
    sent.at(-1)!.answer(413, '{"detail":"The file is larger than MAX_FILE_BYTES"}');
    await expect(tooBig).rejects.toEqual(new ApiError("The file is larger than MAX_FILE_BYTES", 413));

    const page = uploader().upload("/db/{workspace}/{bucket}/_files", { params, file });
    Object.assign(sent.at(-1)!, { type: "text/html" }).answer(200, "<html>");
    await expect(page).rejects.toBeInstanceOf(ApiError);
  });

  it("stops when its signal says so, and sends nothing once stopped", async () => {
    const stop = new AbortController();
    const going = uploader().upload("/db/{workspace}/{bucket}/_files", { params, file, signal: stop.signal });
    stop.abort();
    await expect(going).rejects.toMatchObject({ name: "AbortError" });
    expect(sent.at(-1)!.aborted).toBe(true);

    const count = sent.length;
    await expect(uploader().upload("/db/{workspace}/{bucket}/_files", { params, file, signal: stop.signal })).rejects.toMatchObject({ name: "AbortError" });
    expect(sent.at(-1)!.body).toBe(null);
    expect(sent.length).toBe(count + 1);
  });
});

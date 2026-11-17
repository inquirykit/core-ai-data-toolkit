import { QueryObserver } from "@tanstack/react-query";
import { describe, expect, it, vi } from "vitest";

import { invalidating, report } from "./action";
import { AuthError } from "./api";
import { createQueryClient } from "./query";

const ok = <R,>(result: R) => ({ ok: true as const, result });
const failed = (error: unknown) => ({ ok: false as const, error });

describe("report", () => {
  it("toasts a failure under the title given, or as the title; an AuthError is told to nobody", () => {
    expect(report({ failed: "Could not save" }, [], failed(new Error("down")))).toEqual({
      toast: { kind: "error", title: "Could not save", description: "down" },
    });
    expect(report({ failed: (name: string) => `Could not save ${name}` }, ["x"], failed(new Error("down")))).toEqual({
      toast: { kind: "error", title: "Could not save x", description: "down" },
    });
    expect(report({}, [], failed(new Error("gone")))).toEqual({ toast: { kind: "error", title: "gone", description: undefined } });
    expect(report({ failed: "Could not save" }, [], failed(new AuthError("Not signed in")))).toEqual({});
  });

  it("keeps a failure under the form when asked", () => {
    expect(report({ notice: true }, [], failed(new Error("down")))).toEqual({ notice: { text: "down", kind: "error" } });
    expect(report({ notice: true }, [], failed(new AuthError("Not signed in")))).toEqual({});
  });

  it("says what worked: a text is toasted, made from the reply and the arguments; a notice goes under the form", () => {
    expect(report({ success: (r: { id: string }, name: string) => `Saved ${name} as ${r.id}.` }, ["x"], ok({ id: "1" }))).toEqual({
      toast: { kind: "success", title: "Saved x as 1." },
    });
    expect(report({ success: "Done." }, [], ok(undefined))).toEqual({ toast: { kind: "success", title: "Done." } });
    expect(report({ success: (r: { id: string }) => ({ text: `${r.id} added`, kind: "ok" as const }) }, [], ok({ id: "3" }))).toEqual({
      notice: { text: "3 added", kind: "ok" },
    });
    expect(report({ success: () => undefined }, [], ok(1))).toEqual({});
    expect(report({}, [], ok(1))).toEqual({});
  });
});

describe("invalidating", () => {
  /** A page's cache holding two loads of /jobs (one shown, counting its loads) and one of /models. */
  function cache() {
    const queries = createQueryClient();
    let loads = 0;
    const shown = new QueryObserver(queries, {
      queryKey: ["get", "/jobs", { params: { query: { limit: 10 } } }],
      // A load ends a moment after it starts, as one over the network does.
      queryFn: () => new Promise<number>((resolve) => setTimeout(() => resolve(++loads), 5)),
    });
    const unsubscribe = shown.subscribe(() => {});
    queries.setQueryData(["get", "/jobs/{id}", { params: { path: { id: "a" } } }], { id: "a" });
    queries.setQueryData(["get", "/models"], []);
    const stale = (key: unknown[]) => queries.getQueryState(key)?.isInvalidated;
    return { queries, loads: () => loads, unsubscribe, stale };
  }

  it("marks the loads under each key stale once the call works, and has the shown ones loaded again first", async () => {
    const { queries, loads, unsubscribe, stale } = cache();
    await vi.waitFor(() => expect(loads()).toBe(1));
    await expect(invalidating(queries, [["get", "/jobs"], ["get", "/jobs/{id}"]], Promise.resolve("saved"))).resolves.toBe("saved");
    expect(loads()).toBe(2);
    expect(stale(["get", "/jobs/{id}", { params: { path: { id: "a" } } }])).toBe(true);
    expect(stale(["get", "/models"])).toBe(false);
    unsubscribe();
  });

  it("invalidates nothing when the call fails, and passes its failure on", async () => {
    const { queries, loads, unsubscribe, stale } = cache();
    await vi.waitFor(() => expect(loads()).toBe(1));
    await expect(invalidating(queries, [["get", "/jobs"], ["get", "/jobs/{id}"]], Promise.reject(new Error("down")))).rejects.toThrow("down");
    expect(loads()).toBe(1);
    expect(stale(["get", "/jobs/{id}", { params: { path: { id: "a" } } }])).toBe(false);
    unsubscribe();
  });
});

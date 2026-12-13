import { describe, expect, it } from "vitest";
import { queryString } from "../../shared/api";
import {
  expiryText,
  grantsBody,
  grantsForm,
  grantsText,
  keysQuery,
  keyStatus,
  newKeyBody,
  NO_GRANTS,
  averageMs,
  limitsText,
  requestsOf,
  toggled,
  usageKeys,
  usageQuery,
  type KeyUsageRow,
} from "./keys";

describe("a new key", () => {
  it("is sent with its name trimmed and its expiry in days, or none", () => {
    expect(newKeyBody(" worker-3 ", "90")).toEqual({ name: "worker-3", expires_in_days: 90, grants: {} });
    expect(newKeyBody("worker-3", "", { models: ["a/b"] })).toEqual({ name: "worker-3", grants: { models: ["a/b"] } });
  });

  it("needs a name of at most 100 characters", () => {
    expect(newKeyBody("   ", "90")).toMatch(/Name the key/);
    expect(newKeyBody("x".repeat(101), "90")).toMatch(/at most 100/);
  });
});

describe("the list", () => {
  it("asks for a state and a page only when given", () => {
    expect(queryString(keysQuery(""))).toBe("limit=50");
    expect(queryString(keysQuery("revoked", "abc"))).toBe("limit=50&state=revoked&cursor=abc");
  });
});

describe("a key", () => {
  it("says its state and when it expires", () => {
    expect(keyStatus("revoked").label).toBe("Revoked");
    const now = 1_000_000;
    expect(expiryText({ expires_at: null }, now)).toBe("Never");
    expect(expiryText({ expires_at: now + 3 * 86400 }, now)).toBe("in 3 d");
    expect(expiryText({ expires_at: now + 7200 }, now)).toBe("in 2.0 h");
    expect(expiryText({ expires_at: now + 30 }, now)).toBe("in 1 min");
  });
});

describe("a key's grants", () => {
  const unlimited = { requests_per_minute: null, inputs_per_minute: null, in_flight: null };

  it("limit nothing until the form does", () => {
    expect(grantsBody(NO_GRANTS)).toEqual({ tables: null, models: null, manage_models: false, limits: unlimited });
    expect(grantsForm({})).toEqual(NO_GRANTS);
    expect(grantsText({ tables: null, models: null, manage_models: false })).toBe("Every table and model");
  });

  it("are the form's tables, models and managing, and read back the same", () => {
    const form = {
      ...NO_GRANTS,
      limitTables: true,
      rows: [
        { entry: " docs.* ", actions: toggled(["read"], "write", true), only: "" },
        { entry: "docs.notes", actions: ["delete" as const], only: "" },
        { entry: "", actions: ["read" as const], only: "" },
      ],
      limitModels: true,
      models: "a/b, my model:latest ,",
      manageModels: true,
    };
    const grants = {
      tables: { "docs.*": ["read", "write"], "docs.notes": ["delete"] },
      models: ["a/b", "my model:latest"],
      manage_models: true,
      limits: unlimited,
    };
    expect(grantsBody(form)).toEqual(grants);
    expect(grantsBody(grantsForm(grantsBody(form)))).toEqual(grants);
    expect(grantsText(grantsBody(form))).toBe("2 table entries · 2 models · manages models");
  });

  it("add up a table named twice, as the service does", () => {
    const rows = [
      { entry: "docs.*", actions: ["write" as const], only: "" },
      { entry: "docs.*", actions: ["read" as const], only: "" },
    ];
    expect(grantsBody({ ...NO_GRANTS, limitTables: true, rows }).tables).toEqual({ "docs.*": ["read", "write"] });
  });

  it("name the table's actions a key may run, and read them back as act with its names", () => {
    const rows = [
      { entry: "blog.posts", actions: ["read" as const, "act" as const], only: " view, like ," },
      { entry: "blog.votes", actions: ["read" as const], only: "ignored without act" },
    ];
    const tables = { "blog.posts": ["read", "act:view", "act:like"], "blog.votes": ["read"] };
    expect(grantsBody({ ...NO_GRANTS, limitTables: true, rows }).tables).toEqual(tables);
    expect(grantsForm({ tables }).rows[0]).toEqual({ entry: "blog.posts", actions: ["read", "act"], only: "view, like" });
    // A line that grants act for all of them wins over one that names some.
    const both = [rows[0], { entry: "blog.posts", actions: ["act" as const], only: "" }];
    expect(grantsBody({ ...NO_GRANTS, limitTables: true, rows: both }).tables).toEqual({ "blog.posts": ["read", "act"] });
  });

  it("name a workspace's views a key may run, with read on its _views", () => {
    const rows = [{ entry: "blog._views", actions: ["read" as const], only: "top, by_day" }];
    const tables = { "blog._views": ["view:top", "view:by_day"] };
    expect(grantsBody({ ...NO_GRANTS, limitTables: true, rows }).tables).toEqual(tables);
    expect(grantsForm({ tables }).rows[0]).toEqual({ entry: "blog._views", actions: ["read"], only: "top, by_day" });
    expect(grantsBody({ ...NO_GRANTS, limitTables: true, rows: [{ ...rows[0], only: "" }] }).tables).toEqual({ "blog._views": ["read"] });
  });

  it("can shut every table, or every model, and keep it so through the editor", () => {
    const none = { tables: {}, models: [], manage_models: false, limits: unlimited };
    expect(grantsBody({ ...NO_GRANTS, limitTables: true, rows: [], limitModels: true })).toEqual(none);
    expect(grantsBody(grantsForm(none))).toEqual(none);
    expect(grantsText(none)).toBe("0 table entries · 0 models");
  });

  it("keep their actions in one order", () => {
    expect(toggled(["delete"], "read", true)).toEqual(["read", "delete"]);
    expect(toggled(["read", "write"], "read", false)).toEqual(["write"]);
  });
});

describe("the usage", () => {
  const row = (key_id: string, name: string | null, route: string): KeyUsageRow => ({
    key_id, name, route, ok: 3, refused: 1, throttled: 2, failed: 1, duration_ms: 70,
  });

  it("asks for a range from its start, to the minute", () => {
    expect(usageQuery("86400", 1_000_000_059)).toEqual({ since: 1_000_000_020 - 86400 });
  });

  it("counts a row's requests and offers each key once", () => {
    expect(requestsOf(row("a", "worker", "GET /tasks"))).toBe(7);
    const rows = [row("a", "worker", "GET /tasks"), row("a", "worker", "POST /inference"), row("unknown", null, "GET /tasks")];
    expect(usageKeys(rows)).toEqual([{ value: "a", label: "worker · a" }, { value: "unknown", label: "unknown" }]);
  });

  it("averages the time of the requests not throttled", () => {
    expect(averageMs(row("a", null, "GET /tasks"))).toBe(14);
    expect(averageMs({ ...row("a", null, "GET /tasks"), ok: 0, refused: 0, failed: 0, duration_ms: 0 })).toBeNull();
  });
});

describe("a key's limits", () => {
  it("are typed as numbers, empty for none, and shown in words", () => {
    const form = { ...NO_GRANTS, requestsPerMinute: "600", inFlight: " 4 " };
    const grants = grantsBody(form);
    expect(grants.limits).toEqual({ requests_per_minute: 600, inputs_per_minute: null, in_flight: 4 });
    expect(grantsForm(grants)).toMatchObject({ requestsPerMinute: "600", inputsPerMinute: "", inFlight: "4" });
    expect(grantsText(grants)).toBe("Every table and model");
    expect(limitsText(grants.limits)).toBe("600 requests/min · 4 at once");
    expect(limitsText(undefined)).toBe("");
  });

  it("are refused unless whole numbers of at least 1", () => {
    for (const typed of ["1.5", "0", "-1", "1e", "abc"]) {
      expect(() => grantsBody({ ...NO_GRANTS, inFlight: typed })).toThrow(/whole number of at least 1/);
    }
  });
});

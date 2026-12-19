import { describe, expect, it } from "vitest";
import type { Schemas } from "../../../shared/api";
import type { Dropped } from "../read/sniff";
import { bucketName, choices, columnFit, nameBucket, NOWHERE, placeOf, plan, routeOf, suggest, suggestedFor, suggestName, tableName, type Known, type Place } from "./rules";

const file = (name: string, over: Partial<Dropped> = {}): Dropped => ({
  id: name,
  file: new File(["x"], name),
  name,
  ext: name.split(".").pop() ?? "",
  size: 100,
  group: "image",
  kind: "PNG image",
  told: "signature",
  facts: [],
  ready: true,
  ...over,
});
const csv = (name: string, columns: string[], rows = "240") =>
  file(name, { group: "data", kind: "CSV table", list: { label: "Columns", items: columns }, facts: [["Rows", rows]] });

const table = (name: string, bucket = false) => ({ name, bucket, graph: false, kept: null, vector: null });
const workspace = (name: string, tables: ReturnType<typeof table>[], managed: string | null = null) =>
  ({ name, tables, managed, label: null, created: null, edges: [] }) as Schemas["WorkspaceEntry"];

function known(over: Partial<Known> = {}): Known {
  return {
    workspaces: [workspace("default", [table("inbox", true), table("people")]), workspace("crm", [table("photos", true), table("customers")]), workspace("evidence", [table("files", true)], "evidence")],
    fields: new Map([
      ["crm/customers", ["name", "email", "country"]],
      ["default/people", ["name"]],
    ]),
    files: new Map(),
    ...over,
  };
}

describe("what is suggested", () => {
  it("is the bucket whose name fits the file, and nothing when none does: not the first, nor a new one", () => {
    expect(suggest(file("sun.png"), known())).toMatchObject({ place: { id: "bucket:crm/photos" }, why: "Its name, “photos”, fits images" });
    expect(suggest(file("a.pdf", { group: "document", kind: "PDF document" }), known())).toBeNull();
    expect(suggest(file("sun.png"), known({ workspaces: [workspace("default", [])] }))).toBeNull();
    const named = (name: string) => suggest(file("sun.png"), known({ workspaces: [workspace("default", [table(name, true)])] }))?.place.name;
    expect(["topics", "myPhotos", "photo_2026", "epics", "Pics"].map(named)).toEqual([undefined, "myPhotos", "photo_2026", undefined, "Pics"]);
  });

  it("is the table whose fields fit the rows' columns, and nothing when none do", () => {
    expect(suggest(csv("may.csv", ["id", "name", "email", "country"]), known())).toMatchObject({ place: { id: "table:crm/customers" }, why: "3 of 3 columns match its fields; 240 rows" });
    expect(suggest(csv("Sales 2026.csv", ["sku", "total"]), known())).toBeNull();
  });

  it("is nothing for a card its step has not made yet", () => expect(suggest(file("sun image.png", { size: 0 }), known())).toBeNull());
});

describe("the places to choose from", () => {
  it("leave out what something else keeps (a managed workspace's buckets), and have tables for rows alone", () => {
    expect(choices(file("sun.png"), known()).map((p) => p.id)).toEqual(["bucket:default/inbox", "bucket:crm/photos"]);
  });
  it("have a new table named past the names its workspace has", () => {
    expect(choices(csv("people.csv", ["sku"]), known()).map((p) => p.id)).toContain("new-table:default/people_2");
  });
});

describe("where a card goes", () => {
  it("is nowhere until the admin says: what is suggested is only said", () => {
    const route = routeOf(file("sun.png"), known());
    expect(route).toEqual({ suggested: "bucket:crm/photos", why: "Its name, “photos”, fits images" });
    expect(plan([file("sun.png")], known(), new Map()).places).toEqual([]);
  });

  it("is the place chosen for it", () => {
    const p = plan([file("sun.png"), file("moon.png")], known(), new Map([["moon.png", "bucket:default/inbox"]]));
    expect(p.routes.get("moon.png")).toEqual({ place: "bucket:default/inbox", why: "Chosen on this desk" });
    expect(p.places.map((x) => x.id)).toEqual(["bucket:default/inbox"]);
  });

  it("is the bucket or table whose page it was dropped on, when that takes it", () => {
    const on = (d: Dropped, workspace: string, table: string) => routeOf({ ...d, here: { workspace, table } }, known());
    expect(on(file("sun.png"), "default", "inbox")).toEqual({ place: "bucket:default/inbox", why: "The bucket whose page you dropped it on" });
    expect(on(csv("may.csv", ["name", "age"]), "crm", "photos").place).toBe("bucket:crm/photos");
    expect(on(csv("may.csv", ["name", "age"]), "default", "people")).toEqual({ place: "table:default/people", why: "The table whose page you dropped it on; 1 of 2 columns match its fields; 240 rows" });
    expect(on(file("sun.png"), "crm", "customers")).toMatchObject({ suggested: "bucket:crm/photos" });
    // Kept on the desk, it is as any other without a place.
    expect(routeOf(file("sun.png", { here: { workspace: "default", table: "inbox" } }), known(), NOWHERE)).toMatchObject({ suggested: "bucket:crm/photos" });
  });

  it("is not a place it cannot go to or that has gone: that is said, and it stays", () => {
    expect(routeOf(file("sun.png"), known(), "table:crm/customers").place).toBeUndefined();
    expect(routeOf(file("moon.png"), known(), "bucket:crm/gone")).toEqual({ suggested: "bucket:crm/photos", why: "Its name, “photos”, fits images", warn: "crm / gone, chosen for it, is not there any more" });
  });

  it("is the new table chosen by its name, whatever the card is called since, and not one made since", () => {
    const rows = csv("renamed.csv", ["sku"]);
    expect(routeOf(rows, known(), "new-table:crm/may").place).toBe("new-table:crm/may");
    expect(routeOf(rows, known(), "new-table:default/People")).toEqual({ warn: "default / People has been made since it was chosen as a new table: choose it to add the rows there" });
    expect(routeOf(rows, known(), "new-table:evidence/x").place).toBeUndefined();
    expect(routeOf(file("sun.png"), known(), "new-table:crm/may").place).toBeUndefined();
  });

  it("comes with what to look at first: it is there already, or is a model's weights", () => {
    const there = known({ files: new Map([["crm/photos", new Map([["abc", "sun-old.png"]])]]) });
    const warn = "Already in photos as sun-old.png";
    expect([routeOf(file("sun.png", { sha256: "abc" }), there).warn, routeOf(file("x.png", { sha256: "abc" }), there, "bucket:crm/photos").warn]).toEqual([warn, warn]);
    expect(routeOf(file("sun.png", { sha256: "abd" }), there).warn).toBeUndefined();
    expect(routeOf(file("m.safetensors", { group: "model", kind: "Safetensors weights" }), known()).warn).toContain("not a bucket");
  });

  it("says which cards each suggestion is for", () => {
    const items = [file("a.png"), file("b.png"), csv("may.csv", ["name", "email", "country"]), file("c.pdf", { group: "document" })];
    expect([...suggestedFor(plan(items, known(), new Map([["b.png", "bucket:default/inbox"]])), items.map((d) => d.id))]).toEqual([
      ["bucket:crm/photos", ["a.png"]],
      ["table:crm/customers", ["may.csv"]],
    ]);
  });

  it("reads a place back from its id", () => {
    expect(placeOf("new-table:crm/may_rows")).toEqual({ id: "new-table:crm/may_rows", kind: "new-table", workspace: "crm", name: "may_rows" });
    expect(placeOf("nowhere")).toBeNull();
  });
});

const bucket = (workspace: string, name: string): Place => ({ id: `bucket:${workspace}/${name}`, kind: "bucket", workspace, name });

describe("new buckets", () => {
  it("are named in a workspace: a name another workspace has is free here; a bucket's of this one takes the files; a table's is refused", () => {
    const k = known();
    // crm has photos; default has not.
    expect(nameBucket(k, "default", "photos")).toEqual({ make: bucket("default", "photos") });
    expect(nameBucket(k, "crm", "Photos")).toEqual({ use: bucket("crm", "photos") });
    expect(nameBucket(k, "default", "People")).toEqual({ refused: "default has a table called people: choose another name" });
    expect(nameBucket(k, "default", "2026 scans")).toHaveProperty("refused");
    expect(nameBucket(k, "default", "  ")).toEqual({ refused: "Give it a name" });
  });

  it("are offered a name from their files' kind, past the names the workspace has", () => {
    const k = known({ workspaces: [workspace("default", [table("Images", true), table("images_2")])] });
    expect(suggestName(k, "default", ["image", "image"])).toBe("images_3");
    expect(suggestName(k, "crm", ["image"])).toBe("images");
    expect(suggestName(k, "default", ["image", "audio"])).toBe("uploads");
    expect(suggestName(k, "default", ["text"])).toBe("text_code");
  });

});

describe("helpers", () => {
  it("scores columns against fields, the id aside, and names a table from a file", () => {
    expect(columnFit(["id", "Name", "e-mail"], ["name", "email"])).toEqual({ score: 1, matched: 2, of: 2 });
    expect(tableName("2026 Q1 (final).csv")).toBe("t_2026_q1_final");
    expect([bucketName("Scans 2026!"), bucketName("2026"), bucketName("  ")]).toEqual(["scans_2026", "b_2026", "uploads"]);
  });
});

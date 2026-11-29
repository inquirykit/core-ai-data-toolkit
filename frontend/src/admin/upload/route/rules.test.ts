import { describe, expect, it } from "vitest";
import type { Schemas } from "../../../shared/api";
import type { Dropped } from "../read/sniff";
import { bucketName, bucketOf, choices, columnFit, newBucket, plan, shownPlaces, suggest, tableName, takenBy, type Known } from "./rules";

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
    here: {},
    workspaces: [workspace("default", [table("inbox", true), table("people")]), workspace("crm", [table("photos", true), table("customers")]), workspace("evidence", [table("files", true)], "evidence")],
    fields: new Map([
      ["crm/customers", ["name", "email", "country"]],
      ["default/people", ["name"]],
    ]),
    files: new Map(),
    catalog: { "vision-language": ["smolvlm"] },
    newBucket: "",
    ...over,
  };
}

describe("suggest", () => {
  it("sends an image to the bucket whose name fits it, with what could run on it there", () => {
    const { place, route } = suggest(file("sun.png"), known());
    expect(place.id).toBe("bucket:crm/photos");
    expect(route.why).toBe("Its name, “photos”, fits images");
    expect(route.next).toEqual({ task: "vision-language", label: "Describe", model: "smolvlm" });
  });

  it("prefers the bucket whose page the files were dropped on, and makes one when there is none", () => {
    expect(suggest(file("sun.png"), known({ here: { workspace: "default", table: "inbox" } })).route.why).toBe("The bucket whose page you dropped on");
    const none = known({ workspaces: [workspace("default", [])] });
    expect(suggest(file("a.pdf", { group: "document", kind: "PDF document" }), none).place).toEqual(newBucket(none));
  });

  it("never offers what something else keeps (a managed workspace's buckets), nor makes anything new there", () => {
    expect(choices(file("sun.png"), known()).map((p) => p.id)).not.toContain("bucket:evidence/files");
    expect(newBucket(known({ here: { workspace: "evidence", table: "files" } })).workspace).toBe("default");
  });

  it("puts rows in the bucket whose page they were picked on, as anything else", () => {
    const onPhotos = known({ here: { workspace: "crm", table: "photos" } });
    expect(suggest(csv("people.csv", ["name", "email", "country"]), onPhotos).route).toMatchObject({ place: "bucket:crm/photos", why: "The bucket whose page you dropped on" });
  });

  it("names a new table past the names its workspace has, in the box and among the choices alike", () => {
    const people = csv("people.csv", ["sku"]);
    const k = known();
    expect(suggest(people, k).place.id).toBe("new-table:default/people_2");
    expect(choices(people, k).map((p) => p.id)).toContain("new-table:default/people_2");
  });

  it("sends rows to the table whose fields fit their columns, else to a new table named for the file", () => {
    expect(suggest(csv("may.csv", ["id", "name", "email", "country"]), known()).route).toMatchObject({ place: "table:crm/customers", why: "3 of 3 columns match its fields; 240 rows" });
    expect(suggest(csv("Sales 2026.csv", ["sku", "total"]), known()).route).toMatchObject({ place: "new-table:default/sales_2026", why: "No table has these columns; 240 rows" });
  });

  it("sends every file somewhere, saying when one is in its bucket already or is a model's weights", () => {
    const there = known({ files: new Map([["crm/photos", new Map([["abc", "sun-old.png"]])]]) });
    expect(suggest(file("sun.png", { sha256: "abc" }), there).route).toMatchObject({ place: "bucket:crm/photos", warn: "Already in photos as sun-old.png" });
    expect(suggest(file("sun.png", { sha256: "abd" }), there).route.warn).toBeUndefined();
    const weights = suggest(file("m.safetensors", { group: "model", kind: "Safetensors weights" }), known());
    expect(weights.route).toMatchObject({ place: "bucket:default/inbox", warn: "Weights load from a model folder or the Hub, not a bucket" });
  });
});

describe("plan", () => {
  it("follows the admin's choice over the rules, and says so", () => {
    const items = [file("sun.png"), file("moon.png")];
    const p = plan(items, known(), new Map([["moon.png", "bucket:default/inbox"]]));
    expect(p.routes.get("sun.png")?.place).toBe("bucket:crm/photos");
    expect(p.routes.get("moon.png")).toMatchObject({ place: "bucket:default/inbox", why: "You put it here", chosen: true });
  });

  it("says a file is in the bucket the admin put it in already", () => {
    const k = known({ files: new Map([["default/inbox", new Map([["abc", "old.png"]])]]) });
    const p = plan([file("sun.png", { sha256: "abc" })], k, new Map([["sun.png", "bucket:default/inbox"]]));
    expect(p.routes.get("sun.png")).toMatchObject({ place: "bucket:default/inbox", why: "You put it here", warn: "Already in inbox as old.png" });
  });

  it("ignores a choice the file cannot take (an image into a table)", () => {
    const p = plan([file("sun.png")], known(), new Map([["sun.png", "table:crm/customers"]]));
    expect(p.routes.get("sun.png")?.place).toBe("bucket:crm/photos");
  });

  it("shows the places used, then other buckets, tables when rows were dropped, and the new bucket last", () => {
    const items = [file("sun.png"), csv("may.csv", ["name", "email"])];
    const k = known();
    const ids = shownPlaces(items, plan(items, k, new Map()), k).map((p) => p.id);
    expect(ids).toEqual(["bucket:crm/photos", "table:crm/customers", "bucket:default/inbox", "table:default/people", "new-bucket:default"]);
  });
});

describe("the new bucket", () => {
  it("is one place per workspace whatever its name, named the first free name until one is typed", () => {
    const k = known({ workspaces: [workspace("default", [table("uploads", true), table("uploads_2")])] });
    expect(newBucket(k)).toEqual({ id: "new-bucket:default", kind: "new-bucket", workspace: "default", name: "uploads_3" });
    expect(newBucket({ ...k, newBucket: "scans" }).id).toBe("new-bucket:default");
    expect(shownPlaces([file("a.png")], plan([file("a.png")], k, new Map()), k).at(-1)?.id).toBe("new-bucket:default");
  });

  it("says when a typed name is a bucket or a table already", () => {
    const k = known();
    expect(takenBy(k, newBucket({ ...k, newBucket: "inbox" }))).toBe("bucket");
    expect(takenBy(k, newBucket({ ...k, newBucket: "people" }))).toBe("table");
    expect(takenBy(k, newBucket({ ...k, newBucket: "scans" }))).toBeNull();
  });
});

describe("helpers", () => {
  it("looks for a file in the bucket the rules pick, and for rows nowhere", () => {
    expect(bucketOf(file("sun.png"), known())?.id).toBe("bucket:crm/photos");
    expect(bucketOf(csv("a.csv", ["x"]), known())).toBeNull();
  });

  it("scores columns against fields, the id aside, and names a table from a file", () => {
    expect(columnFit(["id", "Name", "e-mail"], ["name", "email"])).toEqual({ score: 1, matched: 2, of: 2 });
    expect(tableName("2026 Q1 (final).csv")).toBe("t_2026_q1_final");
    expect([bucketName("Scans 2026!"), bucketName("2026"), bucketName("  ")]).toEqual(["scans_2026", "b_2026", "uploads"]);
  });
});

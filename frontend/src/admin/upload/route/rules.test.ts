import { describe, expect, it } from "vitest";
import type { Schemas } from "../../../shared/api";
import type { Dropped } from "../read/sniff";
import { bucketName, bucketOf, choices, columnFit, fallbackBucket, nameBucket, plan, shownPlaces, suggest, suggestName, tableName, takenBy, type Known, type Place } from "./rules";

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
    newBuckets: [],
    fallback: null,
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
    expect(suggest(file("a.pdf", { group: "document", kind: "PDF document" }), none).place).toEqual({ id: "new-bucket:default/uploads", kind: "new-bucket", workspace: "default", name: "uploads" });
  });

  it("never offers what something else keeps (a managed workspace's buckets), nor makes anything new there", () => {
    expect(choices(file("sun.png"), known()).map((p) => p.id)).not.toContain("bucket:evidence/files");
    expect(fallbackBucket(known({ here: { workspace: "evidence", table: "files" } })).workspace).toBe("default");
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

  it("shows the places used, then other buckets, tables when rows were dropped, and the new buckets made last", () => {
    const items = [file("sun.png"), csv("may.csv", ["name", "email"])];
    const k = known();
    const ids = shownPlaces(items, plan(items, k, new Map()), k).map((p) => p.id);
    expect(ids).toEqual(["bucket:crm/photos", "table:crm/customers", "bucket:default/inbox", "table:default/people"]);
    const made = known({ newBuckets: [fresh("default", "scans")] });
    expect(shownPlaces(items, plan(items, made, new Map()), made).at(-1)?.id).toBe("new-bucket:default/scans");
  });
});

const fresh = (workspace: string, name: string): Place => ({ id: `new-bucket:${workspace}/${name}`, kind: "new-bucket", workspace, name });

describe("new buckets", () => {
  it("are made for files when there is no bucket: uploads, the first free name, or the name the admin gave it", () => {
    const k = known({ workspaces: [workspace("default", [table("Uploads"), table("uploads_2")])] });
    expect(fallbackBucket(k)).toEqual(fresh("default", "uploads_3"));
    const named = { ...k, newBuckets: [fresh("default", "scans"), fresh("crm", "photos")], fallback: "new-bucket:crm/photos" };
    expect(suggest(file("a.png"), named).place).toEqual(fresh("crm", "photos"));
    // Once there is a bucket, the rules send files to it; the new ones made are where the admin puts files.
    expect(suggest(file("a.png"), { ...known(), newBuckets: named.newBuckets }).place.id).toBe("bucket:crm/photos");
  });

  it("are offered for any file, rows too; the one made when there is no bucket only then", () => {
    const k = known({ newBuckets: [fresh("default", "scans")] });
    expect(choices(csv("may.csv", ["name"]), k).map((p) => p.id)).toContain("new-bucket:default/scans");
    expect(choices(file("a.png"), k).map((p) => p.id).filter((id) => id.startsWith("new-bucket:"))).toEqual(["new-bucket:default/scans"]);
    const none = known({ workspaces: [workspace("default", [])], newBuckets: [fresh("default", "uploads")] });
    expect(choices(file("a.png"), none).map((p) => p.id)).toEqual(["new-bucket:default/uploads"]);
  });

  it("are named in a workspace: a name another workspace has is free here; a bucket's of this one takes the files; a table's is refused", () => {
    const k = known({ newBuckets: [fresh("default", "scans")] });
    // crm has photos; default has not.
    expect(nameBucket(k, "default", "photos")).toEqual({ make: fresh("default", "photos") });
    expect(nameBucket(k, "crm", "Photos")).toEqual({ use: { id: "bucket:crm/photos", kind: "bucket", workspace: "crm", name: "photos" } });
    expect(nameBucket(k, "default", "People")).toEqual({ refused: "default has a table called people: choose another name" });
    expect(nameBucket(k, "default", "SCANS")).toEqual({ make: fresh("default", "scans") });
    expect(nameBucket(k, "default", "2026 scans")).toHaveProperty("refused");
    expect(nameBucket(k, "default", "  ")).toEqual({ refused: "Give it a name" });
  });

  it("are offered a name from their files' kind, past the names the workspace has", () => {
    const k = known({ workspaces: [workspace("default", [table("Images", true)])], newBuckets: [fresh("default", "images_2")] });
    expect(suggestName(k, "default", ["image", "image"])).toBe("images_3");
    expect(suggestName(k, "crm", ["image"])).toBe("images");
    expect(suggestName(k, "default", ["image", "audio"])).toBe("uploads");
    expect(suggestName(k, "default", ["text"])).toBe("text_code");
  });

  it("say when their name is a bucket or a table now, as the database matches names", () => {
    const k = known();
    expect(takenBy(k, fresh("default", "Inbox"))).toBe("bucket");
    expect(takenBy(k, fresh("default", "people"))).toBe("table");
    expect(takenBy(k, fresh("default", "scans"))).toBeNull();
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

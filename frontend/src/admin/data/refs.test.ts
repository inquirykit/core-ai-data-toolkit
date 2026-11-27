import { describe, expect, it } from "vitest";
import { type FieldInfo, type TableInfo } from "./data";
import { backColumn, backLabel, idsOf, namedIds, referrers, tableRefs, withRef } from "./refs";

const field = (name: string, more: Partial<FieldInfo> = {}): FieldInfo => ({
  name, type: "string", list: false, required: false, indexed: false, unique: false, fulltext: false, ...more,
});

describe("a page's table refs", () => {
  const refs = [field("customer", { type: "ref", to: "customers" }), field("tags", { type: "ref", to: "tags", list: true })];

  it("are the declared ref fields", () => {
    expect(tableRefs([field("status"), ...refs]).map((f) => f.name)).toEqual(["customer", "tags"]);
  });

  it("name the ids they hold, each once", () => {
    expect(idsOf("c1")).toEqual(["c1"]);
    expect(idsOf(["t1", 5, "t2"])).toEqual(["t1", "t2"]);
    expect(idsOf(null)).toEqual([]);
    expect(namedIds([{ id: "a", tags: ["t1", "t2"] }, { id: "b", tags: ["t2"] }, { id: "c" }], "tags")).toEqual(["t1", "t2"]);
  });
});

describe("the table refs naming a table's rows", () => {
  const table = (name: string, fields: FieldInfo[]) => ({ name, fields }) as unknown as TableInfo;
  const tables = [
    table("orders", [field("customer", { type: "ref", to: "customers" }), field("payer", { type: "ref", to: "customers" })]),
    table("posts", [field("readers", { type: "ref", to: "customers", list: true }), field("tags", { type: "ref", to: "tags", list: true })]),
    table("customers", [field("name")]),
  ];
  const named = referrers(tables, "customers");

  it("are the refs of other tables to it, a column each", () => {
    expect(named.map(backColumn)).toEqual(["orders:customer", "orders:payer", "posts:readers"]);
    // The field is named only when the table has two.
    expect(named.map((r) => backLabel(r, named))).toEqual(["orders · customer", "orders · payer", "posts"]);
  });
});

describe("a row typed with a table ref picked", () => {
  const one = field("customer", { type: "ref", to: "customers" });
  const several = field("tags", { type: "ref", to: "tags", list: true });

  it("keeps the other fields and their order", () => {
    expect(withRef('{"id": "o1", "customer": null, "status": "new"}', one, ["c2"])).toEqual({
      text: JSON.stringify({ id: "o1", customer: "c2", status: "new" }, null, 2),
    });
    expect(withRef('{"id": "o1", "customer": "c2"}', one, [])).toEqual({ text: JSON.stringify({ id: "o1", customer: null }, null, 2) });
    expect(withRef('{"id": "p1"}', several, ["t1", "t2"])).toEqual({ text: JSON.stringify({ id: "p1", tags: ["t1", "t2"] }, null, 2) });
  });

  it("says when the text is no row", () => {
    expect(withRef("{nope", one, ["c1"])).toEqual({ error: expect.stringContaining("fix it to pick a row") });
  });
});

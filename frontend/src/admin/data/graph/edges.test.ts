import { describe, expect, it } from "vitest";
import { edgeColumns, edgeOf, edgesFrom, edgesQuery, joinLabel } from "./edges";

describe("an edge type's pages in SQL", () => {
  const page = { where: "", sort: null, limit: 25, skip: 0 };

  it("say what their condition is written after", () => {
    expect(edgesFrom("knows")).toBe("SELECT * FROM _edges WHERE type = 'knows' AND");
  });

  it("page the edges by their ends unless sorted otherwise, and read one as the API shows it", () => {
    expect(edgesQuery("knows", page)).toEqual({
      rows: "SELECT * FROM _edges\nWHERE type = 'knows' AND true\nORDER BY from_table, from_id, to_table, to_id\nLIMIT 25 OFFSET 0",
      count: "SELECT count(*) AS count FROM _edges\nWHERE type = 'knows' AND true",
    });
    const order = (field: string, desc = false) => edgesQuery("knows", { ...page, sort: { field, desc } }).rows.split("\n")[2];
    expect(order("to", true)).toBe("ORDER BY to_table DESC, to_id DESC, from_table, from_id, to_table, to_id");
    expect(order("since")).toBe(
      "ORDER BY (CASE WHEN json_type(props->'since') IN ('UBIGINT', 'BIGINT', 'DOUBLE') THEN (props->'since'->>'$')::DOUBLE END), " +
        "(props->'since'->>'$'), from_table, from_id, to_table, to_id",
    );
    expect(edgesQuery("knows", { ...page, where: "to_table = 'companies'" }).count).toBe(
      "SELECT count(*) AS count FROM _edges\nWHERE type = 'knows' AND (to_table = 'companies')",
    );
    expect(edgeOf({ type: "knows", from_table: "people", from_id: "a", to_table: "people", to_id: "b", props: { since: 2020 }, _seq: 3 })).toEqual({
      type: "knows", from: "people/a", to: "people/b", since: 2020,
    });
  });

  it("lists an edge's columns, the type being the page's, and names a pair of tables", () => {
    expect(edgeColumns([])).toEqual(["from", "to"]);
    expect(edgeColumns([{ type: "k", from: "a/1", to: "a/2", w: 1 }, { since: 2020, type: "k", from: "a/2", to: "a/3" }])).toEqual(["from", "to", "since", "w"]);
    expect(joinLabel({ from: "people", to: "companies" })).toBe("people → companies");
  });
});

import { describe, expect, it } from "vitest";
import { edgeColumns, joinLabel } from "./edges";

describe("an edge type's page", () => {
  it("lists an edge's columns, the type being the page's, and names a pair of tables", () => {
    expect(edgeColumns([])).toEqual(["from", "to"]);
    expect(edgeColumns([{ type: "k", from: "a/1", to: "a/2", w: 1 }, { since: 2020, type: "k", from: "a/2", to: "a/3" }])).toEqual(["from", "to", "since", "w"]);
    expect(joinLabel({ from: "people", to: "companies" })).toBe("people → companies");
  });
});

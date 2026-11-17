// The SQL an edge type's edges are paged with (DataGraphRows.tsx), how an edge reads back, and
// the name of a pair of tables an edge type joins. A table's rows are the API's list's (TableBrowser.tsx).

import { sqlText, type QueryRow, type Sort } from "../data";

// An edge type's edges filter with an SQL condition, run through
// POST /db/{ws}/_query, which has no list route of its own: on the edge's
// columns (from_table, from_id, to_table, to_id; its properties are
// props->>'name').

/** A page of an edge type's edges: the condition after WHERE ("" for none), the sort, the page. */
export interface SqlPage {
  where: string;
  sort: Sort | null;
  limit: number;
  skip: number;
}

const condition = (cond: string) => (cond.trim() ? `(${cond.trim()})` : "true");
/** What a JSON value sorts by, as the API's lists sort an undeclared field (an edge's property): its numbers by their value (9 before 10),
 * then its other values by their text. */
const jsonSortKeys = (value: string): string[] => [
  `(CASE WHEN json_type(${value}) IN ('UBIGINT', 'BIGINT', 'DOUBLE') THEN (${value}->>'$')::DOUBLE END)`,
  `(${value}->>'$')`,
];

/** "SELECT * FROM _edges WHERE type = 'knows' AND": what an edge type's condition is written after. */
export const edgesFrom = (type: string): string => `SELECT * FROM _edges WHERE type = ${sqlText(type)} AND`;

/** What an edge's column sorts by: an end by its table and id, any other column by its property. */
function edgeSortColumns(column: string): string[] {
  if (column === "from") return ["from_table", "from_id"];
  if (column === "to") return ["to_table", "to_id"];
  return jsonSortKeys(`props->${sqlText(column)}`);
}

/** The SQL of a page of the edge type's edges, and of their count. */
export function edgesQuery(type: string, page: SqlPage): { rows: string; count: string } {
  const from = `FROM _edges\nWHERE type = ${sqlText(type)} AND ${condition(page.where)}`;
  const ends = "from_table, from_id, to_table, to_id";
  const way = page.sort?.desc ? " DESC" : "";
  const order = page.sort ? `${edgeSortColumns(page.sort.field).map((c) => c + way).join(", ")}, ${ends}` : ends;
  return {
    rows: `SELECT * ${from}\nORDER BY ${order}\nLIMIT ${page.limit} OFFSET ${page.skip}`,
    count: `SELECT count(*) AS count ${from}`,
  };
}

/** An edge row of _edges as the API shows an edge: {type, from: "table/id", to, ...its properties}. */
export function edgeOf(raw: QueryRow): QueryRow {
  const props = raw.props && typeof raw.props === "object" ? (raw.props as QueryRow) : {};
  return { type: raw.type, from: `${raw.from_table}/${raw.from_id}`, to: `${raw.to_table}/${raw.to_id}`, ...props };
}

/** An edge type's columns: from and to (its type is the page's), then its properties A to Z. */
export function edgeColumns(edges: QueryRow[]): string[] {
  const ends = ["from", "to"];
  const props = new Set<string>();
  for (const edge of edges) for (const key of Object.keys(edge)) if (key !== "type" && !ends.includes(key)) props.add(key);
  return [...ends, ...[...props].sort((a, b) => a.localeCompare(b))];
}

/** "people → companies": a pair of tables an edge type joins. */
export const joinLabel = (join: { from: string; to: string }): string => `${join.from} → ${join.to}`;
